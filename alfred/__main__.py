import argparse
import logging
import os
import signal
import threading
import time
from alfred.preflight import DeploymentConfig
from alfred.engine import Engine
from alfred.alpaca import AlpacaClient
from alfred.portfolio import PortfolioMonitor, run_monitored_cycle
from alfred.store import Store
from alfred.market_tools import MarketData
from alfred.openai_agent import OpenAIAgent
from alfred.ai_budget import DailyBudget
from alfred.scheduled_agent import ScheduledAgent
from alfred.health import Heartbeat, wait_until
from alfred.scheduler_lock import SchedulerBusy, SchedulerLock
from alfred.adaptive_schedule import AdaptiveSchedule

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = DeploymentConfig.from_env()
    except (ValueError, TypeError, OverflowError):
        raise SystemExit("Invalid deployment configuration; run alfred.preflight") from None
    settings = config.settings
    try:
        lock = SchedulerLock(settings.database_path)
        with lock:
            run_scheduler(config, args.once, lock.database)
    except SchedulerBusy:
        raise SystemExit("Scheduler already running for this database") from None


def run_scheduler(config, once, database_path):
    settings = config.settings
    heartbeat = Heartbeat(os.environ.get("ALFRED_HEALTH_PATH"))
    heartbeat.mark("busy")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with Store(database_path) as store:
        engine = Engine(settings, store)
        broker_config = config.broker
        broker = AlpacaClient(broker_config) if broker_config is not None else None
        monitor = PortfolioMonitor(broker, store) if settings.monitor_enabled else None
        agent = None
        if settings.agent_enabled:
            model_settings = config.model
            sec = config.sec
            budget = DailyBudget(store.connection, model_settings.daily_budget)
            agent = ScheduledAgent(store, broker, MarketData(broker_config),
                                   model_settings.model, lambda: OpenAIAgent(model_settings, daily_budget=budget),
                                   risk_settings=settings.risk_settings, sec=sec, limits=settings.agent_limits)
        cadence = (AdaptiveSchedule(store, settings.adaptive_cadence, settings.interval_seconds)
                   if settings.adaptive_cadence.enabled else None)
        while not stop.is_set():
            heartbeat.mark("busy")
            now = int(time.time())
            interval = settings.interval_seconds
            if cadence is None:
                cycle_id = f"scheduled:{interval}:{now // interval}"
                due = ((now // interval) + 1) * interval
            else:
                cycle_id, due = cadence.reserve(now)
                if cycle_id is None:
                    if once:
                        break
                    wait_until(stop, due, heartbeat)
                    continue
            if agent is None or monitor is not None:
                recorded = run_monitored_cycle(engine, cycle_id, monitor)
                logging.info("mode=%s cycle=%s recorded=%s", settings.mode, cycle_id, recorded)
            if agent is not None and not stop.is_set():
                result = agent.run(cycle_id)
                logging.info("mode=%s cycle=%s agent_status=%s", settings.mode, cycle_id, result.status)
            if cadence is not None:
                finished = int(time.time())
                delay, reason = cadence.choose(
                    finished, config.model.daily_budget if agent is not None else None,
                    config.model.budget if agent is not None else None)
                due = cadence.finish(cycle_id, finished, delay, reason)
                logging.info("cycle=%s adaptive_delay=%s reason=%s", cycle_id, delay, reason)
            if once:
                break
            wait_until(stop, due, heartbeat)
    heartbeat.mark("stopped")

if __name__ == "__main__":
    main()
