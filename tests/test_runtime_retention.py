"""Regression tests for queue retention, memory limits and polling liveness."""
import asyncio
import sqlite3
import time
from types import SimpleNamespace

import pytest
from conftest import run
from test_durable_queue import adapter as adapter
from test_durable_queue import inbox

import core
import healthcheck
import max_
import max_actions
import max_queue
import spaces
from services import storage


def _failure(key, now, state):
    max_actions.stage_material_failure(key, "9", "mid", 0, now, 8, "test", user_text="notice", now=now)
    core.db.execute("UPDATE max_handoff_notices SET state=? WHERE event_key=?", (state, key))


def test_retention_protects_delivery_in_progress_and_recent_outcomes():
    now = time.time()
    old = now - storage.QUEUE_HISTORY_TTL - 1
    for state in ("done", "skipped", "unknown", "failed", "pending", "sending"):
        _failure(state, old, state)
    _failure("recent", old, "done")
    core.db.execute("UPDATE max_handoff_notices SET closed_at=? WHERE event_key='recent'", (now,))
    _failure("boundary", old + 1, "done")
    max_actions.stage_notice(core.db, "failed", "admin", "5", 0, "wait", now=old)
    core.db.commit()

    storage._prune_history(now)
    assert {r[0] for r in core.db.execute("SELECT event_key FROM max_handoff_failures")} == {
        "recent", "pending", "sending", "boundary", "failed"}
    assert sorted(r[0] for r in core.db.execute("SELECT state FROM max_handoff_notices")) == [
        "done", "done", "pending", "pending", "sending"]
    storage._prune_history(now + 1)
    assert not core.db.execute("SELECT 1 FROM max_handoff_failures WHERE event_key='boundary'").fetchone()


