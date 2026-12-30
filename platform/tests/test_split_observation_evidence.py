from datetime import date

import pandas as pd
import pytest

from src.platform_core.corporate_actions import validate_split_against_prices
from src.platform_core.data import LocalCsvBarData
from src.platform_core.engine import PlatformBacktestEngine
from src.platform_core.models import Asset
from src.platform_core.split_observations import (
    first_cash_price_observation_on_or_after,
    prepare_observations,
    resolve_split_observation,
)
from src.platform_core.storage import InMemoryStore


DAYS = ["2025-01-02", "2025-01-03", "2025-01-06"]


def prices(**evidence):
    return pd.DataFrame({"trade_date": DAYS, "open": [10, 10, 5], "high": [10, 10, 5],
                         "low": [10, 10, 5], "close": [10, 10, 5], **evidence})


@pytest.mark.parametrize("flags", [[False, True, False], [False, False, False]])
def test_valid_explicit_inactive_row_is_skipped_by_every_split_consumer(tmp_path, flags):
    directory = tmp_path / "quotes"
    directory.mkdir()
    frame = prices(volume=[100, 0, 100], is_suspended=flags)
    frame.to_csv(directory / "A.csv", index=False)
    (directory / "platform_splits.csv").write_text(
        "code,split_date,split_ratio,reference_method,reference_source\n"
        f"A,{DAYS[0]},2,previous_close_div_ratio,verified notice\n")
    asset = Asset("A", "A", "A", lot_size=1)
    shared = prepare_observations(frame)
    assert resolve_split_observation(shared, DAYS[0], 2).effective_date == date(2025, 1, 6)
    assert validate_split_against_prices("A", DAYS[0], 2, directory)[0]
    data = LocalCsvBarData(directory, [asset])
    assert data.first_bar_date_after("A", date(2025, 1, 2), 2, asof=DAYS[1]) is None
    assert data.first_bar_date_after("A", date(2025, 1, 2), 2) == date(2025, 1, 6)
    assert data.get_price_frame(["A"], date(2025, 1, 6))["A"].tolist() == [10, 10, 10]
    assert data.bars_on(date(2025, 1, 3))["A"].valuation_only_reason == "zero_volume"
    resume = data.bars_on(date(2025, 1, 6))["A"]
    assert (resume.limit_up, resume.limit_down) == (5.5, 4.5)
    config = {"data": {"data_dir": str(directory)},
              "assets": [{"asset_id": "A", "code": "A", "lot_size": 1}],
              "portfolio": {"initial_cash": 0., "initial_equity": 1000.,
                            "initial_positions": [{"asset_id": "A", "quantity": 100., "cost_basis": 10.}]},
              "backtest": {"start_date": DAYS[0], "end_date": DAYS[-1]},
              "strategy": {"strategy_name": "monthly_equal_weight", "params": {"rebalance_on_start": False}},
              "output": {"results_dir": str(tmp_path / "results")}}
    run = PlatformBacktestEngine(config, InMemoryStore()).run()
    nav = pd.read_csv(run.output_dir / "nav.csv")
    positions = pd.read_csv(run.output_dir / "positions.csv")
    assert nav.total_value.tolist() == pytest.approx([1000] * 3)
    assert positions.quantity.tolist() == [100, 100, 200]


@pytest.mark.parametrize("evidence", [
    {"volume": [100, None, 100]},
    {"amount": [100, None, 100]},
    {"is_suspended": [False, False, False]},
    {"volume": [100, 100, 100]},  # first post-date trade actually still in OLD units
])
def test_never_search_forward_past_ambiguous_or_mismatching_first_observation(tmp_path, evidence):
    frame = prices(**evidence)
    frame.to_csv(tmp_path / "A.csv", index=False)
    result = resolve_split_observation(frame, DAYS[0], 2)
    assert result.status == "unverifiable"
    with pytest.raises(ValueError, match="unverifiable"):
        result.require_effective_date()
    assert not validate_split_against_prices("A", DAYS[0], 2, tmp_path)[0]


