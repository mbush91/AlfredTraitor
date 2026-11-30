import argparse
import logging
import signal
import threading
import time
from alfred.config import Settings
from alfred.engine import Decision, Engine
from alfred.store import Store

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with Store(settings.database_path) as store:
        engine = Engine(settings, store)
        while not stop.is_set():
            now = int(time.time())
            interval = settings.interval_seconds
            cycle_id = f"scheduled:{interval}:{now // interval}"
            # No market/model adapter exists yet; absent evidence means HOLD.
            recorded = engine.run_cycle(cycle_id, lambda: Decision(
                "", "HOLD", "Research and model adapters are not configured in this release"))
            logging.info("mode=%s cycle=%s recorded=%s", settings.mode, cycle_id, recorded)
            if args.once:
                break
            stop.wait(max(0, ((now // interval) + 1) * interval - time.time()))

if __name__ == "__main__":
    main()
