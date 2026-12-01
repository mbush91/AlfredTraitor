"""Independent, paper-only submission gateway. Not wired to the agent yet."""
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import stat

from alfred.order_journal import OrderJournal
from alfred.risk import OrderProposal, RiskPolicy, RiskSettings, _number, _symbol
from alfred.risk_context import RiskContextBuilder


class WriterBusy(RuntimeError):
    pass


class SubmissionLock:
    """Nonblocking advisory lock shared by gateways using the same local DB."""
    def __init__(self, store):
        database = store.connection.execute("PRAGMA database_list").fetchall()
        path = next((row[2] for row in database if row[1] == "main"), "")
        if not path:
            raise ValueError("Persistent database required for execution")
        self.path = Path(str(Path(path).resolve()) + ".paper-write.lock")
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            metadata = os.fstat(self.fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise OSError("Invalid execution lock")
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise WriterBusy("Paper writer busy") from None
        except BaseException:
            os.close(self.fd)
            self.fd = None
            raise
        return self

    def __exit__(self, *_):
        os.close(self.fd)
        self.fd = None


@dataclass(frozen=True)
class SubmissionResult:
    status: str
    code: str
    broker_status: str | None = None


def _now():
    return datetime.now(timezone.utc)


class PaperGateway:
    """Use only operator-owned settings and a dedicated paper account."""
    def __init__(self, store, broker, market, settings, now=_now):
        if not isinstance(settings, RiskSettings):
            raise ValueError("Risk settings required")
        self.store, self.broker, self.market, self.settings = store, broker, market, settings
        self.config = broker.config
        self.now = now
        self.context = RiskContextBuilder(store, broker, market, now=now)
        self.journal = OrderJournal(store)
        self.policy = RiskPolicy(settings)

    def _paper(self):
        return (self.config.mode == "test" and self.broker.config == self.config
                and self.market.config == self.config)

    def submit(self, client_order_id, proposal):
        if not self._paper():
            return SubmissionResult("denied", "mode")
        if self.settings.enabled is not True:
            return SubmissionResult("denied", "disabled")
        if not isinstance(client_order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", client_order_id):
            return SubmissionResult("denied", "invalid_intent")
        try:
            if (not isinstance(proposal, OrderProposal) or not _symbol(proposal.symbol)
                    or proposal.side not in ("buy", "sell")):
                raise ValueError("Invalid proposal")
            qty, price = _number(proposal.qty), _number(proposal.limit_price)
            if qty != qty.to_integral_value():
                raise ValueError("Whole shares required")
        except (ValueError, TypeError, ArithmeticError):
            return SubmissionResult("denied", "invalid_proposal")

        reserved = False
        try:
            with SubmissionLock(self.store):
                for row in self.journal.history():
                    if row["client_order_id"] == client_order_id:
                        identical = (row["symbol"] == proposal.symbol and row["side"] == proposal.side
                                     and _number(row["qty"]) == qty and _number(row["limit_price"]) == price)
                        return SubmissionResult("duplicate" if identical else "denied",
                            "duplicate_intent" if identical else "intent_conflict")

                try:
                    evidence = self.context.build(proposal.symbol)
                except Exception:
                    return SubmissionResult("denied", "evidence_unavailable")
                decision = self.policy.evaluate(proposal, evidence, self.now())
                if not decision.allowed:
                    return SubmissionResult("denied", decision.code)
                if not self._paper():
                    return SubmissionResult("denied", "mode")
                reserved = self.journal.register(client_order_id, proposal.symbol, proposal.side,
                                                 proposal.qty, proposal.limit_price)
                if not reserved:
                    return SubmissionResult("duplicate", "duplicate_intent")

                # Recheck authorization, age and emergency stop after the durable
                # commit. No request has occurred, so a denial may close this ID.
                decision = self.policy.evaluate(proposal, evidence, self.now())
                if not decision.allowed or not self._paper():
                    self.journal.mark_not_submitted(client_order_id)
                    return SubmissionResult("denied", decision.code if not decision.allowed else "mode")

                # Exactly one attempt. Any exception or invalid acknowledgment
                # leaves the reservation unresolved for read-only reconciliation.
                raw = self.broker.submit_limit_order(proposal.symbol, proposal.side,
                                                      qty, price, client_order_id)
                status = self.journal.acknowledge(client_order_id, raw)
                return SubmissionResult("acknowledged", "broker_acknowledged", status)
        except WriterBusy:
            return SubmissionResult("denied", "writer_busy")
        except Exception:
            return SubmissionResult("uncertain", "submission_unconfirmed") if reserved else SubmissionResult("denied", "storage_or_lock_unavailable")
