from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Any

from src.platform_core.data import LocalCsvBarData
from src.platform_core.exchange_calendar import is_month_end_session, is_scheduled_session, next_scheduled_session
from src.platform_core.models import Asset, Bar, PortfolioState, TargetPortfolio, parse_date


@dataclass
class StrategyContext:
    date: Any
    assets: dict[str, Asset]
    bars: dict[str, Bar]
    state: PortfolioState
    data: LocalCsvBarData
    params: dict[str, Any]
    runtime: dict[str, Any] = field(default_factory=dict)
    theoretical_target: TargetPortfolio | None = None

    def set_cooldown(self, days: int) -> None:
        self.runtime["cooldown_days"] = max(0, int(days))

    def available_asset_ids(self) -> list[str]:
        return [
            asset_id
            for asset_id in self.assets
            if asset_id in self.bars and asset_id not in self.state.cooldown_pool
        ]

    def rebalance_asset_ids(self) -> list[str]:
        universe = self.params.get("universe")
        if not universe:
            return self.available_asset_ids()
        return [asset_id for asset_id in universe if asset_id in self.assets and asset_id not in self.state.cooldown_pool]


class Strategy:
    name = "base"
    version = "0.1.0"

    def initialize(self, context: StrategyContext) -> None:
        return None

    def generate_targets(self, context: StrategyContext) -> TargetPortfolio | None:
        context.theoretical_target = None
        if not self.should_check_rebalance(context):
            return None

        target = self.generate_theoretical_targets(context)
        context.theoretical_target = target
        if target is None:
            return None

        if self.should_rebalance(context, target):
            return self.post_process_target(context, target)

        return None

    def generate_theoretical_targets(self, context: StrategyContext) -> TargetPortfolio | None:
        raise NotImplementedError

    def should_rebalance(self, context: StrategyContext, target: TargetPortfolio) -> bool:
        has_position = any(
            position.quantity > 1e-9 for position in context.state.positions.values()
        )
        if not has_position:
            return True

        abs_threshold = float(context.params.get("rebalance_threshold", 0.0))
        rel_threshold = float(context.params.get("rebalance_relative_threshold", 0.0))
        if abs_threshold <= 1e-9 and rel_threshold <= 1e-9:
            return True

        prices = {asset_id: bar.close for asset_id, bar in context.bars.items()}
        current_weights = context.state.weights(prices)
        all_assets = set(target.weights.keys()) | set(current_weights.keys())
        for asset_id in all_assets:
            target_weight = target.weights.get(asset_id, 0.0)
            curr_weight = current_weights.get(asset_id, 0.0)
            deviation = abs(curr_weight - target_weight)
            if abs_threshold > 1e-9 and deviation > abs_threshold:
                return True
            if rel_threshold > 1e-9:
                if target_weight <= 1e-9 and curr_weight > 1e-9:
                    return True
                if target_weight > 1e-9 and deviation > rel_threshold * target_weight:
                    return True
        return False



    def post_process_target(self, context: StrategyContext, target: TargetPortfolio) -> TargetPortfolio:
        return target

    @staticmethod
    def _calendar_index(context: StrategyContext) -> int:
        if context.data is None or not hasattr(context.data, "calendar") or context.data.calendar is None:
            return -1
        calendar = context.data.calendar
        index = bisect_left(calendar, context.date)
        return index if index < len(calendar) and calendar[index] == context.date else -1

    def should_check_rebalance(self, context: StrategyContext) -> bool:
        freq = context.runtime.get("rebalance_frequency")
        if getattr(context.data, "calendar", None) is not None:
            if Strategy._calendar_index(context) < 0:
                return False
        elif freq is None:
            return True  # uninitialised standalone strategy with no declared frequency
        freq = freq or "quarterly"
        if freq == "daily":
            return True
        current = parse_date(context.date)
        if freq == "monthly":
            params = context.params if isinstance(context.params, dict) else {}
            anchor_day = params.get("rebalance_anchor_day")
            if anchor_day is None:
                anchor_day = context.runtime.get("rebalance_anchor_day")
            if anchor_day is None or int(anchor_day) == 1:
                return is_month_end_session(current)
            if not is_scheduled_session(current, as_of=current):
                return False
            following = next_scheduled_session(current, as_of=current)
            anchor = int(anchor_day)
            if following.month != current.month:
                return following.day >= anchor
            return current.day < anchor <= following.day
        period = 6 if freq == "semiannually" else 3
        return current.month % period == 0 and is_month_end_session(current)
