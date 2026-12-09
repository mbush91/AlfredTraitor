"""Independent local monitoring probe, not an execution authorization check."""
import json
import os
import sqlite3
from datetime import datetime, timezone

from alfred.config import Settings
from alfred.health import BUSY_TIMEOUT, healthy
from alfred.operational_status import operational_status


def _fresh(value, now, limit):
    if not isinstance(value, str):
        return False
    try:
        date = datetime.fromisoformat(value)
        return date.utcoffset() is not None and 0 <= (now - date).total_seconds() <= limit
    except (ValueError, OverflowError, TypeError):
        return False


def evaluate_alerts(report, settings, *, alive, now):
    """Return fixed codes only, using operator configuration and local observations."""
    alerts = []
    if alive is not True:
        alerts.append("scheduler_unhealthy")
    # A cycle may start near a boundary and take up to the health deadline.
    freshness = settings.interval_seconds + BUSY_TIMEOUT
    monitoring = report["monitoring"]
    agent = report["agent"]
    orders = report["orders"]

    if settings.monitor_enabled or not settings.agent_enabled:
        if not _fresh(monitoring["last_decision_at"], now, freshness):
            alerts.append("monitor_cycle_stale")
        if settings.monitor_enabled:
            if monitoring["status"] != "reconciliation_reported_success":
                alerts.append("monitor_not_successful")
            if not _fresh(report["portfolio"]["last_snapshot_at"], now, freshness):
                alerts.append("portfolio_snapshot_stale")
        elif monitoring["status"] not in ("disabled_at_last_cycle", "reconciliation_reported_success"):
            alerts.append("monitor_not_successful")

    status = agent["latest_status"]
    if settings.agent_enabled:
        if not _fresh(agent["started_at"], now, freshness):
            alerts.append("agent_cycle_stale")
        if status == "running":
            if not _fresh(agent["started_at"], now, BUSY_TIMEOUT):
                alerts.append("agent_cycle_stalled")
        elif status not in ("completed", "not_observed"):
            alerts.append("agent_cycle_failed")
        elif status == "completed" and not _fresh(agent["finished_at"], now, freshness):
            alerts.append("agent_cycle_stale")
    unfinished = agent["unfinished_count"]
    active_allowance = int(settings.agent_enabled and alive is True and status == "running"
                           and _fresh(agent["started_at"], now, BUSY_TIMEOUT))
    if unfinished is not None and unfinished > active_allowance:
        alerts.append("agent_unfinished_cycles")
    if orders["unconfirmed"] is not None and orders["unconfirmed"] > 0:
        alerts.append("unconfirmed_orders")
    if orders["ambiguous_cancellations"] is not None and orders["ambiguous_cancellations"] > 0:
        alerts.append("ambiguous_cancellations")
    return list(dict.fromkeys(alerts))


def main():
    try:
        settings = Settings.from_env()
        report = operational_status(settings.database_path)
        alerts = evaluate_alerts(report, settings,
                                 alive=healthy(os.environ.get("ALFRED_HEALTH_PATH")),
                                 now=datetime.now(timezone.utc))
    except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
        print(json.dumps({"alerts": ["status_unavailable"], "broker_refreshed": False,
                          "execution_readiness_verified": False}))
        return 2
    print(json.dumps({"alerts": alerts, "broker_refreshed": False,
                      "execution_readiness_verified": False}))
    return 1 if alerts else 0


if __name__ == "__main__":
    raise SystemExit(main())