def test_price_only_legacy_needs_corroborating_first_price_without_claiming_fill():
    frame = prices()
    assert resolve_split_observation(frame, DAYS[0], 2).status == "unverifiable"
    frame = frame.drop(index=1)
    assert resolve_split_observation(frame, DAYS[0], 2).effective_date == date(2025, 1, 6)
    assert resolve_split_observation(frame, "2024-12-31", 2).status == "pending"
    for field in ("volume", "amount", "is_suspended"):
        assert resolve_split_observation(frame.assign(**{field: None}), DAYS[0], 2).status == "unverifiable"


def test_explicit_inactive_quote_cannot_silently_switch_unit_basis():
    frame = prices(volume=[100, 0, 100])
    frame.loc[1, ["open", "high", "low", "close"]] = 5
    assert resolve_split_observation(frame, DAYS[0], 2).status == "unverifiable"


def test_cash_reference_skips_explicit_inactivity_but_not_unknown_observation():
    frame = prices(volume=[100, 0, 100])
    assert first_cash_price_observation_on_or_after(prepare_observations(frame), DAYS[1]) == date(2025, 1, 6)
    assert first_cash_price_observation_on_or_after(frame.iloc[:2], DAYS[1]) is None
    frame.loc[1, "volume"] = None
    with pytest.raises(ValueError, match="unknown"):
        first_cash_price_observation_on_or_after(frame, DAYS[1])


@pytest.mark.parametrize("with_inactive_bar", [True, False])
def test_cash_ex_date_with_stale_mark_never_adds_confirmed_cash_to_old_price(tmp_path, with_inactive_bar):
    from src.platform_core.models import PortfolioState, Position
    frame = prices(volume=[100, 0, 100])
    frame.loc[2, ["open", "high", "low", "close"]] = 9
    if not with_inactive_bar:
        frame = frame.drop(index=1)
    frame.to_csv(tmp_path / "A.csv", index=False)
    (tmp_path / "platform_dividends.csv").write_text(
        f"code,ex_date,payment_date,dividend_per_share\nA,{DAYS[1]},{DAYS[-1]},1\n")
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "A", price_limit_pct=None)])
    suspended = date.fromisoformat(DAYS[1])
    opening = date.fromisoformat(DAYS[0])
    resumed = date.fromisoformat(DAYS[-1])
    assert not market.is_unverified_ex_mark("A", opening)
    assert market.is_unverified_ex_mark("A", suspended)
    bar = market.bars_on(suspended)["A"]
    assert bar.close == 10 and bar.valuation_only_reason == "unverified_ex_price"
    held = PortfolioState(0, {"A": Position("A", 100, 10)})
    with pytest.raises(ValueError, match="除息"):
        held.validated_close_marks({"A": bar})
    assert not market.is_unverified_ex_mark("A", resumed)
    assert market.bars_on(resumed)["A"].close == 9
    assert market.get_price_frame(["A"], resumed)["A"].tolist() == pytest.approx([10, 10])


def test_inactive_cash_mark_if_independent_exchange_reference_matches_price_basis(tmp_path):
    frame = prices(volume=[100, 0, 100], pre_close=[None, 9, 9])
    frame.loc[[1, 2], ["open", "high", "low", "close"]] = 9
    frame.to_csv(tmp_path / "A.csv", index=False)
    (tmp_path / "platform_dividends.csv").write_text(
        f"code,ex_date,payment_date,dividend_per_share\nA,{DAYS[1]},{DAYS[-1]},1\n")
    data = LocalCsvBarData(tmp_path, [Asset("A", "A", "A")])
    day = date.fromisoformat(DAYS[1])
    assert not data.is_unverified_ex_mark("A", day)
    assert data.bars_on(day)["A"].close == 9
    assert data.bars_on(day)["A"].valuation_only_reason == "zero_volume"
    assert data.get_price_frame(["A"], date.fromisoformat(DAYS[-1]))["A"].tolist() == pytest.approx([10, 10])
