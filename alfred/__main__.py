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
        separate_monitor = settings.monitor_interval_seconds is not None
        cadence = (AdaptiveSchedule(store, settings.adaptive_cadence, settings.interval_seconds)
                   if settings.adaptive_cadence.enabled and (not separate_monitor or agent is not None)
                   else None)
        next_monitor = next_agent = 0
        while not stop.is_set():
            heartbeat.mark("busy")
            now = int(time.time())
            interval = settings.interval_seconds
            if separate_monitor:
                monitor_interval = settings.monitor_interval_seconds
                if now >= next_monitor:
                    monitor_id = f"monitor:{monitor_interval}:{now // monitor_interval}"
                    if not store.has_cycle(monitor_id):
                        recorded = run_monitored_cycle(engine, monitor_id, monitor)
                        logging.info("mode=%s cycle=%s recorded=%s", settings.mode, monitor_id, recorded)
                    next_monitor = ((now // monitor_interval) + 1) * monitor_interval
                if agent is None or stop.is_set():
                    if once or stop.is_set():
                        break
                    wait_until(stop, next_monitor, heartbeat)
                    continue
                # Monitoring may have taken time. Re-evaluate the AI deadline.
                now = int(time.time())
                if cadence is None and now < next_agent:
                    if once:
                        break
                    wait_until(stop, min(next_monitor, next_agent), heartbeat)
                    continue
            if cadence is None:
                cycle_id = f"scheduled:{interval}:{now // interval}"
                due = ((now // interval) + 1) * interval
            else:
                cycle_id, due = cadence.reserve(now)
                if cycle_id is None:
                    if once:
                        break
                    wait_until(stop, min(next_monitor, due) if separate_monitor else due, heartbeat)
                    continue
            if not separate_monitor and (agent is None or monitor is not None):
                recorded = run_monitored_cycle(engine, cycle_id, monitor)
                logging.info("mode=%s cycle=%s recorded=%s", settings.mode, cycle_id, recorded)
            if agent is not None and not stop.is_set():
                result = agent.run(cycle_id)
                logging.info("mode=%s cycle=%s agent_status=%s", settings.mode, cycle_id, result.status)
            if cadence is not None:
                finished = int(time.time())
                daily_limit = config.model.daily_budget if agent is not None else None
                cycle_limit = config.model.budget if agent is not None else None
                if settings.market_session_cadence_enabled:
                    delay, reason = cadence.choose_with_session(finished, broker, daily_limit, cycle_limit)
                else:
                    delay, reason = cadence.choose(finished, daily_limit, cycle_limit)
                due = cadence.finish(cycle_id, finished, delay, reason)
                logging.info("cycle=%s adaptive_delay=%s reason=%s", cycle_id, delay, reason)
            if once:
                break
            if separate_monitor:
                next_agent = due
                due = min(next_monitor, due)
            wait_until(stop, due, heartbeat)
    heartbeat.mark("stopped")

if __name__ == "__main__":
    main()
