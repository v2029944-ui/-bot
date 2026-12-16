import json
import os
import sqlite3
import time
from contextlib import closing

import httpx
import pytest
from conftest import FakeAdapter, run

import core
import max_queue
import updater
from tg import Telegram


def test_telegram_long_post_resumes_text_without_resending_media(tmp_path):
    class Bot:
        def __init__(self):
            self.photos = 0
            self.messages = 0

        async def send_photo(self, *args, **kwargs):
            self.photos += 1

        async def send_message(self, *args, **kwargs):
            self.messages += 1
            if self.messages == 1:
                raise RuntimeError("lost text")

    async def scenario():
        adapter = Telegram.__new__(Telegram)
        adapter.channel = "-100"
        adapter.bot = Bot()
        adapter.admins, adapter.approvers, adapter.allowed = [], [], set()
        photo = tmp_path / "p.jpg"
        photo.write_bytes(b"x")
        stages = []
        with pytest.raises(RuntimeError):
            await adapter.publish(str(photo), "x" * 1200, progress=stages.append)
        assert stages == ["media", "text_started"]
        await adapter.publish(str(photo), "x" * 1200, resume={"media": True, "text_started": True}, progress=stages.append)
        assert adapter.bot.photos == 1
        assert adapter.bot.messages == 2
        assert stages == ["media", "text_started", "text_started", "text"]

    run(scenario())


def test_publication_persists_partial_telegram_stage_and_resumes(monkeypatch, llm, png):
    class Resumable(FakeAdapter):
        publish_only = True
        supports_publish_resume = True
        channel = "-200"

        def __init__(self):
            super().__init__("tg", admins=())
            self.calls = []

        async def publish(self, photo, post, video=None, media=None, resume=None, progress=None):
            self.calls.append(dict(resume or {}))
            if not (resume or {}).get("media"):
                progress("media")
                raise RuntimeError("text send failed")
            progress("text")

    mx = FakeAdapter("max", ["5"], admins=["5"])
    mx.channel = "-100"
    tg = Resumable()
    core.ADAPTERS.update(max=mx, tg=tg)
    did = run(core.submit(mx, "9", "Author", "Caption", png))

    ok, _ = run(core.on_action(mx, "5", "okyes", did, 1))
    assert not ok
    d = core.get(did)
    assert json.loads(d["publish_progress"])["tg"] == {"media": True}
    assert core._parse_marks(d["published_to"]) == {"max": "done", "tg": "unknown"}
    text, rows = core.publication_view(d, mx)
    assert "медиа опубликовано, текст не отправлен" in text
    assert not any("Проверил: пост есть в Telegram" in label for row in rows for label, _ in row)

    ok, _ = run(core.on_action(mx, "5", "okforce", did, 1))
    assert ok
    assert tg.calls == [{}, {"media": True}]


def test_recovery_skips_confirmed_telegram_text_without_saving_channel_history():
    mx = FakeAdapter("max", ["5", "9"], admins=["5"])
    mx.channel = "-100"
    sender = Telegram.__new__(Telegram)
    sender.channel = "-200"
    core.ADAPTERS.update(max=mx, tg=sender)
    now = time.time()
    core.db.execute("""INSERT INTO drafts(id, platform, author_id, source_text, post, status, created,
                                           published_to, publication_channels, publish_progress)
                       VALUES(1,'max','9','Описание',?,'publishing',?,'max,tg?',
                              '{"max":"-100","tg":"-200"}','{"tg":{"media":true,"text":true}}')""",
                    ("x" * 1200, now))
    core.db.commit()
    # The Telegram adapter has no transport in this test. Any resend would fail.
    core.startup()
    assert "Telegram — ✅ опубликовано" in core.publication_view(core.get(1), mx)[0]
    assert run(core.on_action(mx, "5", "okyes", 1, 1))[0]
    assert core.get(1)["publication_receipt"] == "{}"
    core.startup()
    saved = core.get(1)
    assert saved["post"] == "" and saved["author_id"] == ""
    status = mx.sent("menu")[-1][2]
    assert "Telegram — ✅ опубликовано (канал -200)" in status
    assert saved["publication_receipt"] == saved["publication_channels"] == "{}"
    assert all(payload != "m:published" for row in core.menu_for(mx, "5") for _, payload in row)
    assert "Этот пост уже обработан." in run(core.on_action(mx, "5", "pubstatus", 1, 1))[1]


def test_startup_clears_old_publication_receipts_and_keeps_deduplication():
    core.db.execute("""INSERT INTO drafts(id, platform, status, cleaned, source_key,
                                           published_at, publication_receipt)
                       VALUES(1,'max','published',2,'source',42,'{"max":"-100"}')""")
    core.db.commit()
    core.startup()
    saved = core.get(1)
    assert saved["publication_receipt"] == "{}"
    assert saved["status"] == "published"
    assert saved["source_key"] == "source"
    assert saved["published_at"] == 42


def test_rate_limit_survives_new_database_connection(monkeypatch, tg, llm, png):
    monkeypatch.setenv("RATE_LIMIT_PER_HOUR", "1")
    run(core.submit(tg, "9", "Author", "one", png))
    with closing(sqlite3.connect(core.DATA / "drafts.db")) as reopened, monkeypatch.context() as patch:
        reopened.row_factory = sqlite3.Row
        patch.setattr(core, "db", reopened)
        with pytest.raises(core.RateLimited):
            run(core.submit(tg, "9", "Author", "two", png))
        assert reopened.execute("SELECT COUNT(*) FROM rate_events").fetchone()[0] == 1


