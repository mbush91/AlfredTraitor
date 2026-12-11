"""Independent, paper-only submission and cancellation gateway."""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import fcntl
import os
from pathlib import Path
import re
import stat

from alfred.order_journal import OrderJournal, _TERMINAL, replacement_client_id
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
        with self.store.connection:
            self.store.connection.execute("""CREATE TABLE IF NOT EXISTS paper_cancel_attempts (
                client_order_id TEXT PRIMARY KEY, broker_order_id TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")

    def _paper(self):
        return (self.config.mode == "test" and self.broker.config == self.config
                and self.market.config == self.config)

    def submit(self, client_order_id, proposal):
        if not self._paper():
            return SubmissionResult("denied", "mode")
        if self.settings.enabled is not True:
            return SubmissionResult("denied", "disabled")
        try:
            with SubmissionLock(self.store):
                return self._submit_locked(client_order_id, proposal)
        except WriterBusy:
            return SubmissionResult("denied", "writer_busy")
        except Exception:
            return SubmissionResult("denied", "storage_or_lock_unavailable")

    def _submit_locked(self, client_order_id, proposal, *, replacement_of=None):
        """Caller must hold the shared paper-write lock."""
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
            lineage = {} if replacement_of is None else {"replacement_of": replacement_of}
            reserved = self.journal.register(client_order_id, proposal.symbol, proposal.side,
                                             proposal.qty, proposal.limit_price, **lineage)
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

    def _cancel_gate(self):
        """Cancellation never authorizes an order; respect the same write stop."""
        if not self._paper():
            return "mode"
        if self.settings.enabled is not True:
            return "disabled"
        path = self.settings.kill_switch_path
        if path is None or not path.is_absolute():
            return "kill_switch"
        try:
            path.parent.stat()
            path.lstat()
            return "kill_switch"
        except FileNotFoundError:
            if not path.parent.is_dir():
                return "kill_switch"
        except OSError:
            return "kill_switch"
        return None

    def _owned_order(self, client_order_id):
        return self.store.connection.execute(
            "SELECT * FROM paper_order_intents WHERE client_order_id=?",
            (client_order_id,)).fetchone()

    def _cancel_attempt(self, client_order_id):
        return self.store.connection.execute(
            "SELECT * FROM paper_cancel_attempts WHERE client_order_id=?",
            (client_order_id,)).fetchone()

    def _verify_cancel_account(self, row):
        account = self.broker.account()
        account_id = account.get("id") if isinstance(account, dict) else None
        if (not isinstance(account_id, str) or not 0 < len(account_id) <= 256
                or sha256(account_id.encode()).hexdigest() != self.journal._identity()
                or row["identity_hash"] != self.journal._identity()):
            raise ValueError("Paper account identity mismatch")

    def _reserve_cancel(self, row):
        now = self.now().isoformat()
        with self.store.connection:
            self.store.connection.execute("BEGIN IMMEDIATE")
            current = self._owned_order(row["client_order_id"])
            if current is None or dict(current) != dict(row):
                raise ValueError("Paper order changed")
            self.store.connection.execute("""INSERT INTO paper_cancel_attempts
                VALUES (?,?,'started',?,?)""",
                (row["client_order_id"],row["broker_order_id"],now,now))

    def _finish_cancel(self, client_order_id, status):
        with self.store.connection:
            result = self.store.connection.execute("""UPDATE paper_cancel_attempts
                SET status=?, updated_at=? WHERE client_order_id=? AND status='started'""",
                (status,self.now().isoformat(),client_order_id))
            if result.rowcount != 1:
                raise ValueError("Unexpected cancellation state")

    def cancel(self, client_order_id):
        """One cancellation attempt for a locally owned order; no automatic retry."""
        gate = self._cancel_gate()
        if gate:
            return SubmissionResult("denied", gate)
        if (not isinstance(client_order_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", client_order_id)):
            return SubmissionResult("denied", "invalid_intent")
        reserved = False
        previously_attempted = False
        try:
            with SubmissionLock(self.store):
                row = self._owned_order(client_order_id)
                if row is None:
                    return SubmissionResult("denied", "unknown_intent")
                prior = self._cancel_attempt(client_order_id)
                previously_attempted = prior is not None and prior["status"] != "not_attempted"
                self._verify_cancel_account(row)
                self.journal.reconcile(self.broker)
                row = self._owned_order(client_order_id)
                attempt = self._cancel_attempt(client_order_id)
                status = row["status"]
                if attempt is not None:
                    if attempt["broker_order_id"] != row["broker_order_id"]:
                        return SubmissionResult("uncertain", "cancel_identity_mismatch")
                    if status in _TERMINAL or status == "pending_cancel":
                        return SubmissionResult("duplicate", "cancel_already_observed", status)
                    if attempt["status"] == "not_attempted":
                        return SubmissionResult("denied", "cancel_previously_blocked", status)
                    return SubmissionResult("uncertain", "cancel_already_attempted", status)
                if status not in ("new", "accepted", "partially_filled") or not row["broker_order_id"]:
                    return SubmissionResult("denied", "order_not_cancelable", status)
                gate = self._cancel_gate()
                if gate:
                    return SubmissionResult("denied", gate)
                self._reserve_cancel(row)
                reserved = True
                gate = self._cancel_gate()
                if gate:
                    self._finish_cancel(client_order_id, "not_attempted")
                    return SubmissionResult("denied", gate)
                # Use only the ID from the validated owned-order journal.
                # Successful DELETE transport does not prove terminal cancellation.
                self.broker.cancel_order(row["broker_order_id"])
                self.journal.reconcile(self.broker)
                status = self._owned_order(client_order_id)["status"]
                if status in _TERMINAL or status == "pending_cancel":
                    self._finish_cancel(client_order_id, "acknowledged")
                    return SubmissionResult("acknowledged", "cancel_state_observed", status)
                self._finish_cancel(client_order_id, "uncertain")
                return SubmissionResult("uncertain", "cancel_unconfirmed", status)
        except WriterBusy:
            return SubmissionResult("denied", "writer_busy")
        except Exception:
            if reserved:
                try:
                    self._finish_cancel(client_order_id, "uncertain")
                except Exception:
                    # A durable started reservation is also a non-retryable attempt.
                    pass
                return SubmissionResult("uncertain", "cancel_unconfirmed")
            if previously_attempted:
                return SubmissionResult("uncertain", "cancel_evidence_unavailable")
            return SubmissionResult("denied", "cancel_evidence_unavailable")

    def replace_canceled(self, client_order_id, limit_price):
        """Stage one successor for a confirmed canceled order, not an atomic PATCH."""
        gate = self._cancel_gate()
        if gate:
            return SubmissionResult("denied", gate)
        if (not isinstance(client_order_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", client_order_id)):
            return SubmissionResult("denied", "invalid_intent")
        try:
            price = _number(limit_price)
        except (ValueError, TypeError, ArithmeticError):
            return SubmissionResult("denied", "invalid_proposal")
        uncertain_prior = False
        try:
            with SubmissionLock(self.store):
                old = self._owned_order(client_order_id)
                if old is None:
                    return SubmissionResult("denied", "unknown_intent")
                successor_id = replacement_client_id(client_order_id)
                prior = self._owned_order(successor_id)
                uncertain_prior = prior is not None and prior["status"] == "unconfirmed"
                self._verify_cancel_account(old)
                if uncertain_prior:
                    return SubmissionResult("uncertain", "replacement_unconfirmed")
                if old["status"] not in _TERMINAL and old["status"] != "not_submitted":
                    self.journal.reconcile(self.broker)
                    old = self._owned_order(client_order_id)
                if old["status"] != "canceled" or not old["broker_order_id"]:
                    return SubmissionResult("denied", "original_not_canceled", old["status"])
                # Terminal intents are excluded from normal reconciliation. Read
                # the original again and reject any later status/fill discrepancy.
                order_id, status, fill = self.journal._validate(
                    old, self.broker.order_by_client_id(client_order_id))
                if (order_id != old["broker_order_id"] or status != "canceled"
                        or _number(fill, zero=True) != _number(old["filled_qty"], zero=True)):
                    return SubmissionResult("denied", "original_state_changed", status)
                remainder = _number(old["qty"]) - _number(fill, zero=True)
                if remainder <= 0 or remainder != remainder.to_integral_value():
                    return SubmissionResult("denied", "invalid_remaining_quantity")
                if prior is not None:
                    if (prior["identity_hash"] != old["identity_hash"]
                            or prior["symbol"] != old["symbol"] or prior["side"] != old["side"]
                            or _number(prior["qty"]) != remainder
                            or _number(prior["limit_price"]) != price):
                        return SubmissionResult("denied", "replacement_conflict")
                    return SubmissionResult("duplicate", "replacement_already_reserved", prior["status"])
                gate = self._cancel_gate()
                if gate:
                    return SubmissionResult("denied", gate)
                # Original has been reconciled before collecting a new snapshot.
                # The normal submission policy still checks all outstanding
                # orders, funds, position limits, daily loss, quote age and halt.
                proposal = OrderProposal(old["symbol"], old["side"], str(int(remainder)), limit_price)
                return self._submit_locked(successor_id, proposal, replacement_of=client_order_id)
        except WriterBusy:
            return SubmissionResult("denied", "writer_busy")
        except Exception:
            if uncertain_prior:
                return SubmissionResult("uncertain", "replacement_unconfirmed")
            return SubmissionResult("denied", "replacement_evidence_unavailable")
