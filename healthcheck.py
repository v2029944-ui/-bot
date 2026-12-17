"""Liveness of the MAX polling loop. No bot imports, network or database access."""
import os
import time
from pathlib import Path

MAX_AGE = 120


def reset():
    if path := os.getenv("POLL_HEARTBEAT"):
        Path(path).unlink(missing_ok=True)


def record_poll():
    if path := os.getenv("POLL_HEARTBEAT"):
        target = Path(path)
        pending = target.with_suffix(".tmp")
        pending.write_text(str(time.monotonic()), encoding="ascii")
        pending.replace(target)


def healthy():
    try:
        last = float(Path(os.environ["POLL_HEARTBEAT"]).read_text(encoding="ascii"))
    except (OSError, ValueError, KeyError):
        return False
    return 0 <= time.monotonic() - last < MAX_AGE


if __name__ == "__main__":
    raise SystemExit(0 if healthy() else 1)