def test_candidate_tests_do_not_receive_production_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_TOKEN", "max-secret")
    monkeypatch.setenv("TG_TOKEN", "tg-secret")
    monkeypatch.setenv("LLM_API_KEY", "llm-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-secret")
    env = updater.candidate_test_env("candidate", tmp_path)
    assert env["PYTHONPATH"] == "candidate"
    assert env["DATA_DIR"] == str(tmp_path)
    assert env["HOME"] != os.environ.get("HOME")
    assert env["HOME"].startswith(str(tmp_path.parent))
    for name in ("MAX_TOKEN", "TG_TOKEN", "LLM_API_KEY", "ANTHROPIC_API_KEY"):
        assert name not in env


def test_housekeeping_removes_only_old_terminal_queue_history(monkeypatch):
    monkeypatch.setenv("DRAFT_TTL_DAYS", "0")
    old = time.time() - 31 * 86400
    core.db.execute("INSERT INTO max_inbox(event_key,payload,state,created) VALUES('old-done','', 'done',?)", (old,))
    core.db.execute("INSERT INTO max_inbox(event_key,payload,state,created) VALUES('old-failed','', 'failed',?)", (old,))
    core.db.execute("INSERT INTO command_results(event_key,operation,result,created) VALUES('e','o','null',?)", (old,))
    core.db.execute("INSERT INTO max_actions(event_key,uid,payload,state,created) VALUES('a','1','', 'done',?)", (old,))
    core.db.commit()
    core.housekeeping()
    assert core.db.execute("SELECT 1 FROM max_inbox WHERE event_key='old-done'").fetchone() is None
    assert core.db.execute("SELECT 1 FROM command_results WHERE event_key='e'").fetchone() is None
    assert core.db.execute("SELECT 1 FROM max_actions WHERE event_key='a'").fetchone() is None
    assert core.db.execute("SELECT state FROM max_inbox WHERE event_key='old-failed'").fetchone()[0] == "failed"


def test_openai_read_timeout_is_ambiguous_and_not_retried(monkeypatch):
    real = httpx.AsyncClient
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("reply lost", request=request)

    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(core, "PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.test/v1")
    with pytest.raises(core.AmbiguousGeneration):
        run(core._openai("sys", "text", None))
    assert len(calls) == 1


def test_ambiguous_generation_stops_durable_queue_after_first_attempt():
    class Adapter:
        admins = []

        async def on_message(self, message, source_key=None):
            raise core.AmbiguousGeneration("unknown result")

        async def notify(self, uid, text):
            pass

    core.db.execute("INSERT INTO max_inbox(event_key,payload,created) VALUES(?,?,?)",
                    ("ambiguous", json.dumps({"message": {}}), time.time()))
    core.db.commit()
    assert run(max_queue.Worker(Adapter()).process_once())
    row = core.db.execute("SELECT state,attempts,error FROM max_inbox WHERE event_key='ambiguous'").fetchone()
    assert row["state"] == "failed" and row["attempts"] == 1
    assert "unknown result" in row["error"]


def test_stale_seen_button_cannot_complete_known_partial_publication(mx, llm, png):
    mx.channel = "-100"
    tg = FakeAdapter("tg", admins=())
    tg.publish_only, tg.channel = True, "-200"
    core.ADAPTERS["tg"] = tg
    did = run(core.submit(mx, "9", "Author", "Caption", png))
    core._set(did, published_to="tg?", publish_progress=json.dumps({"tg": {"media": True}}))
    ok, text = run(core.on_action(mx, "5", "seen_tg", did, 1))
    assert not ok and "текст точно не отправлен" in text
    assert core._parse_marks(core.get(did)["published_to"])["tg"] == "unknown"


def test_housekeeping_keeps_command_result_for_pending_replay(monkeypatch):
    monkeypatch.setenv("DRAFT_TTL_DAYS", "0")
    old = time.time() - 31 * 86400
    core.db.execute("INSERT INTO max_actions(event_key,uid,payload,state,created) VALUES('pending-old','1','{}','pending',?)", (old,))
    core.db.execute("INSERT INTO command_results(event_key,operation,result,created) VALUES('pending-old','mutation','null',?)", (old,))
    core.db.commit()
    core.housekeeping()
    assert core.db.execute(
        "SELECT 1 FROM command_results WHERE event_key='pending-old' AND operation='mutation'").fetchone()


@pytest.mark.parametrize("status, exc_type", [
    (401, core.PermanentGeneration),
    (503, core.AmbiguousGeneration),
])
def test_openai_status_classification_stops_unsafe_retries(monkeypatch, status, exc_type):
    real = httpx.AsyncClient
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, text="provider error")

    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(core, "PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.test/v1")
    with pytest.raises(exc_type):
        run(core._openai("sys", "text", None))
    assert len(calls) == 1


def test_permanent_generation_stops_durable_queue_after_first_attempt():
    class Adapter:
        admins = []

        async def on_message(self, message, source_key=None):
            raise core.PermanentGeneration("bad key")

        async def notify(self, uid, text):
            pass

    core.db.execute("INSERT INTO max_inbox(event_key,payload,created) VALUES(?,?,?)",
                    ("permanent", json.dumps({"message": {}}), time.time()))
    core.db.commit()
    assert run(max_queue.Worker(Adapter()).process_once())
    row = core.db.execute("SELECT state,attempts,error FROM max_inbox WHERE event_key='permanent'").fetchone()
    assert row["state"] == "failed" and row["attempts"] == 1
    assert "bad key" in row["error"]