def test_cleanup_is_batched_and_rolls_back_on_database_failure(monkeypatch):
    monkeypatch.setattr(storage, "CLEANUP_BATCH", 2)
    for i in range(5):
        _failure(f"f{i}", 123, "done")
    core.db.commit()
    core.db.execute("""CREATE TEMP TRIGGER fail_history BEFORE DELETE ON max_handoff_failures
                       BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
            storage._prune_history(time.time())
        assert core.db.execute("SELECT COUNT(*) FROM max_handoff_notices").fetchone()[0] == 5
    finally:
        core.db.execute("DROP TRIGGER fail_history")
    for left in (3, 1, 0):
        core.housekeeping()
        assert core.db.execute("SELECT COUNT(*) FROM max_handoff_notices").fetchone()[0] == left
        assert core.db.execute("SELECT COUNT(*) FROM max_handoff_failures").fetchone()[0] == left


def test_inactive_ui_notices_and_throttles_expire(adapter):
    now = time.time()
    core.db.execute("INSERT INTO max_notices(mid,uid,remaining) VALUES('legacy','1',3)")
    core.db.execute("INSERT INTO max_notices VALUES('old','1',3)")
    core.db.execute("INSERT INTO max_ui_cleanup(op,mid,next_try,created) VALUES('forget_notice','old',2,1)")
    core.db.commit()
    for mapping in (core._ALERT_LAST, core._RL_ALERT):
        mapping.update({"old": now - 4000, "live": now})
    core.housekeeping()
    run(adapter._process_ui_cleanup())
    assert list(core._ALERT_LAST) == list(core._RL_ALERT) == ["live"]
    assert [r[0] for r in core.db.execute("SELECT mid FROM max_notices")] == ["legacy"]
    assert core.db.execute("SELECT next_try FROM max_ui_cleanup WHERE mid='legacy'").fetchone()[0] >= now + storage.QUEUE_HISTORY_TTL
    core.db.execute("UPDATE max_ui_cleanup SET next_try=0 WHERE mid='legacy'")
    core.db.commit()
    run(adapter._process_ui_cleanup())
    assert not core.db.execute("SELECT 1 FROM max_notices").fetchone()


@pytest.mark.parametrize("payload", ["", "{damaged"])
def test_workspace_quarantine_cache_and_legacy_empty_payload(tmp_path, monkeypatch, payload):
    now = time.time()
    monkeypatch.setattr(spaces, "INSTALLED", True)
    monkeypatch.setattr(spaces, "ROOT", SimpleNamespace(folder=tmp_path, db=core.db))
    for sid in (0, 1, 2):
        folder = max_queue.cache_dir("key", sid)
        folder.mkdir(parents=True)
        (folder / "0").write_bytes(b"clip")
    core.db.execute("""INSERT INTO max_inbox(event_key,space_id,state,payload,created)
                       VALUES('key',1,'quarantined',?,?)""", (payload, now - max_queue.QUARANTINE_RETENTION_SEC))
    core.db.commit()
    max_queue.clean_due_cache(now)
    assert max_queue.cache_dir("key", 1).is_dir()
    max_queue.clean_due_cache(now + 1)
    assert not max_queue.cache_dir("key", 1).exists()
    assert all((max_queue.cache_dir("key", sid) / "0").is_file() for sid in (0, 2))
    assert inbox("key")["payload"] == ""
    storage._prune_history(now + 1)
    assert core.db.execute("SELECT 1 FROM max_inbox").fetchone() is None


def test_permission_failure_retries_without_reprocessing_or_blocking(adapter, monkeypatch, llm):
    now = time.time()
    core.db.execute("""INSERT INTO max_inbox(event_key,state,payload,created)
                       VALUES('old','quarantined','secret',1)""")
    core.db.commit()
    folder = max_queue.cache_dir("old")
    folder.mkdir(parents=True)
    original = max_queue.clear_cache
    attempts = []

    def fail_once(key, sid):
        attempts.append(key)
        if len(attempts) == 1:
            raise PermissionError("read-only folder")
        original(key, sid)

    monkeypatch.setattr(max_queue, "clear_cache", fail_once)
    worker = max_queue.Worker(adapter)
    assert not run(worker.process_once(now))
    storage._prune_history(now)
    assert inbox("old")["payload"] == ""
    assert inbox("old")["cache_retry_at"] == now + 300
    max_queue.clean_due_cache(now + 299)
    assert attempts == ["old"] and folder.exists()
    max_queue.clean_due_cache(now + 300)
    assert attempts == ["old", "old"] and not folder.exists()
    assert inbox("old")["cache_retry_at"] is None and not llm.calls


def test_gates_release_idle_keys_but_keep_waiting_and_cancelled_reservations(monkeypatch):
    async def scenario():
        now = [0.0]
        monkeypatch.setattr(max_, "time", SimpleNamespace(monotonic=lambda: now[0]))
        rates = max_._RateRegistry()
        for second in range(100):
            now[0] = float(second)
            rates.prune()
            for group in (rates.messages, rates.answers):
                for i in range(15):
                    gate = max_._RateGate(2, shared=rates.api)
                    group[f"{second}-{i}"] = gate
                    await gate.wait()
                assert len(group) == 15
        gate = rates.messages["99-0"]
        entered = asyncio.Event()

        async def hold(delay):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "sleep", hold)
        task = asyncio.create_task(gate.wait())
        await entered.wait()
        now[0] += 1
        rates.prune()
        assert rates.messages == {"99-0": gate} and not rates.answers
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        now[0] += 1
        rates.prune()
        assert not rates.messages
    run(scenario())


def test_upload_cache_has_a_hard_bound(monkeypatch, tmp_path, adapter):
    async def token(path):
        return path.name

    monkeypatch.setattr(adapter, "_upload_image", token)
    monkeypatch.setattr(max_, "UPLOAD_CACHE_LIMIT", 2)
    for i in range(5):
        path = tmp_path / str(i)
        path.write_bytes(b"photo")
        assert run(adapter._cached_upload(path, "image")) == str(i)
    assert len(adapter._upload_cache) == 2
    assert str((tmp_path / "4").resolve()) in adapter._upload_cache


def test_healthcheck_needs_a_recent_successful_poll(tmp_path, monkeypatch, adapter):
    path = tmp_path / "poll"
    monkeypatch.setenv("POLL_HEARTBEAT", str(path))
    now = [1000.0]
    monkeypatch.setattr(healthcheck, "time", SimpleNamespace(monotonic=lambda: now[0]))
    assert not healthcheck.healthy()
    for bad in ("broken", "nan", "999999999"):
        path.write_text(bad)
        assert not healthcheck.healthy()
    healthcheck.record_poll()
    polls = []

    async def poll(method, endpoint, **opts):
        polls.append(opts)
        if len(polls) == 1:
            assert not healthcheck.healthy()  # reset at restart
            return {"updates": [], "marker": 123}
        assert opts["params"]["marker"] == 123
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "call", poll)
    with pytest.raises(asyncio.CancelledError):
        run(adapter.run())
    assert len(polls) == 2 and healthcheck.healthy()
    now[0] += healthcheck.MAX_AGE
    assert not healthcheck.healthy()


def test_uncommitted_poll_does_not_mark_healthy(tmp_path, monkeypatch, adapter):
    monkeypatch.setenv("POLL_HEARTBEAT", str(tmp_path / "poll"))
    polls = []

    async def poll(method, endpoint, **opts):
        polls.append(opts)
        if len(polls) == 1:
            return {"updates": [], "marker": 123}
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "call", poll)
    core.db.execute("""CREATE TEMP TRIGGER fail_marker BEFORE INSERT ON max_poll_cursor
                       BEGIN SELECT RAISE(ABORT, 'test marker'); END""")
    try:
        with pytest.raises(asyncio.CancelledError):
            run(adapter.run())
        assert len(polls) == 2 and "marker" not in polls[-1]["params"]
        assert not healthcheck.healthy()
    finally:
        core.db.execute("DROP TRIGGER fail_marker")
