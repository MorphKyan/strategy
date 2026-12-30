"""Offline contracts: market scheduling must not depend on an as-yet-unseen price row."""
from __future__ import annotations

import csv
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from src.platform_core.data import LocalCsvBarData
from src.platform_core.data_store import assets_from_config
from src.platform_core.engine import PlatformBacktestEngine
from src.platform_core.exchange_calendar import is_month_end_session, is_scheduled_session, next_scheduled_session
from src.platform_core.execution import ExecutionConfig, ExecutionEngine, FeeProfile
from src.platform_core.interest_rates import SignalInterestRate, monthly_fast_slow_signal
from src.platform_core.live import LivePortfolio
from src.platform_core.models import Asset, PortfolioState, Position, TargetPortfolio
from src.platform_core.price_limits import daily_price_limits
from src.platform_core.sim import SimPortfolio
from src.platform_core.storage import InMemoryStore
from src.platform_core.strategies.fixed_weight import MonthlyEqualWeightStrategy
from src.platform_core.strategy import Strategy, StrategyContext


def write_prices(path, dates, prices, **columns):
    frame = pd.DataFrame({"trade_date": dates, "open": prices, "high": prices, "low": prices,
                          "close": prices, "volume": 1000, "amount": 2000, **columns})
    frame.to_csv(path / "A.csv", index=False)


@pytest.mark.parametrize("kind,market,reference,pct,tick,limits", [
    ("etf", "SH", 1.003, .10, None, (1.103, .903)),
    ("etf", "SZ", 1.005, .10, None, (1.106, .905)),  # both tie, not bankers' rounding
    ("etf", "SH", 1.003, .20, None, (1.204, .802)),
    ("qdii_etf", "SZ", 1.003, .10, None, (1.103, .903)),
    ("etf", "CN", .003, .10, None, (.004, .002)),  # minimum one tick
    ("etf", "CN", .001, .10, None, (.002, .001)),
    ("stock", "SZ", 1.05, .10, None, (1.16, .95)),
    ("etf", "SH", 1.003, None, None, (None, None)),
    ("index", "CS", 1.003, .10, None, (1.10, .90)),
    ("futures", "DCE", 1.25, .1, .05, (1.40, 1.15)),  # a non-power-of-ten tick
])
def test_bands_half_up_at_product_tick(kind, market, reference, pct, tick, limits):
    asset, = assets_from_config([{"asset_id": "A", "code": "A", "asset_type": kind, "exchange": market,
                                  "price_limit_pct": pct, "price_tick": tick}])
    assert daily_price_limits(asset, reference) == limits


@pytest.mark.parametrize("tick", [0, -.001, float("inf"), float("nan")])
def test_explicit_tick_must_be_finite_positive(tick):
    with pytest.raises(ValueError, match="price_tick"):
        Asset("A", "A", "A", price_tick=tick)


@pytest.mark.parametrize("side,price,reason", [
    ("BUY", 1.101, None), ("BUY", 1.102, None), ("BUY", 1.103, "limit_up"),
    ("SELL", .904, None), ("SELL", .903, "limit_down"), ("SELL", 1.103, None), ("BUY", .903, None),
])
def test_csv_to_order_uses_side_specific_limit_not_slipped_average(tmp_path, side, price, reason):
    write_prices(tmp_path, ["2025-01-23", "2025-01-24"], [1.003, price])
    asset = Asset("A", "A", "ETF")
    market = LocalCsvBarData(tmp_path, [asset], start_date="2025-01-24")
    day = market.calendar[0]
    state = PortfolioState(cash=10000, positions={"A": Position("A", 100, 1)} if side == "SELL" else {})
    engine = ExecutionEngine(ExecutionConfig(fee_profile=FeeProfile(0), slippage_bps=100))
    orders, trades = engine.apply_target(day, state, market.assets, market.bars_on(day),
                                         TargetPortfolio({"A": 0 if side == "SELL" else .5}))
    assert (orders[0].reason or None) == reason
    assert bool(trades) == (reason is None)
    if trades:
        assert .903 <= trades[0].price <= 1.103


def test_exchange_reference_takes_precedence_over_yesterdays_unadjusted_close(tmp_path):
    write_prices(tmp_path, ["2025-01-23", "2025-01-24"], [2, 1.101], pre_close=[None, 1.003])
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")])
    assert market.bars_on(date(2025, 1, 24))["A"].limit_up == 1.103
    assert market.bars_on(date(2025, 1, 23))["A"].limit_up is None


def test_schedule_uses_published_closures_not_realized_dates():
    jan27 = date(2025, 1, 27)
    assert is_month_end_session(jan27)
    assert next_scheduled_session(jan27, as_of=jan27) == date(2025, 2, 5)
    assert not is_month_end_session(date(2025, 1, 24))
    assert not is_scheduled_session(date(2025, 1, 26), as_of=jan27)  # official workday, exchange weekend

    # 2020-01-23: Jan 31 reopening was still scheduled. Late closure notice on
    # Jan 27 cannot retrospectively promote Jan 23 to a monthly decision date.
    jan23 = date(2020, 1, 23)
    assert not is_month_end_session(jan23)
    assert next_scheduled_session(jan23, as_of=jan23) == date(2020, 1, 31)
    assert next_scheduled_session(jan23, as_of=date(2020, 1, 28)) == date(2020, 2, 3)
    assert not is_month_end_session(date(2020, 1, 31))
    assert is_month_end_session(date(2018, 12, 28))  # next year's notice closes 12/31


