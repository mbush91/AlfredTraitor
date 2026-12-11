"""Offline operator HTML report. No provider calls, listener or execution authority."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

from alfred.adaptive_schedule import _REASONS
from alfred.health import healthy
from alfred.openai_agent import OpenAISettings
from alfred.operational_status import _AGENT_STATUS, _read_operational_status, _timestamp
from alfred.order_history import paper_order_history
from alfred.performance import portfolio_performance
from alfred.dashboard_analytics import allocation, equity_chart
from alfred.dashboard_execution import execution_performance
from alfred.dashboard_research import research_effectiveness
from alfred.experiment_journal import ExperimentJournal


def _section(db, tables, table, query, keys, limit=10):
    if table not in tables:
        return dict(status="not_observed", items=[], truncated=False)
    try:
        rows = db.execute(query, (limit + 1,)).fetchall()
        return dict(status="ok", items=[{key: row[key] for key in keys}
                                     for row in rows[:limit]], truncated=len(rows) > limit)
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return dict(status="unavailable", items=[], truncated=False)


def dashboard_data(path, *, daily_limit=None, now=None, heartbeat_path=None):
    """All journal sections share a single read-only SQLite transaction."""
    now = datetime.now(timezone.utc) if now is None else now
    if now.utcoffset() is None:
        raise ValueError("Timezone required")
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        report = dict(source="local_journal", mode="test", broker_refreshed=False,
                      execution_readiness_verified=False,
                      generated_at=now.astimezone(timezone.utc).isoformat(),
                      scheduler_alive=healthy(heartbeat_path) if heartbeat_path else None)
        report["operations"] = _read_operational_status(db, now=now, daily_limit=daily_limit)
        local = SimpleNamespace(connection=db)
        try:
            perf = portfolio_performance(local, 100, now=now, include_series=True)
            series = perf.pop("series")
            report["equity_series"] = dict(status="ok" if series else "not_observed",
                items=series, truncated=perf["truncated"], cash_flow_adjusted=False,
                broker_refreshed=False)
            # No raw account identifiers, cycle identifiers or account payloads.
            for key in ("first", "last"):
                if perf[key] is not None:
                    perf[key] = {k: perf[key][k] for k in ("captured_at", "equity")}
            report["performance"] = dict(perf, status="ok" if perf["sample_count"] else "not_observed")
        except ValueError:
            report["performance"] = dict(status="unavailable")
            report["equity_series"] = dict(status="unavailable",items=[],truncated=False,
                                           cash_flow_adjusted=False,broker_refreshed=False)
        report["allocation"] = allocation(db, now)
        report["execution_performance"] = execution_performance(db, tables)
        report["research_effectiveness"] = research_effectiveness(db, tables)
        experiment_tables={"experiment_plans","experiment_assessments"}
        lifecycle=dict(status="not_observed",items=[],truncated=False,strategy_validated=False)
        if experiment_tables & tables:
            try:
                if not experiment_tables <= tables:
                    raise ValueError("Incomplete experiment journal")
                lifecycle=ExperimentJournal.read_only(local,now=lambda:now).list_plans("*","-",10)
            except (ValueError,sqlite3.Error,TypeError,ArithmeticError):
                lifecycle["status"]="unavailable"
        report["experiment_lifecycle"]=lifecycle
        orders = dict(status="not_observed", items=[], truncated=False)
        if "paper_order_intents" in tables:
            try:
                source = paper_order_history(local, 10)
                keys = ("symbol", "side", "qty", "limit_price", "filled_qty",
                        "filled_avg_price", "status", "updated_at", "cancel_attempt_status")
                orders = dict(status="ok", items=[{k: item[k] for k in keys}
                    for item in source["orders"]], truncated=source["truncated"])
            except ValueError:
                orders["status"] = "unavailable"
        report["recent_orders"] = orders
        report["recent_cycles"] = _section(db, tables, "agent_cycles", """SELECT
            substr(status,1,64) AS status, substr(summary,1,512) AS summary,
            substr(started_at,1,40) AS started_at, substr(finished_at,1,40) AS finished_at,
            length(summary)>512 AS text_truncated FROM agent_cycles
            ORDER BY started_at DESC, cycle_id DESC LIMIT ?""",
            ("status","summary","started_at","finished_at","text_truncated"))
        for row in report["recent_cycles"]["items"]:
            if row["status"] not in _AGENT_STATUS:
                row["status"] = "unknown"
            for key in ("started_at","finished_at"):
                row[key] = _timestamp(row[key])
        report["research_tasks"] = _section(db, tables, "research_task_revisions", """SELECT
            substr(task_id,1,64) AS task_id, revision, substr(symbol,1,16) AS symbol,
            priority, substr(goal,1,512) AS goal, substr(progress,1,512) AS progress,
            substr(created_at,1,40) AS created_at,
            length(goal)>512 OR length(progress)>512 AS text_truncated
            FROM research_task_revisions t WHERE t.status='open' AND t.revision=(
                SELECT MAX(v.revision) FROM research_task_revisions v WHERE v.task_id=t.task_id)
            ORDER BY priority DESC,created_at ASC,task_id ASC LIMIT ?""",
            ("task_id","revision","symbol","priority","goal","progress","created_at","text_truncated"))
        schedule = dict(status="not_observed", next_due=None, reason=None)
        if "adaptive_schedule" in tables:
            try:
                row = db.execute("SELECT started_at,next_due,reason FROM adaptive_schedule "
                                 "ORDER BY started_at DESC LIMIT 1").fetchone()
                if row is not None:
                    if (type(row["started_at"]) is not int or type(row["next_due"]) is not int
                            or not 0 < row["started_at"] < row["next_due"] <= 253402214400
                            or row["reason"] not in _REASONS):
                        raise ValueError("Invalid schedule")
                    schedule = dict(status="ok", reason=row["reason"],
                        next_due=datetime.fromtimestamp(row["next_due"], timezone.utc).isoformat())
            except (ValueError, sqlite3.Error, OverflowError, OSError):
                schedule["status"] = "unavailable"
        report["schedule"] = schedule
        return report


def _display(value):
    if value is None:
        return "Not observed"
    return escape(str(value), quote=True)


def _metrics(items):
    return '<dl class="metrics">' + "".join(
        "<div><dt>"+escape(label)+"</dt><dd>"+_display(value)+"</dd></div>"
        for label, value in items) + "</dl>"


def _table(section, columns):
    if section["status"] != "ok":
        return "<p>"+_display(section["status"])+"</p>"
    if not section["items"]:
        return "<p>No records in this view.</p>"
    rows = []
    for item in section["items"]:
        rows.append("<tr>"+"".join("<td>"+_display(item.get(key))+
            (" (excerpt)" if key in {"summary","goal","progress","statement","evaluation_plan"} and item.get("text_truncated") else "")+
            "</td>" for key,_ in columns)+"</tr>")
    return ('<div class="scroll"><table><thead><tr>'+"".join("<th>"+escape(label)+"</th>"
        for _,label in columns)+"</tr></thead><tbody>"+"".join(rows)+"</tbody></table></div>"+
        ("<p>Showing a bounded subset; more records exist.</p>" if section["truncated"] else ""))


def _percent(value):
    return None if value is None else format(Decimal(value)*100, ".2f")+"%"


def _research_view(research):
    def replay_row(item):
        return dict(item, strategy_return=_percent(item.get("strategy_return_ratio")),
                    benchmark_return=_percent(item.get("benchmark_return_ratio")))
    replay_columns=[("tool","Method"),("family","Family"),("symbol","Symbol"),("timeframe","Bars"),("feed","Feed"),
                    ("start","Requested start UTC"),("end","Requested end UTC"),
                    ("fold_count","Folds"),("cost_bps","Cost bps / side"),
                    ("strategy_return","Simulated return"),("benchmark_return","Simulated hold return")]
    replays=research["recent_replays"]
    scopes=research["scopes"]
    linked=[]
    conclusions=[]
    for scope in scopes["items"]:
        identity={key:scope[key] for key in ("name","version","symbol")}
        linked.extend(dict(replay_row(evidence),**identity) for evidence in scope["evaluations"])
        note=scope["conclusion"]
        if note is not None:
            conclusions.append(dict(note,**identity))
    linked_table=dict(status=scopes["status"],items=linked,
        truncated=scopes["truncated"] or any(s["evaluations_truncated"] for s in scopes["items"]))
    notes_table=dict(status=scopes["status"],items=conclusions,
        truncated=scopes["truncated"] or any(s["conclusions_truncated"] for s in scopes["items"]))
    identity_columns=[("name","Hypothesis"),("version","Version"),("symbol","Symbol")]
    return ("<p>Simulated returns and local paper outcomes are separate evidence. Evaluation independence, "
            "prespecification and strategy validity have not been verified. No ranking or promotion.</p>"
            "<h3>Recent hypothesis versions</h3>"+
            _table(research["hypotheses"],[("name","Hypothesis"),("version","Version"),("statement","Statement"),
                  ("evaluation_plan","Evaluation plan"),("created_at","Created UTC"),("status","Evidence")])+
            "<h3>Recent simulated replays</h3>"+
            _table(dict(replays,items=[replay_row(i) for i in replays["items"]]),
                   [("status","Evidence")]+replay_columns)+
            "<p>In-sample, held-out and walk-forward simulations are not directly comparable across different windows and assumptions.</p>"
            "<h3>Version-specific evidence coverage</h3>"+
            _table(scopes,identity_columns+[("evaluation_status","Linked simulations"),("paper_status","Local FIFO status"),
                ("paper_gross_pnl_usd","Gross paper P&L USD"),("conclusion_status","Conclusion evidence")])+
            "<h3>Linked held-out simulations</h3>"+
            _table(linked_table,identity_columns[:2]+replay_columns)+
            "<h3>Recorded model conclusions</h3>"+
            _table(notes_table,identity_columns+[("confidence","Subjective confidence"),("conclusion","Conclusion"),
                ("weaknesses","Weaknesses"),("next_steps","Next steps"),("created_at","Recorded UTC"),
                ("evaluation_count","Reviewed simulations"),("review_paper_status","Paper status at review")])+
            "<p>Conclusions describe historical review evidence and may be stale. Paper FIFO is local gross accounting, not verified account profit.</p>")


def _experiment_view(section):
    rows=[]
    for item in section["items"]:
        criteria=item.get("criteria",{})
        met=item["criteria_met"]
        rows.append(dict(item,
            min_return=criteria.get("min_return_bps"),min_excess=criteria.get("min_excess_bps"),
            strategy_return=_percent(item.get("strategy_return_ratio")),
            excess_return=_percent(item.get("excess_return_ratio")),
            outcome="Criteria met" if met is True else "Criteria not met" if met is False else "Not assessed or unavailable"))
    return (_table(dict(section,items=rows),[
        ("plan_id","Plan"),("name","Hypothesis"),("version","Version"),("symbol","Symbol"),
        ("tool","Method"),("status","Lifecycle state"),("min_return","Minimum return bps"),
        ("min_excess","Minimum excess bps"),("strategy_return","Simulated return"),
        ("excess_return","Simulated excess"),("outcome","First-attempt outcome")])+
        "<p>Up to ten plans in identifier order. Only persisted, revalidated assessments display criteria outcomes. A passing simulation is not strategy validation or verified independent evidence. Pending stages are local observations, not instructions to execute trades.</p>")


def render_dashboard(report):
    ops, perf = report["operations"], report["performance"]
    alloc = report["allocation"]
    allocation_rows = dict(alloc,items=[dict(item,weight=_percent(item["equity_ratio"]))
                                         for item in alloc["items"]])
    execution = report["execution_performance"]
    fifo_columns = [("symbol","Symbol"),("status","Accounting status"),("order_count","Orders"),
                    ("fill_count","Fills"),("matched_qty","Matched quantity"),
                    ("remaining_qty","Remaining quantity"),("remaining_cost_basis_usd","Remaining basis USD"),
                    ("gross_pnl_usd","Gross realized P&L USD")]
    monitor, agent, budget = ops["monitoring"], ops["agent"], ops["ai_budget"]
    first, last = perf.get("first") or {}, perf.get("last") or {}
    sections = [
        ("Operational health", _metrics([
            ("Scheduler heartbeat", report["scheduler_alive"]), ("Monitor status", monitor["status"]),
            ("Last monitor cycle", monitor["last_decision_at"]), ("Latest AI status",agent["latest_status"]),
            ("Last AI start",agent["started_at"]),("Unfinished AI cycles",agent["unfinished_count"]),
            ("Unresolved orders",ops["orders"]["outstanding"]),("Unconfirmed orders",ops["orders"]["unconfirmed"]),
            ("Ambiguous cancellations",ops["orders"]["ambiguous_cancellations"]),
            ("Next adaptive evaluation (UTC)",report["schedule"]["next_due"]),
            ("Cadence reason",report["schedule"]["reason"]),("Cadence evidence",report["schedule"]["status"])])),
        ("Historical paper equity", _metrics([
            ("Evidence",perf["status"]),("Latest observed equity (USD)",last.get("equity")),
            ("Latest snapshot (UTC)",last.get("captured_at")),("First snapshot (UTC)",first.get("captured_at")),
            ("Observed equity change (USD)",perf.get("equity_change_usd")),
            ("Observed equity change",_percent(perf.get("equity_change_ratio"))),
            ("Sampled maximum drawdown",_percent(perf.get("max_observed_drawdown_ratio"))),
            ("Snapshot count",perf.get("sample_count"))])+
            "<p>Not cash-flow adjusted or a verified trading return. Latest 100 snapshots at most.</p>"+
            equity_chart(report["equity_series"])),
        ("Portfolio allocation", _metrics([
            ("Evidence",alloc["status"]),("Snapshot (UTC)",alloc["captured_at"]),
            ("Positions",alloc["position_count"]),("Cash (USD)",alloc["cash_usd"]),
            ("Cash / equity",_percent(alloc["cash_equity_ratio"])),
            ("Gross exposure (USD)",alloc["gross_market_value_usd"]),
            ("Net exposure (USD)",alloc["net_market_value_usd"]),
            ("Gross exposure / equity",_percent(alloc["gross_equity_ratio"])),
            ("Net exposure / equity",_percent(alloc["net_equity_ratio"]))])+
            _table(allocation_rows,[("symbol","Symbol"),("qty","Signed quantity"),
                ("market_value_usd","Signed market value (USD)"),("weight","Value / equity")])+
            "<p>Latest persisted paper snapshot; not atomic broker state. Gross sums absolute values; net sums signed values. Ratios require positive equity and need not sum to 100%. Totals cover the entire supported snapshot; top 20 positions by absolute value shown.</p>"),
        ("Realized paper FIFO", _metrics([
            ("Local coverage",execution["status"]),
            ("Calculated symbols",execution["calculated_symbol_count"]),
            ("Owned cohort gross P&L (USD)",execution["total_owned_fifo_gross_pnl_usd"])])+
            _table(dict(status="ok" if execution["symbols"] else execution["status"],
                items=execution["symbols"],truncated=execution["symbols_truncated"]),fifo_columns)+
            "<p>Local owned fills only; assumes zero opening inventory. Not broker-verified cost basis, net profit, or complete account history. Fees excluded. Total withheld if any local symbol cohort is unresolved, invalid or omitted.</p>"),
        ("Hypothesis attribution",_table(dict(status=execution["hypothesis_scope_status"],
            items=execution["hypotheses"],truncated=execution["hypotheses_truncated"]),
            [("name","Hypothesis"),("version","Version")]+fifo_columns)+
            "<p>Prospectively tagged orders and validated replacement lineage, matched using global local FIFO. Mixed-version or untagged matches withhold affected hypothesis results. Not independent strategy validation. Counts cover the whole symbol cohort, not just tagged orders.</p>"),
        ("Estimated AI generation spending", _metrics([
            ("UTC day",budget["utc_day"]),("Evidence",budget["status"]),("Daily cap (USD)",budget["limit_usd"]),
            ("Accounted (USD)",budget["accounted_usd"]),("Remaining (USD)",budget["remaining_usd"]),
            ("Unsettled (USD)",budget["unsettled_usd"]),("Cap reached",budget["cap_reached"])])+
            "<p>Local estimated generation costs; not provider billing.</p>"),
        ("Recent owned paper orders",_table(report["recent_orders"],[
            ("symbol","Symbol"),("side","Side"),("qty","Quantity"),("limit_price","Limit USD"),
            ("filled_qty","Filled"),("filled_avg_price","Average fill USD"),("status","State"),
            ("cancel_attempt_status","Cancel attempt"),("updated_at","Updated UTC")])),
        ("Strategy research effectiveness",_research_view(report["research_effectiveness"])),
        ("Experiment lifecycle",_experiment_view(report["experiment_lifecycle"])),
        ("Prioritized open research",_table(report["research_tasks"],[
            ("task_id","Task"),("symbol","Symbol"),("revision","Revision"),("priority","Priority"),
            ("goal","Goal"),("progress","Progress"),("created_at","Updated UTC")])),
        ("Recent agent decisions",_table(report["recent_cycles"],[
            ("started_at","Started UTC"),("status","Status"),("summary","Model-authored summary")]))
    ]
    body = "".join("<section><h2>"+escape(title)+"</h2>"+content+"</section>" for title,content in sections)
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer"><title>AlfredTraitor | Operator dashboard</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#101820;color:#e4edf5;font:15px/1.5 system-ui,sans-serif}
main{max-width:1200px;margin:auto;padding:24px}h1{font-size:30px;margin:0}h2{font-size:19px;margin:0 0 16px}
p{color:#a6bbcc}section{background:#182630;border:1px solid #314553;border-radius:10px;padding:18px;margin:18px 0}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:0}
.metrics div{background:#12202a;padding:12px;border-radius:6px;overflow-wrap:anywhere}dt{font-size:12px;color:#a6bbcc}
dd{margin:4px 0 0;font-size:18px;font-weight:600;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;text-align:left}th,td{padding:10px;border-bottom:1px solid #314553;vertical-align:top;overflow-wrap:anywhere;min-width:88px;max-width:400px}
th{font-size:12px;color:#a6bbcc}td{white-space:pre-wrap}.notice{border-left:3px solid #d9a84d;padding-left:12px}
</style></head><body><main><h1>AlfredTraitor</h1><p>Private operator dashboard | Generated """+_display(report["generated_at"])+"""</p>
<p class="notice">Historical paper journal only. Broker not refreshed. Execution readiness not verified. Model-authored notes are untrusted. Confidential; do not publish.</p>"""+body+"</main></body></html>"


def main():
    parser = argparse.ArgumentParser(description="Export private local HTML dashboard")
    parser.add_argument("--database",type=Path,
                        default=Path(os.environ.get("DATABASE_PATH","data/alfred.db")))
    args=parser.parse_args()
    try:
        daily_limit = (OpenAISettings.from_env().daily_budget
                       if os.environ.get("AI_AGENT_ENABLED") == "true" else None)
        report=dashboard_data(args.database,daily_limit=daily_limit,
                              heartbeat_path=os.environ.get("ALFRED_HEALTH_PATH"))
        html=render_dashboard(report)
    except (OSError, ValueError, TypeError, sqlite3.Error, ArithmeticError):
        print("Dashboard unavailable",file=sys.stderr)
        return 1
    print(html)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
