"""Shared daily strategy execution for backtests and simulated portfolios."""

from __future__ import annotations

from typing import Any

from src.platform_core.execution import ExecutionEngine
from src.platform_core.models import Order, Trade
from src.platform_core.storage import InMemoryStore, SQLiteStore
from src.platform_core.strategy import Strategy, StrategyContext
from src.platform_core.strategy_registry import get_strategy_class


def initialize_strategy(
    config: dict[str, Any], context: StrategyContext, store: InMemoryStore | SQLiteStore,
) -> tuple[Strategy, int, dict[str, Any]]:
    if config.get("cancel_pending_on_start", False):
        context.state.pending_intents.clear()
    strategy_cls = get_strategy_class(config["strategy_name"])
    version_id = store.ensure_builtin_version(strategy_cls, context.params)
    identity = {
        "strategy_name": config["strategy_name"],
        "params": context.params,
        "source_hash": store.get_strategy_version(version_id)["source_hash"],
    }
    strategy = strategy_cls()
    strategy.initialize(context)
    return strategy, version_id, identity


def process_strategy_day(
    strategy: Strategy, context: StrategyContext, execution: ExecutionEngine,
    identity: dict[str, Any], skipped_orders: list[Order] | None = None,
) -> tuple[list[Order], list[Trade]]:
    """Execute earlier signals first. Today's closing signal becomes a pending target."""
    state = context.state
    state.decrement_cooldowns()
    pending = state.pending_target(context.date)
    orders, trades = [], []
    if pending is not None:
        orders, trades = execution.apply_target(
            current_date=context.date, state=state, assets=context.assets, bars=context.bars,
            target=pending, cooldown_days=int(context.runtime.get("cooldown_days", 0)),
            skipped_orders=skipped_orders,
        )
    target = strategy.generate_targets(context)
    if target is not None:
        unknown = set(target.weights) - context.assets.keys()
        if unknown:
            raise ValueError(f"Target portfolio contains unknown assets: {sorted(unknown)}")
        state.replace_pending(target, context.date)
    state.strategy_state["_strategy_runtime"] = {"identity": identity, "runtime": context.runtime}
    return orders, trades