def test_out_of_coverage_or_unpublished_schedule_fails_closed():
    with pytest.raises(ValueError, match="No published CN exchange calendar"):
        is_month_end_session(date(2004, 12, 31))
    with pytest.raises(ValueError, match="No published CN exchange calendar"):
        is_scheduled_session(date(2027, 1, 4), as_of=date(2026, 12, 22))
    with pytest.raises(ValueError, match="No published CN exchange calendar"):
        is_month_end_session(date(2028, 1, 5))
    # When the following year is not covered, a covered December is still knowable.
    assert is_month_end_session(date(2027, 12, 31))


def test_monthly_decisions_identical_with_truncated_extended_and_gapped_quotes(tmp_path):
    all_days = ["2025-01-24", "2025-01-27", "2025-02-05"]
    for included in (all_days, all_days[:2], [all_days[0], all_days[-1]], all_days[:1]):
        write_prices(tmp_path, included, [1.] * len(included))
        market = LocalCsvBarData(tmp_path, [Asset("A", "A", "A")])
        for day in market.calendar:
            expected = day == date(2025, 1, 27)
            ctx = StrategyContext(day, market.assets, market.bars_on(day),
                                  PortfolioState(10000, last_date=date(2025, 1, 23)),
                                  market, {}, {"rebalance_frequency": "monthly"})
            assert market.is_month_end(day) == expected
            assert MonthlyEqualWeightStrategy().should_check_rebalance(ctx) == expected
            assert Strategy().should_check_rebalance(ctx) == expected


def test_anchor_uses_published_next_session_even_without_next_bar():
    jan27 = date(2025, 1, 27)
    ctx = StrategyContext(jan27, {}, {}, PortfolioState(1), SimpleNamespace(calendar=[jan27]),
                          {"rebalance_anchor_day": 4}, {"rebalance_frequency": "monthly"})
    assert Strategy().should_check_rebalance(ctx)  # the first open in February is its 5th
    ctx.params["rebalance_anchor_day"] = 6
    assert not Strategy().should_check_rebalance(ctx)


def test_monthly_fast_slow_uses_no_future_or_truncated_quote_calendar():
    class NoFuture:
        def __iter__(self):
            raise AssertionError("signal read the future quotes calendar")
    prices = pd.Series([100.] * 12 + [105., 120.],
                       index=[*pd.date_range("2024-01-31", periods=12, freq=pd.offsets.MonthEnd()),
                              pd.Timestamp("2025-01-24"), pd.Timestamp("2025-01-27")])
    rate = SignalInterestRate({"source": "fixed", "annual_rate": 0})
    assert monthly_fast_slow_signal(prices, "2025-01-24", rate, NoFuture()) is None
    assert monthly_fast_slow_signal(prices, "2025-01-27", rate, NoFuture())[0] == "bull"


