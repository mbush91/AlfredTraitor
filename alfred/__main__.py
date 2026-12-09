import argparse
import logging
import os
import signal
import threading
import time
from alfred.config import Settings
from alfred.engine import Engine
from alfred.alpaca import AlpacaClient, AlpacaConfig
from alfred.portfolio import PortfolioMonitor, run_monitored_cycle
from alfred.store import Store
from alfred.market_tools import MarketData
from alfred.openai_agent import OpenAIAgent, OpenAISettings
from alfred.scheduled_agent import ScheduledAgent
from alfred.sec_research import SecResearch
from alfred.health import Heartbeat, wait_until
from alfred.scheduler_lock import SchedulerBusy, SchedulerLock

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = Settings.from_env()
    try:
        lock = SchedulerLock(settings.database_path)
        with lock:
            run_scheduler(settings, args.once, lock.database)
    except SchedulerBusy:
        raise SystemExit("Scheduler already running for this database") from None


def run_scheduler(settings, once, database_path):
    heartbeat = Heartbeat(os.environ.get("ALFRED_HEALTH_PATH"))
    heartbeat.mark("busy")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with Store(database_path) as store:
        engine = Engine(settings, store)
        broker_config = (AlpacaConfig.from_env()
                         if settings.monitor_enabled or settings.agent_enabled else None)
        broker = AlpacaClient(broker_config) if broker_config is not None else None
        monitor = PortfolioMonitor(broker, store) if settings.monitor_enabled else None
        agent = None
        if settings.agent_enabled:
            model_settings = OpenAISettings.from_env()
            sec_user_agent = os.environ.get("SEC_USER_AGENT", "")
            sec = SecResearch(sec_user_agent) if sec_user_agent else None
            agent = ScheduledAgent(store, broker, MarketData(broker_config),
                                   model_settings.model, lambda: OpenAIAgent(model_settings),
                                   risk_settings=settings.risk_settings, sec=sec)
        while not stop.is_set():
            heartbeat.mark("busy")
            now = int(time.time())
            interval = settings.interval_seconds
            cycle_id = f"scheduled:{interval}:{now // interval}"
            if agent is None or monitor is not None:
                recorded = run_monitored_cycle(engine, cycle_id, monitor)
                logging.info("mode=%s cycle=%s recorded=%s", settings.mode, cycle_id, recorded)
            if agent is not None and not stop.is_set():
                result = agent.run(cycle_id)
                logging.info("mode=%s cycle=%s agent_status=%s", settings.mode, cycle_id, result.status)
            if once:
                break
            wait_until(stop, ((now // interval) + 1) * interval, heartbeat)
    heartbeat.mark("stopped")

if __name__ == "__main__":
    main()
