import argparse
import logging
import signal
import threading
import time
from alfred.config import Settings
from alfred.engine import Engine
from alfred.alpaca import AlpacaClient, AlpacaConfig
from alfred.portfolio import PortfolioMonitor, run_monitored_cycle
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
        monitor = (PortfolioMonitor(AlpacaClient(AlpacaConfig.from_env()), store)
                   if settings.monitor_enabled else None)
        while not stop.is_set():
            now = int(time.time())
            interval = settings.interval_seconds
            cycle_id = f"scheduled:{interval}:{now // interval}"
            recorded = run_monitored_cycle(engine, cycle_id, monitor)
            logging.info("mode=%s cycle=%s recorded=%s", settings.mode, cycle_id, recorded)
            if args.once:
                break
            stop.wait(max(0, ((now // interval) + 1) * interval - time.time()))

if __name__ == "__main__":
    main()