def test_backtest_live_plan_and_sim_agree_on_known_holiday_month_end(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    dates = ["2025-01-24", "2025-01-27", "2025-02-05"]
    write_prices(data_dir, dates, [1., 1., 1.])
    asset = {"asset_id": "A", "code": "A"}
    config = {"platform": {"run_name": "month_end"}, "data": {"data_dir": str(data_dir)}, "assets": [asset],
              "portfolio": {"initial_cash": 10000.}, "strategy": {"strategy_name": "monthly_equal_weight",
                  "params": {"rebalance_on_start": False}}, "backtest": {"enable_checkpoints": True},
              "output": {"results_dir": str(tmp_path / "results")}}
    run = PlatformBacktestEngine(config, InMemoryStore()).run()
    with (run.output_dir / "trades.csv").open() as f:
        trades = list(csv.DictReader(f))
    assert [(t["signal_date"], t["date"]) for t in trades] == [(dates[1], dates[2])]

    sim = SimPortfolio.create_from_checkpoint(run.output_dir / "checkpoints" / f"{dates[0]}.json",
                                       config, InMemoryStore(), output_root=tmp_path / "sim")
    sim.advance(dates[1])
    assert sim.state.pending_intents["A"].signal_date == date.fromisoformat(dates[1])
    sim.advance(dates[2])
    assert sim.state.position("A").quantity == float(trades[0]["quantity"])

    # No post-holiday price exists on the live disk. The holiday calendar still does.
    write_prices(data_dir, dates[:2], [1., 1.])
    live = LivePortfolio("holiday", config, output_root=tmp_path / "live")
    holdings = tmp_path / "holdings.csv"
    holdings.write_text("code,quantity,cost_basis\n", encoding="utf-8")
    live.reconcile(holdings, cash=10000., asof_date=dates[0])
    assert not live.plan(dates[0]).has_target
    assert live.plan(dates[1]).has_target


@pytest.mark.parametrize("method,source,official,expected", [
    ("previous_close_div_ratio", "verified fund notice", None, (5.5, 4.5)),
    ("", "", None, (None, None)),
    ("previous_close_div_ratio", "", None, (None, None)),
    ("", "", 5.01, (5.511, 4.509)),  # fund or exchange can prescribe a different reference
])
def test_split_reference_never_uses_pre_split_close_or_backsolves_open(tmp_path, method, source, official, expected):
    dates = ["2025-01-23", "2025-01-24", "2025-01-27"]
    write_prices(tmp_path, dates, [10., 10., 5.], pre_close=[None, 10., official])
    ledger = tmp_path / "custom_splits.csv"
    ledger.write_text(f"code,split_date,split_ratio,reference_method,reference_source\nA,{dates[1]},2,{method},{source}\n")
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")], price_action_paths={"splits": ledger})
    day = date.fromisoformat(dates[-1])
    bars = market.bars_on(day)
    assert (bars["A"].limit_up, bars["A"].limit_down) == expected
    for side in ["BUY", "SELL"]:
        state = PortfolioState(10000, positions={"A": Position("A", 1000, 5)})
        engine = ExecutionEngine(ExecutionConfig(fee_profile=FeeProfile(0), slippage_bps=0))
        orders, trades = engine.apply_target(day, state, market.assets, bars,
                                             TargetPortfolio({"A": 1 if side == "BUY" else 0}))
        assert bool(trades) == (expected[0] is not None)
        if not trades:
            assert orders[0].reason == "missing_price_limit_reference"


@pytest.mark.parametrize("seen,expected", [
    ("", (1.103, .903)), ("2025-01-23T04:00:00Z", (1.103, .903)),
    ("2025-01-24T12:00:00Z", (None, None)),
])
def test_dividend_reference_uses_per_share_cash_and_ex_date_not_payment_day(tmp_path, seen, expected):
    dates = ["2025-01-23", "2025-01-24", "2025-01-27"]
    write_prices(tmp_path, dates, [1.115, 1.003, 1.])
    (tmp_path / "platform_dividends.csv").write_text(
        f"code,ex_date,dividend_per_share,payment_date,first_observed_at\nA,{dates[1]},0.1125,{dates[2]},{seen}\n")
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")])
    bar = market.bars_on(date.fromisoformat(dates[1]))["A"]
    assert (bar.limit_up, bar.limit_down) == expected
    assert (bar.valuation_only_reason == "missing_price_limit_reference") == (expected[0] is None)
    bar = market.bars_on(date.fromisoformat(dates[2]))["A"]
    assert (bar.limit_up, bar.limit_down) == (1.103, .903)  # no second adjustment on payment


def test_execution_reference_never_depends_on_todays_closing_factor(tmp_path):
    # The opening quote is a valid tick. An end-of-day adjustment flag (or
    # reinvestment factor) must not alter the price band or veto the opening fill.
    write_prices(tmp_path, ["2025-01-23", "2025-01-24"], [10., 10.01], adjust_factor=[1, 2])
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")])
    bar = market.bars_on(date(2025, 1, 24))["A"]
    assert bar.valuation_only_reason is None
    assert (bar.limit_up, bar.limit_down) == (11., 9.)


def test_missing_scheduled_quote_needs_actual_reference_but_cny_closure_is_not_a_gap(tmp_path):
    dates = ["2025-01-23", "2025-01-27", "2025-02-05"]
    write_prices(tmp_path, dates, [1., 1., 1.])
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")])
    gap = market.bars_on(date(2025, 1, 27))["A"]
    assert gap.limit_up is None and gap.valuation_only_reason == "missing_price_limit_reference"
    reopening = market.bars_on(date(2025, 2, 5))["A"]
    assert reopening.limit_up == 1.1 and reopening.valuation_only_reason is None
    write_prices(tmp_path, dates, [1., 1., 1.], pre_close=[None, 1.003, None])
    gap = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")]).bars_on(date(2025, 1, 27))["A"]
    assert gap.limit_up == 1.103 and gap.valuation_only_reason is None


def test_declared_monthly_signal_without_quote_calendar_still_uses_schedule():
    ctx = StrategyContext(date(2025, 1, 24), {}, {}, PortfolioState(1), None, {},
                          {"rebalance_frequency": "monthly"})
    assert not Strategy().should_check_rebalance(ctx)


@pytest.mark.parametrize("weight", [1, 0])
def test_impossible_observed_price_is_not_a_limit_queue_or_fill(tmp_path, weight):
    write_prices(tmp_path, ["2025-01-23", "2025-01-24"], [10., 5.])
    market = LocalCsvBarData(tmp_path, [Asset("A", "A", "ETF")])
    day = date(2025, 1, 24)
    orders, trades = ExecutionEngine(ExecutionConfig(fee_profile=FeeProfile(0))).apply_target(
        day, PortfolioState(10000, positions={"A": Position("A", 1000, 5.)}),
        market.assets, market.bars_on(day), TargetPortfolio({"A": weight}))
    assert not trades and orders[0].reason == "price_outside_limit_band"
