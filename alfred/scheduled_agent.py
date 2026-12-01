"""Scheduled paper research with explicit optional guarded execution."""
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json

from alfred.agent_runtime import AgentLimits, AgentRuntime, Argument, ToolSpec
from alfred.market_tools import build_read_registry
from alfred.paper_gateway import PaperGateway
from alfred.risk import OrderProposal, RiskSettings


def _now():
    return datetime.now(timezone.utc)


def _client_id(cycle_id, call_id):
    # Unambiguous encoding; the model cannot select the brokerage ID.
    encoded = json.dumps([cycle_id, call_id], separators=(",", ":")).encode()
    return "at-" + hashlib.sha256(encoded).hexdigest()[:40]


class ScheduledAgent:
    def __init__(self, store, broker, market, model_name, model_factory,
                 risk_settings=RiskSettings(), now=_now):
        if not isinstance(risk_settings, RiskSettings):
            raise ValueError("Risk settings required")
        self.store = store
        self.registry = build_read_registry(broker, market, store)
        self.model_name = model_name
        self.model_factory = model_factory
        self.permissions = ("research", "portfolio_read")
        if risk_settings.enabled is True:
            gateway = PaperGateway(store, broker, market, risk_settings, now=now)

            def submit(cycle_id, call_id, symbol, side, qty, limit_price):
                cid = _client_id(cycle_id, call_id)
                result = gateway.submit(cid, OrderProposal(symbol, side, qty, limit_price))
                return dict(asdict(result), client_order_id=cid)

            self.registry.register(ToolSpec(
                "submit_paper_limit_order",
                "Submit a paper-only US equity day limit order through independent risk checks. "
                "Use buy or sell, positive whole-share quantity and positive USD limit price as decimal strings. "
                "Acknowledged is not a fill; inspect broker_status. Denials may be replanned. "
                "Do not retry uncertain submissions.",
                "paper_execution",
                {"symbol": Argument("string", 16), "side": Argument("string", 4),
                 "qty": Argument("string", 21), "limit_price": Argument("string", 21)},
                submit))
            self.permissions += ("paper_execution",)

    def run(self, cycle_id):
        # The factory is lazy: AgentRuntime first durably reserves the cycle.
        # Existing or interrupted cycles never initialize or call the provider.
        # Each new cycle gets its own adapter and estimated generation budget.
        adapter = None

        def model(request):
            nonlocal adapter
            if adapter is None:
                adapter = self.model_factory()
            return adapter(request)

        runtime = AgentRuntime(self.store, self.registry, model, self.model_name,
                               self.permissions, AgentLimits())
        return runtime.run(cycle_id)
