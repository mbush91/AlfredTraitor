"""Append-only, bounded research hypotheses; never execution policy."""
import json
import re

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
        self.db = store.connection
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS strategy_hypotheses (
                name TEXT NOT NULL, version INTEGER NOT NULL,
                statement TEXT NOT NULL, evaluation_plan TEXT NOT NULL,
                cycle_id TEXT NOT NULL, call_id TEXT NOT NULL,
                model TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(name, version), UNIQUE(cycle_id, call_id))""")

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
