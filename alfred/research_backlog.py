"""Model-authored research work queue; no scheduling or execution authority."""
import json
import re

from alfred.market_tools import _symbol

_STATES = ("open", "completed", "abandoned")
_MAX_REPORT = 6000
_MAX_REVISION = 1_000_000


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value) is not None


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _size(value):
    return len(json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8"))


class ResearchBacklog:
    def __init__(self, store):
        self.db = store.connection
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS research_task_revisions (
                task_id TEXT NOT NULL, revision INTEGER NOT NULL, symbol TEXT NOT NULL,
                goal TEXT NOT NULL, progress TEXT NOT NULL, priority INTEGER NOT NULL,
                status TEXT NOT NULL, cycle_id TEXT NOT NULL, call_id TEXT NOT NULL,
                model TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(task_id, revision), UNIQUE(cycle_id, call_id))""")

    def record(self, cycle_id, call_id, task_id, expected_revision, symbol, goal,
               progress, priority, status):
        if (not _id(task_id) or not _integer(expected_revision, 0, _MAX_REVISION - 1)
                or not _integer(priority, 1, 5) or status not in _STATES
                or any(not isinstance(v, str) or not v.strip() or len(v) > 512
                       for v in (goal, progress)) or _size([goal, progress]) > 2500):
            raise ValueError("Invalid research task")
        _symbol(symbol)
        args = dict(task_id=task_id, expected_revision=expected_revision, symbol=symbol,
                    goal=goal, progress=progress, priority=priority, status=status)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            call = self.db.execute("""SELECT a.arguments_json,a.created_at,c.model
                FROM agent_calls a JOIN agent_cycles c ON c.cycle_id=a.cycle_id
                WHERE a.cycle_id=? AND a.call_id=? AND a.tool='record_research_task'
                    AND a.status='started' AND c.status='running'""",
                (cycle_id, call_id)).fetchone()
            if call is None or json.loads(call["arguments_json"]) != args:
                raise ValueError("Research task call not reserved")
            existing = self.db.execute("""SELECT * FROM research_task_revisions
                WHERE cycle_id=? AND call_id=?""", (cycle_id, call_id)).fetchone()
            if existing is not None:
                if (existing["revision"] != expected_revision+1 or
                        any(existing[k] != v for k,v in args.items() if k != "expected_revision")):
                    raise ValueError("Research task call already used")
                return dict(status="recorded",task_id=task_id,revision=existing["revision"])
            latest = self.db.execute("""SELECT * FROM research_task_revisions
                WHERE task_id=? ORDER BY revision DESC LIMIT 1""", (task_id,)).fetchone()
            current = latest["revision"] if latest else 0
            if current != expected_revision:
                return dict(status="revision_conflict",task_id=task_id,current_revision=current)
            if latest is None:
                if status != "open":
                    raise ValueError("New research task must be open")
            elif latest["status"] != "open" or latest["symbol"] != symbol or latest["goal"] != goal:
                raise ValueError("Closed task or changed research scope")
            row = dict(task_id=task_id, revision=current+1, symbol=symbol, goal=goal,
                       progress=progress, priority=priority, status=status, cycle_id=cycle_id,
                       call_id=call_id, model=call["model"], created_at=call["created_at"])
            if _size(row) > 5000:
                raise ValueError("Research task exceeds size limit")
            self.db.execute("""INSERT INTO research_task_revisions
                (task_id,revision,symbol,goal,progress,priority,status,cycle_id,call_id,model,created_at)
                VALUES (:task_id,:revision,:symbol,:goal,:progress,:priority,:status,
                        :cycle_id,:call_id,:model,:created_at)""", row)
            return dict(status="recorded",task_id=task_id,revision=current+1)

    def _report(self, rows, limit, **scope):
        report = dict(source="research_task_journal", **scope, tasks=[],
                      truncated=len(rows)>limit)
        for row in rows[:limit]:
            candidate = dict(report,tasks=[*report["tasks"],dict(row)])
            if _size(candidate) > _MAX_REPORT:
                if not report["tasks"]:
                    raise ValueError("Research task exceeds read budget")
                report["truncated"] = True
                break
            report = candidate
        return report

    def read(self, status, limit):
        if status not in (*_STATES, "*") or not _integer(limit, 1, 5):
            raise ValueError("Invalid research task query")
        rows = self.db.execute("""SELECT t.* FROM research_task_revisions t
            WHERE t.revision=(SELECT MAX(v.revision) FROM research_task_revisions v
                WHERE v.task_id=t.task_id) AND (?='*' OR t.status=?)
            ORDER BY t.priority DESC,t.created_at ASC,t.task_id ASC LIMIT ?""",
            (status,status,limit+1)).fetchall()
        return self._report(rows,limit,status=status)

    def history(self, task_id, limit):
        if not _id(task_id) or not _integer(limit,1,5):
            raise ValueError("Invalid research task history query")
        rows = self.db.execute("""SELECT * FROM research_task_revisions
            WHERE task_id=? ORDER BY revision DESC LIMIT ?""",(task_id,limit+1)).fetchall()
        return self._report(rows,limit,task_id=task_id)
