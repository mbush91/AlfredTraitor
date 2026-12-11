"""Read-only operator view of local owned paper fills and prospective hypothesis tags."""
from decimal import Decimal, localcontext
import re
import sqlite3
from types import SimpleNamespace

from alfred.fill_activities import paper_fifo_pnl, hypothesis_fifo_pnl

MAX_SYMBOLS = 20
MAX_HYPOTHESES = 20
HISTORY_LIMIT = 100
_STATES = frozenset({"history_limit_exceeded", "unresolved_orders",
    "ambiguous_execution_order", "incomplete_order_fills", "no_fills",
    "no_hypothesis_fills", "unmatched_sale", "mixed_hypothesis_inventory",
    "owned_fifo_calculated", "hypothesis_fifo_calculated"})
_FIELDS = ("order_count","fill_count","matched_qty","remaining_qty",
           "matched_cost_basis_usd","remaining_cost_basis_usd","gross_sale_proceeds_usd")


def _row(store, symbol, target=None):
    result = dict(symbol=symbol,status="unavailable",gross_pnl_usd=None,
                  **dict.fromkeys(_FIELDS))
    if target is not None:
        result.update(name=target[0],version=target[1])
    try:
        if target is None:
            evidence = paper_fifo_pnl(store,symbol,HISTORY_LIMIT)
            key = "owned_fifo_gross_pnl_usd"
        else:
            evidence = hypothesis_fifo_pnl(store,*target,symbol,HISTORY_LIMIT)
            key = "hypothesis_fifo_gross_pnl_usd"
        if evidence["status"] not in _STATES:
            raise ValueError("Unknown FIFO status")
        result.update(status=evidence["status"],gross_pnl_usd=evidence[key],
                      **{field:evidence[field] for field in _FIELDS})
    except (ValueError, sqlite3.Error, TypeError, ArithmeticError, KeyError):
        pass
    return result


def execution_performance(db, tables):
    report = dict(status="not_observed", symbols=[], hypotheses=[],
                  symbols_truncated=False,hypotheses_truncated=False,
                  hypothesis_scope_status="not_observed",calculated_symbol_count=0,
                  total_owned_fifo_gross_pnl_usd=None,
                  broker_refreshed=False,account_history_complete=False,
                  account_cost_basis_verified=False,fees_included=False,
                  opening_inventory_assumed_zero=True,strategy_attribution_verified=False)
    local = SimpleNamespace(connection=db)
    sources = []
    if "paper_order_intents" in tables:
        sources.append("SELECT symbol FROM paper_order_intents")
    if "paper_execution_ledger" in tables:
        sources.append("SELECT symbol FROM paper_execution_ledger")
    if not sources:
        if "paper_execution_coverage" in tables:
            report["status"]="unavailable"
        return report
    try:
        # Include orphan ledger symbols, not just symbols with an owned order.
        rows = db.execute("SELECT symbol FROM ("+" UNION ".join(sources)+
                          ") GROUP BY symbol ORDER BY symbol LIMIT ?",(MAX_SYMBOLS+1,)).fetchall()
        report["symbols_truncated"] = len(rows)>MAX_SYMBOLS
        for row in rows[:MAX_SYMBOLS]:
            symbol=row["symbol"]
            if not isinstance(symbol,str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}",symbol):
                report["symbols"].append(dict(symbol=None,status="unavailable",gross_pnl_usd=None,
                                              **dict.fromkeys(_FIELDS)))
                continue
            report["symbols"].append(_row(local,symbol))
        calculated=[r for r in report["symbols"] if r["status"]=="owned_fifo_calculated"]
        report["calculated_symbol_count"]=len(calculated)
        if report["symbols"]:
            complete=(not report["symbols_truncated"] and all(r["status"] in
                {"owned_fifo_calculated","no_fills"} for r in report["symbols"]))
            report["status"]="ok" if complete else "partial"
            if complete and calculated:
                with localcontext() as ctx:
                    ctx.prec=64
                    report["total_owned_fifo_gross_pnl_usd"]=str(sum(
                        (Decimal(r["gross_pnl_usd"]) for r in calculated),Decimal(0)))
        elif "paper_execution_ledger" in tables and "paper_execution_coverage" not in tables:
            report["status"]="unavailable"
    except (sqlite3.Error,ValueError,TypeError,ArithmeticError):
        report.update(status="unavailable",symbols=[],calculated_symbol_count=0,
                      total_owned_fifo_gross_pnl_usd=None)
    if "hypothesis_order_links" not in tables:
        return report
    if "paper_order_intents" not in tables:
        report["hypothesis_scope_status"]="unavailable"
        return report
    try:
        # Select direct prospective tags joined to owned orders, including
        # unfilled canceled roots whose replacements can carry their tags.
        rows=db.execute("""SELECT DISTINCT l.name,l.version,o.symbol
            FROM hypothesis_order_links l JOIN paper_order_intents o
            ON o.client_order_id=l.client_order_id
            ORDER BY l.name,l.version,o.symbol LIMIT ?""",(MAX_HYPOTHESES+1,)).fetchall()
        report["hypotheses_truncated"]=len(rows)>MAX_HYPOTHESES
        report["hypothesis_scope_status"]="ok" if rows else "not_observed"
        for row in rows[:MAX_HYPOTHESES]:
            name,version,symbol=row["name"],row["version"],row["symbol"]
            if (not isinstance(name,str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}",name)
                    or type(version) is not int or not 1<=version<=1_000_000
                    or not isinstance(symbol,str) or not re.fullmatch(r"[A-Z][A-Z0-9.]{0,15}",symbol)):
                report["hypotheses"].append(dict(name=None,version=None,symbol=None,
                    status="unavailable",gross_pnl_usd=None,**dict.fromkeys(_FIELDS)))
                continue
            report["hypotheses"].append(_row(local,symbol,(name,version)))
    except (sqlite3.Error,ValueError,TypeError,ArithmeticError):
        report.update(hypothesis_scope_status="unavailable",hypotheses=[])
    return report
