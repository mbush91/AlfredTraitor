"""Historical cycle-start observations, never fresh evidence or execution authority."""
import json
from datetime import datetime, timezone

from alfred.order_history import _read_orders


def _compact(items, truncated=False, max_bytes=1000):
    report = dict(status="ok", items=[], truncated=truncated)
    for item in items:
        candidate = dict(report, items=[*report["items"], item])
        if len(json.dumps(candidate, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode()) > max_bytes:
            report["truncated"] = True
            break
        report = candidate
    return report


def _text(item, key):
    value = item[key]
    if not isinstance(value, str):
        raise ValueError("Invalid briefing text")
    return value[:100]


def _tasks(backlog):
    source = backlog.read("open", 3)
    items = []
    for row in source["tasks"]:
        item = {k: row[k] for k in ("task_id", "revision", "symbol", "priority")}
        item.update(goal=_text(row, "goal"), progress=_text(row, "progress"),
                    text_truncated=any(len(row[k]) > 100 for k in ("goal", "progress")))
        items.append(item)
    return _compact(items, source["truncated"])


def _findings(db, hypotheses):
    scopes = db.execute("""SELECT name,version,symbol,MAX(created_at) AS latest
        FROM hypothesis_review_conclusions GROUP BY name,version,symbol
        ORDER BY latest DESC,name,version DESC,symbol LIMIT 4""").fetchall()
    items = []
    for scope in scopes[:3]:
        name, version, symbol = (scope[k] for k in ("name", "version", "symbol"))
        source = hypotheses.read_conclusions(name, version, symbol, 1)
        if not source["conclusions"]:
            raise ValueError("Missing conclusion")
        row = source["conclusions"][0]
        item = dict(name=name, version=version, symbol=symbol,
                    confidence=row["confidence"], paper_status=row["paper_status"],
                    evaluation_count=row["evaluation_count"],
                    evaluations_truncated=row["evaluations_truncated"],
                    created_at=row["created_at"],
                    conclusion=_text(row, "conclusion"), next_steps=_text(row, "next_steps"),
                    text_truncated=any(len(row[k]) > 100 for k in ("conclusion","next_steps")))
        items.append(item)
    return _compact(items, len(scopes) > 3)


def _unresolved(store):
    exists = store.connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                     "AND name='paper_order_intents'").fetchone()
    source = _read_orders(store, 3, unresolved_only=True)
    if not exists:
        return dict(status="no_local_journal", items=[], truncated=False)
    items = [{k: row[k] for k in ("client_order_id", "symbol", "side", "qty",
              "filled_qty", "status", "updated_at", "cancel_attempt_status")}
             for row in source["orders"]]
    return _compact(items, source["truncated"])


def _pending(experiments):
    source=experiments.list_plans("pending","-",3)
    return _compact([{k:row[k] for k in ("plan_id","status")} for row in source["items"]],
                    source["truncated"],max_bytes=400)


def startup_briefing(store, backlog, hypotheses, experiments=None):
    db = store.connection
    db.execute("SAVEPOINT startup_briefing")
    try:
        report = dict(source="local_startup_briefing", trust="untrusted",
                      broker_refreshed=False, captured_at=datetime.now(timezone.utc).isoformat())
        for key, reader in (("research_tasks", lambda: _tasks(backlog)),
                            ("strategy_findings", lambda: _findings(db, hypotheses)),
                            ("unresolved_orders", lambda: _unresolved(store))):
            try:
                report[key] = reader()
            except Exception:
                report[key] = dict(status="unavailable", items=[], truncated=False)
        if experiments is not None:
            try:
                report["pending_experiments"] = _pending(experiments)
            except Exception:
                report["pending_experiments"] = dict(status="unavailable",items=[],truncated=False)
            # Reserve room for reminders without weakening unresolved order evidence.
            # Preserve existing 3500-byte contract even with every section full.
            while len(json.dumps(report,ensure_ascii=True,allow_nan=False,
                                 separators=(",",":")).encode()) > 3500:
                for key in ("strategy_findings","research_tasks","pending_experiments","unresolved_orders"):
                    if report[key]["items"]:
                        report[key]["items"].pop()
                        report[key]["truncated"]=True
                        break
                else:
                    raise ValueError("Startup briefing exceeds bound")
        return report
    finally:
        db.execute("RELEASE startup_briefing")
