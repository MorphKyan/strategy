"""Strategies available to platform configs and research entry points."""

from src.platform_core.strategies.expected_shortfall import RiskParityExpectedShortfallFixedBudgetStrategy
from src.platform_core.strategies.fixed_weight import FixedWeightThresholdStrategy
from src.platform_core.strategies.macro_factor_es import RiskParityMacroFactorStrategy
from src.platform_core.strategy import (
    AdaptiveRiskDeviationVolatilityTriggeredStrategy,
    ClusterRepresentativeDampedRiskParityStrategy,
    HierarchicalRiskParityStrategy,
    MonthlyEqualWeightStrategy,
    RiskParityCVaRDynamicBudgetStrategy,
    RiskParityEWMACovStrategy,
    RiskParityEWMADrawdownRecoveryStrategy,
    RiskParityEWMAStrategy,
    RiskParityGerberStrategy,
    RiskParityLWCovStrategy,
    RiskParityStrategy,
    Strategy,
)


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
