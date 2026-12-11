"""Append-only, bounded research hypotheses; never execution policy."""
import hashlib
import json
import re

from alfred.market_tools import _symbol
from alfred.research_memory import _replay_summary
from alfred.order_history import _read_orders
from alfred.order_journal import _number
from alfred.fill_activities import hypothesis_fifo_pnl

_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_MAX_VERSION = 1_000_000
_MAX_REPORT = 6000


def _name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _size(value):
    return len(json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8"))


class HypothesisJournal:
    def __init__(self, store):
        self.store = store
        self.db = store.connection
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS strategy_hypotheses (
                name TEXT NOT NULL, version INTEGER NOT NULL,
                statement TEXT NOT NULL, evaluation_plan TEXT NOT NULL,
                cycle_id TEXT NOT NULL, call_id TEXT NOT NULL,
                model TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(name, version), UNIQUE(cycle_id, call_id))""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS hypothesis_evaluations (
                name TEXT NOT NULL, version INTEGER NOT NULL,
                evidence_cycle_id TEXT NOT NULL, evidence_call_id TEXT NOT NULL,
                evidence_json TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
                link_cycle_id TEXT NOT NULL, link_call_id TEXT NOT NULL,
                link_model TEXT NOT NULL, linked_at TEXT NOT NULL,
                PRIMARY KEY(name, version, evidence_cycle_id, evidence_call_id),
                UNIQUE(link_cycle_id, link_call_id),
                FOREIGN KEY(name, version) REFERENCES strategy_hypotheses(name, version))""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS hypothesis_order_links (
                client_order_id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL,
                cycle_id TEXT NOT NULL, call_id TEXT NOT NULL, model TEXT NOT NULL,
                created_at TEXT NOT NULL, proposal_json TEXT NOT NULL,
                UNIQUE(cycle_id,call_id),
                FOREIGN KEY(name,version) REFERENCES strategy_hypotheses(name,version))""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS hypothesis_review_conclusions (
                name TEXT NOT NULL, version INTEGER NOT NULL, symbol TEXT NOT NULL,
                review_cycle_id TEXT NOT NULL, review_call_id TEXT NOT NULL,
                review_sha256 TEXT NOT NULL, note_json TEXT NOT NULL,
                cycle_id TEXT NOT NULL, call_id TEXT NOT NULL, model TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(name,version,symbol,review_cycle_id,review_call_id),
                UNIQUE(cycle_id,call_id),
                FOREIGN KEY(name,version) REFERENCES strategy_hypotheses(name,version))""")

    @classmethod
    def read_only(cls, store):
        """Attach to an existing query-only connection without schema writes."""
        if store.connection.execute("PRAGMA query_only").fetchone()[0] != 1:
            raise ValueError("Read-only hypothesis reader requires query_only")
        reader = cls.__new__(cls)
        reader.store = store
        reader.db = store.connection
        return reader

    def reserve_order_link(self, cycle_id, call_id, name, version, symbol, side, qty, limit_price):
        """Commit prospective proposal provenance before any gateway dispatch."""
        if not _name(name) or not _integer(version, 1, _MAX_VERSION):
            raise ValueError("Invalid hypothesis version")
        _symbol(symbol)
        if side not in ("buy", "sell"):
            raise ValueError("Invalid side")
        _number(qty)
        _number(limit_price)
        proposal = dict(symbol=symbol, side=side, qty=qty, limit_price=limit_price)
        args = dict(name=name, version=version, **proposal)
        cid = "at-" + hashlib.sha256(json.dumps(
            [cycle_id, call_id], separators=(",", ":")).encode()).hexdigest()[:40]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            call = self.db.execute("""SELECT a.arguments_json,a.created_at,c.model
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=? AND a.tool='submit_hypothesis_paper_order'
                    AND a.status='started' AND c.status='running'""",
                (cycle_id, call_id)).fetchone()
            if call is None or json.loads(call["arguments_json"]) != args:
                raise ValueError("Hypothesis order call not reserved")
            if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                               (name,version)).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
            if self.db.execute("""SELECT 1 FROM hypothesis_order_links
                WHERE client_order_id=? OR (cycle_id=? AND call_id=?)""",
                (cid,cycle_id,call_id)).fetchone() is not None:
                raise ValueError("Hypothesis order call already reserved; do not retry")
            self.db.execute("""INSERT INTO hypothesis_order_links VALUES (?,?,?,?,?,?,?,?)""",
                (cid,name,version,cycle_id,call_id,call["model"],call["created_at"],
                 json.dumps(proposal,ensure_ascii=True,separators=(",",":"))))
        return cid

    def read_orders(self, name, version, limit):
        if not _name(name) or not _integer(version, 1, _MAX_VERSION) or not _integer(limit, 1, 5):
            raise ValueError("Invalid hypothesis order query")
        report = dict(source="hypothesis_order_links", name=name, version=version,
                      strategy_attribution_verified=False, broker_refreshed=False,
                      orders=[], truncated=False)
        self.db.execute("SAVEPOINT hypothesis_order_read")
        try:
            if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                               (name,version)).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
            rows = self.db.execute("""SELECT client_order_id,cycle_id,call_id,model,created_at,
                    proposal_json FROM hypothesis_order_links WHERE name=? AND version=?
                    ORDER BY created_at DESC,cycle_id DESC,call_id DESC LIMIT ?""",
                    (name,version,limit+1)).fetchall()
            report["truncated"] = len(rows) > limit
            for row in rows[:limit]:
                item = dict(row)
                proposal = json.loads(item.pop("proposal_json"))
                _symbol(proposal["symbol"])
                if proposal["side"] not in ("buy","sell"):
                    raise ValueError("Invalid linked proposal")
                qty, price = _number(proposal["qty"]), _number(proposal["limit_price"])
                cid = "at-" + hashlib.sha256(json.dumps(
                    [item["cycle_id"],item["call_id"]],separators=(",",":")).encode()).hexdigest()[:40]
                if cid != item["client_order_id"]:
                    raise ValueError("Invalid linked order identity")
                history = _read_orders(self.store,1,client_order_id=cid)
                if history["truncated"]:
                    raise ValueError("Incomplete linked order history")
                order = history["orders"][0] if history["orders"] else None
                if order is not None and (order["symbol"] != proposal["symbol"]
                        or order["side"] != proposal["side"] or _number(order["qty"]) != qty
                        or _number(order["limit_price"]) != price):
                    raise ValueError("Linked proposal does not match order journal")
                item.update(proposal=proposal, order=order)
                candidate = dict(report, orders=[*report["orders"],item])
                if _size(candidate) > _MAX_REPORT:
                    if not report["orders"]:
                        raise ValueError("Linked order exceeds read budget")
                    report["truncated"] = True
                    break
                report = candidate
            return report
        except Exception:
            raise ValueError("Hypothesis order evidence unavailable or invalid") from None
        finally:
            self.db.execute("RELEASE hypothesis_order_read")

    def record(self, cycle_id, call_id, name, expected_version, statement, evaluation_plan):
        if (not _name(name) or not _integer(expected_version, 0, _MAX_VERSION - 1)
                or any(not isinstance(v, str) or not v.strip() or len(v) > 512
                       for v in (statement, evaluation_plan))
                or _size([statement, evaluation_plan]) > 3000):
            raise ValueError("Invalid research hypothesis")
        args = dict(name=name, expected_version=expected_version, statement=statement,
                    evaluation_plan=evaluation_plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            call = self.db.execute("""SELECT a.arguments_json, a.created_at, c.model
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=? AND a.tool='record_hypothesis'
                    AND a.status='started' AND c.status='running'""",
                (cycle_id, call_id)).fetchone()
            if call is None or json.loads(call["arguments_json"]) != args:
                raise ValueError("Hypothesis call not reserved")
            existing = self.db.execute("""SELECT * FROM strategy_hypotheses
                WHERE cycle_id=? AND call_id=?""", (cycle_id, call_id)).fetchone()
            if existing is not None:
                if (existing["name"] != name or existing["version"] != expected_version + 1
                        or existing["statement"] != statement
                        or existing["evaluation_plan"] != evaluation_plan):
                    raise ValueError("Hypothesis call already used")
                return {"status": "recorded", "name": name, "version": existing["version"]}
            latest = self.db.execute("""SELECT COALESCE(MAX(version), 0)
                FROM strategy_hypotheses WHERE name=?""", (name,)).fetchone()[0]
            if latest != expected_version:
                return {"status": "version_conflict", "name": name, "current_version": latest}
            version = latest + 1
            row = dict(name=name, version=version, statement=statement,
                       evaluation_plan=evaluation_plan, cycle_id=cycle_id, call_id=call_id,
                       model=call["model"], created_at=call["created_at"])
            # Every accepted record must fit by itself in a bounded read response.
            if _size(row) > 5000:
                raise ValueError("Hypothesis record exceeds size limit")
            self.db.execute("""INSERT INTO strategy_hypotheses
                (name,version,statement,evaluation_plan,cycle_id,call_id,model,created_at)
                VALUES (:name,:version,:statement,:evaluation_plan,:cycle_id,:call_id,
                        :model,:created_at)""", row)
            return {"status": "recorded", "name": name, "version": version}

    def read(self, name, version, after_name, limit):
        if (not (name == "*" or _name(name)) or not _integer(version, 0, _MAX_VERSION)
                or not (after_name == "-" or _name(after_name))
                or not _integer(limit, 1, 5)
                or (name == "*" and version != 0)
                or (name != "*" and after_name != "-")):
            raise ValueError("Invalid hypothesis query")
        if name == "*":
            rows = self.db.execute("""SELECT h.* FROM strategy_hypotheses h
                WHERE h.name > ? AND h.version=(SELECT MAX(v.version)
                    FROM strategy_hypotheses v WHERE v.name=h.name)
                ORDER BY h.name LIMIT ?""", (after_name, limit + 1)).fetchall()
        elif version == 0:
            rows = self.db.execute("""SELECT * FROM strategy_hypotheses
                WHERE name=? ORDER BY version DESC LIMIT 1""", (name,)).fetchall()
        else:
            rows = self.db.execute("""SELECT * FROM strategy_hypotheses
                WHERE name=? AND version=?""", (name, version)).fetchall()
        report = {"source": "hypothesis_journal", "hypotheses": [],
                  "next_after_name": None}
        for index, row in enumerate(rows[:limit]):
            items = report["hypotheses"] + [dict(row)]
            cursor = row["name"] if name == "*" and index + 1 < len(rows) else None
            candidate = dict(report, hypotheses=items, next_after_name=cursor)
            if _size(candidate) > _MAX_REPORT:
                if not report["hypotheses"]:
                    raise ValueError("Hypothesis record exceeds read budget")
                break
            report = candidate
        return report

    def link_evaluation(self, cycle_id, call_id, name, version,
                        evidence_cycle_id, evidence_call_id):
        """Attach an exact prior successful held-out result, not a validation verdict."""
        if (not _name(name) or not _integer(version, 1, _MAX_VERSION)
                or not isinstance(evidence_cycle_id, str)
                or not 0 < len(evidence_cycle_id) <= 256
                or not isinstance(evidence_call_id, str)
                or not 0 < len(evidence_call_id) <= 128):
            raise ValueError("Invalid hypothesis evaluation reference")
        args = dict(name=name, version=version, evidence_cycle_id=evidence_cycle_id,
                    evidence_call_id=evidence_call_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            call = self.db.execute("""SELECT a.arguments_json, a.created_at, c.model
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=? AND a.tool='link_hypothesis_evaluation'
                    AND a.status='started' AND c.status='running'""",
                (cycle_id, call_id)).fetchone()
            if call is None or json.loads(call["arguments_json"]) != args:
                raise ValueError("Evaluation link call not reserved")
            if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                               (name, version)).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
            source = self.db.execute("""SELECT a.cycle_id, a.call_id, a.sequence, a.tool,
                    a.arguments_json, a.result_json, c.model, c.finished_at
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=? AND a.status='ok'
                    AND a.tool IN ('sma_holdout','sma_walk_forward','strategy_holdout','strategy_walk_forward')
                    AND c.finished_at IS NOT NULL AND c.status != 'running'""",
                (evidence_cycle_id, evidence_call_id)).fetchone()
            if source is None:
                raise ValueError("No eligible held-out evaluation")
            source_args = json.loads(source["arguments_json"])
            if not isinstance(source_args, dict):
                raise ValueError("Invalid evaluation arguments")
            symbol = source_args.get("symbol")
            _symbol(symbol)
            summary = _replay_summary(source, symbol)
            digest = hashlib.sha256(json.dumps(
                [source["arguments_json"], source["result_json"]],
                ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            record = dict(evidence=summary, evidence_sha256=digest,
                          link_cycle_id=cycle_id, link_call_id=call_id,
                          link_model=call["model"], linked_at=call["created_at"])
            if _size(record) > 5000:
                raise ValueError("Evaluation reference exceeds size limit")
            existing = self.db.execute("""SELECT evidence_sha256, evidence_json
                FROM hypothesis_evaluations WHERE name=? AND version=?
                    AND evidence_cycle_id=? AND evidence_call_id=?""",
                (name, version, evidence_cycle_id, evidence_call_id)).fetchone()
            if existing is not None:
                if (existing["evidence_sha256"] != digest
                        or json.loads(existing["evidence_json"]) != summary):
                    raise ValueError("Evaluation evidence changed after linking")
                return {"status": "already_linked", "name": name, "version": version}
            self.db.execute("""INSERT INTO hypothesis_evaluations
                (name,version,evidence_cycle_id,evidence_call_id,evidence_json,evidence_sha256,
                 link_cycle_id,link_call_id,link_model,linked_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (name, version, evidence_cycle_id, evidence_call_id,
                 json.dumps(summary, ensure_ascii=True, allow_nan=False, separators=(",", ":")),
                 digest, cycle_id, call_id, call["model"], call["created_at"]))
            return {"status": "linked", "name": name, "version": version}

    def read_evaluations(self, name, version, limit):
        if not _name(name) or not _integer(version, 1, _MAX_VERSION) or not _integer(limit, 1, 5):
            raise ValueError("Invalid hypothesis evaluation query")
        if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                           (name, version)).fetchone() is None:
            raise ValueError("Unknown hypothesis version")
        rows = self.db.execute("""SELECT evidence_json,evidence_sha256,link_cycle_id,
                   link_call_id,link_model,linked_at FROM hypothesis_evaluations
            WHERE name=? AND version=?
            ORDER BY linked_at DESC,link_cycle_id DESC,link_call_id DESC LIMIT ?""",
            (name, version, limit + 1)).fetchall()
        report = dict(source="hypothesis_journal", name=name, version=version,
                      evaluations=[], truncated=len(rows) > limit)
        for row in rows[:limit]:
            item = dict(row)
            item["evidence"] = json.loads(item.pop("evidence_json"))
            candidate = dict(report, evaluations=[*report["evaluations"], item])
            if _size(candidate) > _MAX_REPORT:
                if not report["evaluations"]:
                    raise ValueError("Evaluation reference exceeds read budget")
                report["truncated"] = True
                break
            report = candidate
        return report

    def review(self, name, version, symbol, evaluation_limit, history_limit):
        """Review linked held-out evidence and observed local FIFO separately."""
        if (not _name(name) or not _integer(version, 1, _MAX_VERSION)
                or not _integer(evaluation_limit, 1, 5)
                or not _integer(history_limit, 1, 100)):
            raise ValueError("Invalid hypothesis review query")
        _symbol(symbol)
        self.db.execute("SAVEPOINT hypothesis_review")
        try:
            hypothesis = self.db.execute("""SELECT created_at FROM strategy_hypotheses
                WHERE name=? AND version=?""", (name, version)).fetchone()
            if hypothesis is None:
                raise ValueError("Unknown hypothesis version")
            paper = hypothesis_fifo_pnl(self.store, name, version, symbol, history_limit)
            report = dict(source="hypothesis_review", name=name, version=version,
                          symbol=symbol, hypothesis_created_at=hypothesis["created_at"],
                          strategy_validated=False, evidence_independence_verified=False,
                          evaluation_prespecification_verified=False, broker_refreshed=False,
                          paper=paper, evaluations=[], evaluations_truncated=False)
            rows = self.db.execute("""SELECT e.*, a.cycle_id, a.call_id, a.sequence, a.tool,
                    a.arguments_json, a.result_json, c.model, c.finished_at,
                    a.status AS evidence_status, c.status AS cycle_status
                FROM hypothesis_evaluations e
                LEFT JOIN agent_calls a ON a.cycle_id=e.evidence_cycle_id
                    AND a.call_id=e.evidence_call_id
                LEFT JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE e.name=? AND e.version=?
                    AND (json_extract(e.evidence_json,'$.symbol')=?
                         OR json_extract(a.arguments_json,'$.symbol')=?)
                ORDER BY e.linked_at DESC,e.link_cycle_id DESC,e.link_call_id DESC
                LIMIT ?""", (name, version, symbol, symbol, evaluation_limit+1)).fetchall()
            report["evaluations_truncated"] = len(rows) > evaluation_limit
            for row in rows[:evaluation_limit]:
                if (row["evidence_status"] != "ok" or row["finished_at"] is None
                        or row["cycle_status"] == "running"
                        or row["tool"] not in ("sma_holdout", "sma_walk_forward", "strategy_holdout", "strategy_walk_forward")):
                    raise ValueError("Linked evaluation no longer eligible")
                evidence = _replay_summary(row, symbol)
                digest = hashlib.sha256(json.dumps(
                    [row["arguments_json"], row["result_json"]], ensure_ascii=True,
                    separators=(",", ":")).encode("utf-8")).hexdigest()
                if (digest != row["evidence_sha256"]
                        or evidence != json.loads(row["evidence_json"])):
                    raise ValueError("Linked evaluation evidence changed")
                item = dict(evidence=evidence, evidence_sha256=digest,
                            link_cycle_id=row["link_cycle_id"], link_call_id=row["link_call_id"],
                            link_model=row["link_model"], linked_at=row["linked_at"])
                candidate = dict(report, evaluations=[*report["evaluations"], item])
                if _size(candidate) > _MAX_REPORT:
                    report["evaluations_truncated"] = True
                    break
                report = candidate
            if _size(report) > _MAX_REPORT:
                raise ValueError("Review exceeds response budget")
            return report
        except Exception:
            raise ValueError("Hypothesis review unavailable or invalid") from None
        finally:
            self.db.execute("RELEASE hypothesis_review")

    @staticmethod
    def _conclusion_note(confidence, conclusion, weaknesses, next_steps):
        note = dict(confidence=confidence, conclusion=conclusion,
                    weaknesses=weaknesses, next_steps=next_steps)
        if (confidence not in ("insufficient", "low", "medium", "high")
                or any(not isinstance(v, str) or not v.strip() or len(v) > 512
                       for v in (conclusion, weaknesses, next_steps))
                or _size(note) > 2500):
            raise ValueError("Invalid research conclusion")
        return note

    def _conclusion_source(self, name, version, symbol, review_cycle_id, review_call_id,
                           writer_cycle_id, writer_sequence):
        row = self.db.execute("""SELECT a.*,c.status AS cycle_status,c.finished_at
            FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
            WHERE a.cycle_id=? AND a.call_id=? AND a.tool='review_hypothesis'
                AND a.status='ok'""", (review_cycle_id,review_call_id)).fetchone()
        if (row is None or (review_cycle_id == writer_cycle_id
                and row["sequence"] >= writer_sequence)
                or (review_cycle_id != writer_cycle_id and
                    (row["cycle_status"] == "running" or row["finished_at"] is None))):
            raise ValueError("No eligible review source")
        args = json.loads(row["arguments_json"])
        result = json.loads(row["result_json"])
        scope = dict(name=name,version=version,symbol=symbol)
        if (not isinstance(args,dict) or not isinstance(result,dict)
                or any(args.get(k) != v or result.get(k) != v for k,v in scope.items())
                or result.get("source") != "hypothesis_review"
                or result.get("strategy_validated") is not False
                or not isinstance(result.get("evaluations"),list)
                or len(result["evaluations"]) > 5
                or type(result.get("evaluations_truncated")) is not bool
                or not isinstance(result.get("paper"),dict)
                or any(result["paper"].get(k) != v for k,v in scope.items())
                or not isinstance(result["paper"].get("status"),str)):
            raise ValueError("Invalid review source")
        digest = hashlib.sha256(json.dumps(
            [row["arguments_json"],row["result_json"]],ensure_ascii=True,
            separators=(",",":")).encode("utf-8")).hexdigest()
        return dict(review_sha256=digest, paper_status=result["paper"]["status"],
                    evaluation_count=len(result["evaluations"]),
                    evaluations_truncated=result["evaluations_truncated"])

    def record_conclusion(self, cycle_id, call_id, name, version, symbol,
                          review_cycle_id, review_call_id, confidence, conclusion,
                          weaknesses, next_steps):
        if (not _name(name) or not _integer(version,1,_MAX_VERSION)
                or not isinstance(review_cycle_id,str) or not 0 < len(review_cycle_id) <= 256
                or not isinstance(review_call_id,str) or not 0 < len(review_call_id) <= 128):
            raise ValueError("Invalid conclusion reference")
        _symbol(symbol)
        note = self._conclusion_note(confidence,conclusion,weaknesses,next_steps)
        args = dict(name=name,version=version,symbol=symbol,review_cycle_id=review_cycle_id,
                    review_call_id=review_call_id,**note)
        source_cycle = cycle_id if review_cycle_id == "-" else review_cycle_id
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            writer = self.db.execute("""SELECT a.arguments_json,a.sequence,a.created_at,c.model
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=? AND a.tool='record_hypothesis_conclusion'
                    AND a.status='started' AND c.status='running'""",(cycle_id,call_id)).fetchone()
            if writer is None or json.loads(writer["arguments_json"]) != args:
                raise ValueError("Conclusion call not reserved")
            if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                               (name,version)).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
            evidence = self._conclusion_source(name,version,symbol,source_cycle,review_call_id,
                                               cycle_id,writer["sequence"])
            key = (name,version,symbol,source_cycle,review_call_id)
            existing = self.db.execute("""SELECT review_sha256,note_json
                FROM hypothesis_review_conclusions WHERE name=? AND version=? AND symbol=?
                    AND review_cycle_id=? AND review_call_id=?""",key).fetchone()
            status = "recorded"
            if existing is not None:
                if (existing["review_sha256"] != evidence["review_sha256"]
                        or json.loads(existing["note_json"]) != note):
                    raise ValueError("Conflicting conclusion for review")
                status = "already_recorded"
            else:
                self.db.execute("""INSERT INTO hypothesis_review_conclusions
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (*key,evidence["review_sha256"],json.dumps(note,ensure_ascii=True,
                        separators=(",",":")),cycle_id,call_id,writer["model"],writer["created_at"]))
            return dict(status=status,name=name,version=version,symbol=symbol,
                        review_cycle_id=source_cycle,review_call_id=review_call_id,
                        review_sha256=evidence["review_sha256"])

    def read_conclusions(self, name, version, symbol, limit):
        if not _name(name) or not _integer(version,1,_MAX_VERSION) or not _integer(limit,1,5):
            raise ValueError("Invalid conclusion query")
        _symbol(symbol)
        self.db.execute("SAVEPOINT conclusion_read")
        try:
            if self.db.execute("SELECT 1 FROM strategy_hypotheses WHERE name=? AND version=?",
                               (name,version)).fetchone() is None:
                raise ValueError("Unknown hypothesis version")
            rows = self.db.execute("""SELECT n.*,a.arguments_json,a.sequence,
                    a.created_at AS call_created_at,c.model AS call_model
                FROM hypothesis_review_conclusions n
                LEFT JOIN agent_calls a ON a.cycle_id=n.cycle_id AND a.call_id=n.call_id
                    AND a.tool='record_hypothesis_conclusion'
                LEFT JOIN agent_cycles c ON c.cycle_id=n.cycle_id
                WHERE n.name=? AND n.version=? AND n.symbol=?
                ORDER BY n.created_at DESC,n.cycle_id DESC,n.call_id DESC LIMIT ?""",
                (name,version,symbol,limit+1)).fetchall()
            report = dict(source="hypothesis_review_conclusions",name=name,version=version,
                          symbol=symbol,strategy_validated=False,conclusions=[],
                          truncated=len(rows)>limit)
            for row in rows[:limit]:
                note = self._conclusion_note(**json.loads(row["note_json"]))
                args = json.loads(row["arguments_json"])
                if (args != dict(name=name,version=version,symbol=symbol,
                                 review_cycle_id=args.get("review_cycle_id"),
                                 review_call_id=row["review_call_id"],**note)
                        or (row["cycle_id"] if args["review_cycle_id"] == "-"
                            else args["review_cycle_id"]) != row["review_cycle_id"]
                        or row["created_at"] != row["call_created_at"]
                        or row["model"] != row["call_model"]):
                    raise ValueError("Conclusion provenance mismatch")
                evidence = self._conclusion_source(name,version,symbol,row["review_cycle_id"],
                    row["review_call_id"],row["cycle_id"],row["sequence"])
                if evidence["review_sha256"] != row["review_sha256"]:
                    raise ValueError("Review source changed")
                item = dict(**note,**evidence,review_cycle_id=row["review_cycle_id"],
                            review_call_id=row["review_call_id"],cycle_id=row["cycle_id"],
                            call_id=row["call_id"],model=row["model"],created_at=row["created_at"])
                candidate = dict(report,conclusions=[*report["conclusions"],item])
                if _size(candidate) > _MAX_REPORT:
                    report["truncated"] = True
                    break
                report = candidate
            return report
        except Exception:
            raise ValueError("Hypothesis conclusions unavailable or invalid") from None
        finally:
            self.db.execute("RELEASE conclusion_read")
