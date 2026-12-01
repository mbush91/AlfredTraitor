"""Scheduled, explicitly enabled paper research; no execution capabilities."""
from alfred.agent_runtime import AgentLimits, AgentRuntime
from alfred.market_tools import build_read_registry


class ScheduledAgent:
    def __init__(self, store, broker, market, model_name, model_factory):
        self.store = store
        self.registry = build_read_registry(broker, market, store)
        self.model_name = model_name
        self.model_factory = model_factory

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
                               ("research", "portfolio_read"), AgentLimits())
        return runtime.run(cycle_id)
