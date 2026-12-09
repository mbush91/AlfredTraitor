from dataclasses import dataclass
from typing import Callable
from alfred.config import Settings
from alfred.store import Store

@dataclass(frozen=True)
class Decision:
    symbol: str
    action: str
    rationale: str
    monitor_outcome: str | None = None
    reconciled_intents: int | None = None

class Engine:
    """Records hypothetical intentions only. Never connects to a broker."""
    def __init__(self, settings: Settings, store: Store):
        if settings.mode != "test":
            raise ValueError("Live mode is not supported")
        self.settings = settings
        self.store = store

    def run_cycle(self, cycle_id: str, decide: Callable[[], Decision]) -> bool:
        if not cycle_id.strip():
            raise ValueError("Cycle ID is required")
        if self.store.has_cycle(cycle_id):
            return False
        decision = decide()
        if not isinstance(decision, Decision):
            raise ValueError("Invalid decision")
        if decision.action not in ("BUY", "SELL", "HOLD"):
            raise ValueError("Invalid action")
        if not decision.rationale.strip():
            raise ValueError("Rationale is required")
        if decision.action != "HOLD" and not decision.symbol.strip():
            raise ValueError("Symbol is required")
        status = "NO_ORDER" if decision.action == "HOLD" else "SIMULATED_INTENT"
        if decision.monitor_outcome is not None or decision.reconciled_intents is not None:
            return self.store.record(cycle_id, self.settings.model, decision.symbol,
                                     decision.action, decision.rationale, status,
                                     monitor_outcome=decision.monitor_outcome,
                                     reconciled_intents=decision.reconciled_intents)
        return self.store.record(cycle_id, self.settings.model, decision.symbol,
                                 decision.action, decision.rationale, status)
