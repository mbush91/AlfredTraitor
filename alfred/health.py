"""Local scheduler liveness only; never checks providers or authorizes execution."""
import json
import math
import os
import tempfile
import time
from pathlib import Path

IDLE_TIMEOUT = 90
BUSY_TIMEOUT = 900
HEARTBEAT_INTERVAL = 30


class Heartbeat:
    def __init__(self, path, clock=time.monotonic):
        self.path = Path(path) if path is not None else None
        self.clock = clock

    def mark(self, phase):
        if phase not in ("idle", "busy", "stopped"):
            raise ValueError("Invalid heartbeat phase")
        if self.path is None:
            return
        fd, name = tempfile.mkstemp(prefix=".heartbeat-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"phase": phase, "at": self.clock(), "pid": os.getpid()},
                          stream, allow_nan=False)
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)


def healthy(path, now=None):
    if path is None:
        return False
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(1025)
        if len(raw) > 1024:
            return False
        state = json.loads(raw)
        if not isinstance(state, dict):
            return False
        phase, at, pid = state["phase"], state["at"], state["pid"]
        if phase not in ("idle", "busy"):
            return False
        if type(at) not in (int, float) or not math.isfinite(at):
            return False
        if type(pid) is not int or not 0 < pid <= 2**31 - 1:
            return False
        age = (time.monotonic() if now is None else now) - at
        if not 0 <= age <= (IDLE_TIMEOUT if phase == "idle" else BUSY_TIMEOUT):
            return False
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return False


def wait_until(stop, deadline, heartbeat, wall_clock=time.time):
    """Refresh idle progress while retaining the existing UTC cycle boundary."""
    while not stop.is_set():
        heartbeat.mark("idle")
        remaining = deadline - wall_clock()
        if remaining <= 0 or stop.wait(min(HEARTBEAT_INTERVAL, remaining)):
            return


def main():
    path = os.environ.get("ALFRED_HEALTH_PATH")
    if healthy(path):
        print("Scheduler heartbeat healthy")
        return 0
    print("Scheduler heartbeat unavailable or stale")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
