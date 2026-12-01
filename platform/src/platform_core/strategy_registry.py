"""Strategies available to platform configs and research entry points."""

from typing import Any

from src.platform_core.strategies.adaptive_risk_parity import (
    AdaptiveRiskDeviationVolatilityTriggeredStrategy,
    RiskParityCVaRDynamicBudgetStrategy,
)
from src.platform_core.strategies.expected_shortfall import RiskParityExpectedShortfallFixedBudgetStrategy
from src.platform_core.strategies.fixed_weight import FixedWeightThresholdStrategy, MonthlyEqualWeightStrategy
from src.platform_core.strategies.hierarchical import (
    ClusterRepresentativeDampedRiskParityStrategy,
    HierarchicalRiskParityStrategy,
)
from src.platform_core.strategies.macro_factor_es import RiskParityMacroFactorStrategy
from src.platform_core.strategies.risk_parity import (
    RiskParityEWMACovStrategy,
    RiskParityEWMADrawdownRecoveryStrategy,
    RiskParityEWMAStrategy,
    RiskParityGerberStrategy,
    RiskParityLWCovStrategy,
    RiskParityStrategy,
)
from src.platform_core.strategy import Strategy


BUILTIN_STRATEGIES: dict[str, type[Strategy]] = {
    strategy.name: strategy
    for strategy in (
        MonthlyEqualWeightStrategy,
        RiskParityStrategy,
        RiskParityEWMAStrategy,
        RiskParityEWMADrawdownRecoveryStrategy,
        RiskParityLWCovStrategy,
        HierarchicalRiskParityStrategy,
        RiskParityCVaRDynamicBudgetStrategy,
        AdaptiveRiskDeviationVolatilityTriggeredStrategy,
        ClusterRepresentativeDampedRiskParityStrategy,
        RiskParityGerberStrategy,
        RiskParityEWMACovStrategy,
        FixedWeightThresholdStrategy,
        RiskParityExpectedShortfallFixedBudgetStrategy,
        RiskParityMacroFactorStrategy,
    )
}


def get_strategy_class(name: str) -> type[Strategy]:
    try:
        return BUILTIN_STRATEGIES[name]
    except KeyError as exc:
        raise ValueError(f"Unknown platform strategy: {name}") from exc


def load_strategy_config(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Platform config requires a single `strategy` mapping.")
    if "strategy_name" not in payload:
        raise ValueError("Platform `strategy.strategy_name` is required.")
    if "start_date" in payload or "end_date" in payload:
        raise ValueError("Platform strategy configs must not include dates.")
    params = payload.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("Platform strategy.params must be a mapping.")
    universe = params.get("universe", [])
    if not isinstance(universe, (list, tuple)) or any(not isinstance(asset_id, str) or not asset_id for asset_id in universe):
        raise ValueError("Platform strategy universe must be a list of asset IDs.")
    if len(universe) != len(set(universe)):
        raise ValueError("Platform strategy universe contains duplicate asset IDs.")
    return dict(payload)
