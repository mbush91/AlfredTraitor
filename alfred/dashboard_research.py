"""Read-only research dashboard projections, never a strategy ranking."""
import json
import re
import sqlite3
from types import SimpleNamespace

from alfred.hypotheses import HypothesisJournal, _name, _integer, _MAX_VERSION
from alfred.research_memory import _replay_summary
from alfred.dashboard_execution import _row
from alfred.market_tools import _time
from alfred.operational_status import _timestamp

LIMIT = 10


def _section():
    return dict(status="not_observed",items=[],truncated=False)


def _symbol(value):
    return isinstance(value,str) and re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}",value) is not None


def _project_replay(evidence):
    fields=("tool","symbol","timeframe","feed","fold_count","strategy_return_ratio",
            "benchmark_return_ratio")
    item={key:evidence[key] for key in fields}
    item.update(start=_time(evidence["start"]).isoformat(),
                end=_time(evidence["end"]).isoformat(),
                finished_at=_time(evidence["finished_at"]).isoformat(),
                cost_bps=evidence["parameters"]["cost_bps"],
                family=evidence["parameters"].get("family","sma"))
    return item


def _recent_replays(db,tables):
    report=_section()
    required={"agent_calls","agent_cycles"}
    if not required & tables:
        return report
    if not required <= tables:
        return dict(report,status="unavailable")
    try:
        rows=db.execute("""SELECT a.cycle_id,a.call_id,a.sequence,a.tool,
            a.arguments_json,a.result_json,c.model,c.finished_at
            FROM agent_calls a JOIN agent_cycles c ON a.cycle_id=c.cycle_id
            WHERE a.status='ok' AND c.finished_at IS NOT NULL AND c.status!='running'
            AND a.tool IN ('sma_replay','sma_holdout','sma_walk_forward','strategy_replay','strategy_holdout','strategy_walk_forward')
            ORDER BY c.finished_at DESC,a.cycle_id DESC,a.sequence DESC LIMIT ?""",
            (LIMIT+1,)).fetchall()
        report.update(status="ok" if rows else "not_observed",truncated=len(rows)>LIMIT)
        for row in rows[:LIMIT]:
            try:
                symbol=json.loads(row["arguments_json"])["symbol"]
                if not _symbol(symbol):
                    raise ValueError("Invalid symbol")
                item=dict(_project_replay(_replay_summary(row,symbol)),status="ok")
            except (ValueError,KeyError,TypeError,ArithmeticError,AttributeError):
                item=dict(status="unavailable")
            report["items"].append(item)
        return report
    except sqlite3.Error:
        return dict(_section(),status="unavailable")


def _hypotheses(db,tables):
    report=_section()
    if "strategy_hypotheses" not in tables:
        return report
    try:
        rows=db.execute("""SELECT name,version,substr(statement,1,512) AS statement,
            substr(evaluation_plan,1,512) AS evaluation_plan,created_at,
            length(statement)>512 OR length(evaluation_plan)>512 AS text_truncated
            FROM strategy_hypotheses ORDER BY created_at DESC,name,version DESC LIMIT ?""",
            (LIMIT+1,)).fetchall()
        report.update(status="ok" if rows else "not_observed",truncated=len(rows)>LIMIT)
        for row in rows[:LIMIT]:
            if not _name(row["name"]) or not _integer(row["version"],1,_MAX_VERSION):
                report["items"].append(dict(status="unavailable"))
            else:
                report["items"].append(dict(dict(row),status="ok",created_at=_timestamp(row["created_at"])))
        return report
    except sqlite3.Error:
        return dict(_section(),status="unavailable")


def _scopes(db,tables):
    report=_section()
    sources=[]
    if "hypothesis_evaluations" in tables:
        sources.append("""SELECT name,version,CASE WHEN json_valid(evidence_json)
            THEN json_extract(evidence_json,'$.symbol') END AS symbol FROM hypothesis_evaluations""")
    if "hypothesis_review_conclusions" in tables:
        sources.append("SELECT name,version,symbol FROM hypothesis_review_conclusions")
    if {"hypothesis_order_links","paper_order_intents"} <= tables:
        sources.append("""SELECT l.name,l.version,o.symbol FROM hypothesis_order_links l
            JOIN paper_order_intents o ON l.client_order_id=o.client_order_id""")
    if not sources:
        return report
    try:
        rows=db.execute("SELECT name,version,symbol FROM ("+" UNION ".join(sources)+
                        ") GROUP BY name,version,symbol ORDER BY name,version,symbol LIMIT ?",
                        (LIMIT+1,)).fetchall()
        report.update(status="ok" if rows else "not_observed",truncated=len(rows)>LIMIT)
        local=SimpleNamespace(connection=db)
        journal=HypothesisJournal.read_only(local)
        for row in rows[:LIMIT]:
            name,version,symbol=tuple(row)
            item=dict(name=None,version=None,symbol=None,evaluation_status="unavailable",
                      evaluations=[],evaluations_truncated=False,paper_status="unavailable",
                      paper_gross_pnl_usd=None,conclusion_status="unavailable",conclusion=None,
                      conclusions_truncated=False)
            report["items"].append(item)
            if not _name(name) or not _integer(version,1,_MAX_VERSION) or not _symbol(symbol):
                continue
            item.update(name=name,version=version,symbol=symbol)
            paper=_row(local,symbol,(name,version))
            item.update(paper_status=paper["status"],paper_gross_pnl_usd=paper["gross_pnl_usd"])
            try:
                review=journal.review(name,version,symbol,2,100)
                evaluations=[_project_replay(entry["evidence"]) for entry in review["evaluations"]]
                item.update(evaluation_status="ok" if evaluations else "not_observed",
                            evaluations=evaluations,evaluations_truncated=review["evaluations_truncated"])
            except (ValueError,sqlite3.Error,TypeError,KeyError,ArithmeticError):
                pass
            try:
                if "hypothesis_review_conclusions" not in tables:
                    item["conclusion_status"]="not_observed"
                    continue
                notes=journal.read_conclusions(name,version,symbol,1)
                note=notes["conclusions"][0] if notes["conclusions"] else None
                projection=None if note is None else {k:note[k] for k in (
                    "confidence","conclusion","weaknesses","next_steps","evaluation_count",
                    "evaluations_truncated")}
                if note is not None:
                    projection["created_at"]=_timestamp(note["created_at"])
                    # Source status is historical; avoid echoing unexpected arbitrary strings.
                    from alfred.dashboard_execution import _STATES
                    projection["review_paper_status"]=(note["paper_status"] if note["paper_status"] in _STATES else "unknown")
                item.update(conclusion_status="ok" if note else "not_observed",
                            conclusion=projection,conclusions_truncated=notes["truncated"])
            except (ValueError,sqlite3.Error,TypeError,KeyError,ArithmeticError):
                pass
        return report
    except (sqlite3.Error,ValueError,TypeError):
        return dict(_section(),status="unavailable")


def research_effectiveness(db,tables):
    return dict(strategy_validated=False,evidence_independence_verified=False,
                evaluation_prespecification_verified=False,broker_refreshed=False,
                recent_replays=_recent_replays(db,tables),hypotheses=_hypotheses(db,tables),
                scopes=_scopes(db,tables))
