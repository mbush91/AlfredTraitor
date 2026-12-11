"""Model-directed tool runtime with separately authorized paper execution."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
from types import MappingProxyType

from alfred.experiment_index import initialize_replay_indexes


_CAPABILITIES = frozenset({"research", "portfolio_read", "memory_read", "memory_write", "analysis", "paper_execution"})
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _json(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _size(value):
    return len(_json(value).encode("utf-8"))


def _now():
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Argument:
    kind: str
    max_length: int = 256

    def __post_init__(self):
        if self.kind not in ("string", "integer", "boolean"):
            raise ValueError("Unsupported argument type")
        if type(self.max_length) is not int or not 1 <= self.max_length <= 4096:
            raise ValueError("Invalid argument length")

    def valid(self, value):
        if self.kind == "string":
            return isinstance(value, str) and 0 < len(value) <= self.max_length
        if self.kind == "integer":
            return type(value) is int and abs(value) <= 1_000_000
        return type(value) is bool

    def schema(self):
        result = {"type": self.kind}
        if self.kind == "string":
            result.update(minLength=1, maxLength=self.max_length)
        elif self.kind == "integer":
            result.update(minimum=-1_000_000, maximum=1_000_000)
        return result


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    capability: str
    arguments: dict
    handler: object


class ToolRegistry:
    def __init__(self):
        self._tools = {}

    def register(self, spec):
        if (not isinstance(spec, ToolSpec) or not isinstance(spec.name, str)
                or not _NAME.fullmatch(spec.name) or spec.name in self._tools
                or spec.capability not in _CAPABILITIES
                or not isinstance(spec.description, str)
                or not 0 < len(spec.description) <= 1024
                or not callable(spec.handler) or not isinstance(spec.arguments, dict)
                or len(spec.arguments) > 16):
            raise ValueError("Invalid or unsupported tool")
        if any(not isinstance(k, str) or not _NAME.fullmatch(k)
               or not isinstance(v, Argument) for k,v in spec.arguments.items()):
            raise ValueError("Invalid argument schema")
        self._tools[spec.name] = ToolSpec(spec.name,spec.description,spec.capability,
            MappingProxyType(dict(spec.arguments)),spec.handler)

    def snapshot(self):
        return MappingProxyType(dict(self._tools))


@dataclass(frozen=True)
class AgentLimits:
    max_turns: int = 8
    max_calls: int = 6
    max_result_bytes: int = 8192
    max_context_bytes: int = 65536

    def __post_init__(self):
        for value, maximum in ((self.max_turns,64),(self.max_calls,64),
                               (self.max_result_bytes,65536),(self.max_context_bytes,262144)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("Invalid agent limit")


@dataclass(frozen=True)
class AgentResult:
    status: str
    summary: str = ""


class AgentRuntime:
    """One model-selected tool per turn. Interrupted cycles are not resumed."""
    def __init__(self, store, registry, model, model_name, permissions, limits, *, startup_context=None):
        self.db = store.connection
        self.tools = registry.snapshot()
        self.permissions = frozenset(permissions)
        if not self.permissions <= _CAPABILITIES:
            raise ValueError("Unsupported capability")
        if not isinstance(limits, AgentLimits) or not callable(model):
            raise ValueError("Invalid runtime configuration")
        if not isinstance(model_name, str) or not 0 < len(model_name) <= 128:
            raise ValueError("Invalid model name")
        self.model, self.model_name, self.limits = model, model_name, limits
        if startup_context is not None and not callable(startup_context):
            raise ValueError("Invalid startup context provider")
        self.startup_context = startup_context
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_cycles (
                cycle_id TEXT PRIMARY KEY, model TEXT NOT NULL, status TEXT NOT NULL,
                summary TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_calls (
                cycle_id TEXT NOT NULL, call_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                tool TEXT NOT NULL, status TEXT NOT NULL, arguments_json TEXT NOT NULL,
                result_json TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY(cycle_id,call_id), UNIQUE(cycle_id,sequence))""")

            initialize_replay_indexes(self.db)

            self.db.execute("""CREATE TABLE IF NOT EXISTS agent_cycle_startup_context (
                cycle_id TEXT PRIMARY KEY REFERENCES agent_cycles(cycle_id),
                context_json TEXT NOT NULL)""")

    def _catalog(self):
        return [{"name":spec.name,"description":spec.description,
                 "parameters":{"type":"object","additionalProperties":False,
                    "properties":{k:v.schema() for k,v in spec.arguments.items()},
                    "required":list(spec.arguments)}}
                for spec in self.tools.values() if spec.capability in self.permissions]

    def history(self, cycle_id):
        rows = self.db.execute("SELECT * FROM agent_calls WHERE cycle_id=? ORDER BY sequence",
                               (cycle_id,))
        result = []
        for row in rows:
            item = dict(row)
            item["arguments"] = json.loads(item.pop("arguments_json"))
            item["result"] = json.loads(item.pop("result_json"))
            result.append(item)
        return result

    def _finish(self, cycle_id, status, summary=""):
        with self.db:
            self.db.execute("""UPDATE agent_cycles SET status=?,summary=?,finished_at=?
                WHERE cycle_id=?""",(status,summary,_now(),cycle_id))
        return AgentResult(status,summary)

    def _reserve(self, cycle_id, call_id, sequence, tool, args):
        with self.db:
            row = self.db.execute("""INSERT INTO agent_calls VALUES
                (?,?,?,?, 'started',?, 'null',?)
                ON CONFLICT(cycle_id,call_id) DO NOTHING""",
                (cycle_id,call_id,sequence,tool,_json(args),_now()))
            return row.rowcount == 1

    def _observe(self, cycle_id, call_id, tool, status, result, arguments):
        encoded = _json(result)
        with self.db:
            self.db.execute("""UPDATE agent_calls SET status=?,result_json=?
                WHERE cycle_id=? AND call_id=? AND status='started'""",
                (status,encoded,cycle_id,call_id))
        return {"id":call_id,"tool":tool,"status":status,"result":result,"arguments":arguments,"trust":"untrusted"}

    def run(self, cycle_id):
        if not isinstance(cycle_id,str) or not 0 < len(cycle_id) <= 256:
            raise ValueError("Invalid cycle ID")
        with self.db:
            row = self.db.execute("""INSERT INTO agent_cycles VALUES
                (?,?,'running','',?,NULL) ON CONFLICT(cycle_id) DO NOTHING""",
                (cycle_id,self.model_name,_now()))
            if row.rowcount != 1:
                return AgentResult("already_started")
        briefing = None
        if self.startup_context is not None and {"memory_read","portfolio_read"} <= self.permissions:
            try:
                raw = self.startup_context()
                if not isinstance(raw,dict):
                    raise ValueError("Invalid startup context")
                encoded = _json(dict(raw,trust="untrusted"))
                if len(encoded.encode("utf-8")) > 3500:
                    raise ValueError("Startup context exceeds byte limit")
                briefing = json.loads(encoded)
                with self.db:
                    self.db.execute("INSERT INTO agent_cycle_startup_context VALUES (?,?)",
                                    (cycle_id,encoded))
            except Exception:
                return self._finish(cycle_id,"startup_context_error")
        observations = []
        seen = set()
        for turn in range(self.limits.max_turns):
            if len(observations) >= self.limits.max_calls:
                return self._finish(cycle_id,"call_budget")
            request = {"mode":"test","tools":self._catalog(),
                "observations":observations,
                "remaining_turns":self.limits.max_turns-turn,
                "remaining_calls":self.limits.max_calls-len(observations)}
            if briefing is not None:
                request["startup_context"] = briefing
            if _size(request) > self.limits.max_context_bytes:
                return self._finish(cycle_id,"context_budget")
            try:
                # Pass a detached copy, not references to the runtime's observations.
                response = self.model(json.loads(_json(request)))
            except Exception:
                return self._finish(cycle_id,"model_error")
            if not isinstance(response,dict):
                return self._finish(cycle_id,"invalid_response")
            if response.get("type") == "finish":
                summary = response.get("summary")
                if set(response) != {"type","summary"} or not isinstance(summary,str) or len(summary)>2048:
                    return self._finish(cycle_id,"invalid_response")
                return self._finish(cycle_id,"completed",summary)
            if response.get("type") != "tool" or set(response) != {"type","id","name","arguments"}:
                return self._finish(cycle_id,"invalid_response")
            cid, name, args = response["id"],response["name"],response["arguments"]
            if (not isinstance(cid,str) or not _ID.fullmatch(cid)
                    or not isinstance(name,str) or not _NAME.fullmatch(name)
                    or not isinstance(args,dict)):
                return self._finish(cycle_id,"invalid_response")
            if cid in seen:
                return self._finish(cycle_id,"duplicate_call")
            seen.add(cid)
            spec = self.tools.get(name)
            status = "ok"
            if spec is None or spec.capability not in self.permissions:
                status = "unavailable"
            elif (set(args) != set(spec.arguments)
                    or not all(schema.valid(args[k]) for k,schema in spec.arguments.items())):
                status = "invalid_arguments"
            # Only validated arguments are persisted. Unknown/denied payloads
            # may contain arbitrary text or spoofed configuration.
            if not self._reserve(cycle_id,cid,turn,name,args if status=="ok" else {}):
                return self._finish(cycle_id,"duplicate_call")
            result = None
            dispatched_write = status == "ok" and spec.capability == "paper_execution"
            if status == "ok":
                try:
                    if spec.capability in ("paper_execution", "memory_write"):
                        # Trusted identity comes from the reserved call, not model arguments.
                        result = spec.handler(cycle_id, cid, **args)
                    else:
                        result = spec.handler(**args)
                    if _size(result)>self.limits.max_result_bytes:
                        status,result = "result_too_large",None
                    else:
                        result = json.loads(_json(result))
                except Exception:
                    status,result = "tool_error",None
            observations.append(self._observe(cycle_id,cid,name,status,result,
                args if spec is not None and spec.capability in self.permissions
                and set(args)==set(spec.arguments)
                and all(schema.valid(args[k]) for k,schema in spec.arguments.items()) else {}))
            if dispatched_write and (status != "ok" or not isinstance(result, dict)
                    or result.get("status") not in ("denied", "duplicate", "acknowledged")):
                return self._finish(cycle_id,"execution_uncertain")
        return self._finish(cycle_id,"turn_budget")
