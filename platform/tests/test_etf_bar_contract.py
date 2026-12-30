"""Raw ETF boundaries: pinned Finshare 2.1.0 schema, provider failures, and consumer semantics."""
from datetime import date
from enum import Enum
from pathlib import Path

import pandas as pd
import pytest

from src.platform_core.bar_contract import raw_etf_frame
from src.platform_core.data import LocalCsvBarData
from src.platform_core.data_store import MarketDataStore
from src.platform_core.execution import ExecutionConfig, ExecutionEngine, FeeProfile
from src.platform_core.models import Asset, PortfolioState, TargetPortfolio

DAY = "2024-08-20"
ETF = Asset("CN_ETF:510050.SH", "510050", "50ETF", exchange="SH")


class Market(str, Enum):
    SH = "sh"


class Adjustment(str, Enum):
    NONE = "none"


def bar(**changes):
    row = dict(code="510050.SH", trade_date=DAY, open_price=2.4, high_price=2.45, low_price=2.39,
               close_price=2.43, volume=100.0, amount=24200.0, adjust_factor=1.0,
               market=Market.SH, adjustment=Adjustment.NONE, data_source="eastmoney:raw")
    return dict(row, **changes)


def normalize(rows, start=DAY, end=DAY):
    return raw_etf_frame(pd.DataFrame(rows), ETF, start, end)


def test_frozen_finshare_historicaldata_schema_with_missing_optional_metadata():
    # Repository-pinned actual Eastmoney/Finshare HistoricalData snapshot;
    # no data_source='*raw', unit, asset_type, or synthetic fixture metadata needed.
    path = Path(__file__).resolve().parents[1] / "data/510050.csv"
    raw = pd.read_csv(path, nrows=2, dtype={"code": str})
    out = raw_etf_frame(raw, ETF, "2005-02-23", "2005-02-24")
    assert out["close"].tolist() == [0.876, 0.876]
    assert set(out["source"]) == {"finshare:eastmoney"}
    assert set(out["symbol"]) == {"510050.SH"}
    assert set(out["asset_type"]) == {"etf"}
    assert set(out["adjustment"]) == {"none"}
    assert set(out["volume_unit"]) == {"lot_100"}
    assert set(out["amount_unit"]) == {"CNY"}
    assert out.iloc[0]["amount"] == 1111793167.0


@pytest.mark.parametrize("change", [
    {"code":"510300.SH"}, {"code":"510050.SZ"}, {"symbol":"510300.SH"}, {"market":"sz"},
    {"asset_type":"index"}, {"adjustment":"qfq"}, {"adjustment":None}, {"price_basis":"hfq"},
    {"adjust_factor":1.02}, {"adjust_factor":float("nan")}, {"qfq_factor":1.0},
    {"volume_unit":"share"}, {"amount_unit":"thousand CNY"}, {"price_unit":"CNY-cent"},
    {"data_source":"tencent"}, {"data_source":"unknown"}, {"trade_date":"2024-08-21"},
    {"trade_date":None}, {"trade_date":DAY+" 14:00"}, {"open_price":2.6}, {"low_price":2.44},
    {"high_price":float("inf")}, {"open_price":None}, {"low_price":"bad"}, {"close_price":float("-inf")},
    {"volume":None}, {"volume":-1}, {"amount":float("inf")}, {"amount":"bad"},
    {"close":9.99}, {"is_suspended":True},
])
def test_invalid_provider_refuses_whole_batch_and_keeps_old_file(tmp_path, change):
    class Source:
        def fetch_bars(self, *args, **kwargs):
            return pd.DataFrame([bar(**change)])
    path = tmp_path / "510050.csv"
    before = b"trade_date,close\n2024-08-20,2.43\n"
    path.write_bytes(before)
    with pytest.raises((ValueError, TypeError)):
        MarketDataStore(tmp_path, Source()).sync_assets([ETF], DAY, DAY, fetch=True)
    assert path.read_bytes() == before
    assert not (tmp_path / "data_manifest.json").exists()


@pytest.mark.parametrize("drop", [("code",), ("adjustment",), ("data_source",), ("close_price",)])
def test_required_contract_fields_cannot_be_replaced_by_a_nav(drop):
    row = dict(bar(), nav=9.59, acc_nav=12.88, close_price_adjusted=6.35)
    for key in drop:
        del row[key]
    with pytest.raises(ValueError):
        normalize([row])


@pytest.mark.parametrize("second", [bar(), bar(close_price=2.40)])
def test_identical_or_conflicting_same_day_rows_rejected_before_merge(second):
    with pytest.raises(ValueError, match="Duplicate"):
        normalize([bar(), second])


def test_bare_code_needs_an_independent_exchange_and_wide_window_must_honor_bounds():
    row = bar(code="510050", fs_code="sh.510050")
    assert normalize([row]).iloc[0]["symbol"] == "510050.SH"
    del row["market"]
    assert normalize([row]).iloc[0]["symbol"] == "510050.SH"  # qualified sibling agrees
    del row["fs_code"]
    with pytest.raises(ValueError, match="code"):
        normalize([row])


@pytest.mark.parametrize(("volume", "ohlc", "suspended", "reason"), [
    (None, True, False, "unknown_volume"),
    (100, False, False, "incomplete_ohlc"),
    (0, True, False, "zero_volume"),
    (0, True, True, "suspended"),
])
@pytest.mark.parametrize("price_field", ["open","close"])
def test_incomplete_or_suspended_bars_value_but_never_fill(tmp_path, volume, ohlc, suspended, reason, price_field):
    row = dict(trade_date=DAY, close=2.4, volume=volume, is_suspended=suspended)
    if ohlc:
        row.update(open=2.39, low=2.38, high=2.41)
    pd.DataFrame([row]).to_csv(tmp_path / "510050.csv", index=False)
    market = LocalCsvBarData(tmp_path, [ETF])
    day = date.fromisoformat(DAY)
    quote = market.bars_on(day)[ETF.asset_id]
    assert quote.close == 2.4 and quote.is_suspended == suspended and quote.amount is None
    if not ohlc:
        assert pd.isna(quote.open)
    state = PortfolioState(cash=10000)
    orders, fills = ExecutionEngine(ExecutionConfig(FeeProfile(), price_field=price_field)).apply_target(
        day, state, {ETF.asset_id: ETF}, {ETF.asset_id: quote}, TargetPortfolio({ETF.asset_id: 1}))
    assert not fills and orders[0].reason == reason and state.cash == 10000


def test_known_amount_zero_and_missing_amount_remain_distinct_in_bars(tmp_path):
    data = [dict(bar(amount=None), trade_date=DAY), dict(bar(amount=0.0), trade_date="2024-08-21")]
    pd.DataFrame(data).to_csv(tmp_path / "510050.csv", index=False)
    market = LocalCsvBarData(tmp_path, [ETF])
    assert market.bars_on(date(2024, 8, 20))[ETF.asset_id].amount is None
    assert market.bars_on(date(2024, 8, 21))[ETF.asset_id].amount == 0.0


def test_legacy_conflicting_venue_isolated_to_that_asset(tmp_path):
    path = tmp_path / "160520.csv"
    # Actual shape/market mismatch in the frozen 160520 archive. Do not guess
    # which part of its conflicting identity is correct or rewrite that file.
    path.write_text("code,market,trade_date,close,volume,data_source\n160520.SH,sz,2021-04-28,1.212,26722,tencent\n")
    original = path.read_bytes()
    with pytest.raises(ValueError, match="code/market conflict"):
        LocalCsvBarData(tmp_path, [Asset("other","160520","x")])
    pd.DataFrame([bar()]).to_csv(tmp_path / "510050.csv", index=False)
    assert LocalCsvBarData(tmp_path, [ETF]).bars_on(date.fromisoformat(DAY))[ETF.asset_id].close == 2.43
    assert path.read_bytes() == original


def test_bounded_refresh_from_finshare_schema_preserves_legacy_prices_and_turnover_lineage(tmp_path):
    class Source:
        def fetch_bars(self, *args, **kwargs):
            return pd.DataFrame([bar(amount=None, data_source="tencent:raw")])
    old = pd.DataFrame([bar(trade_date="2024-08-19",data_source="eastmoney"),
                        bar(data_source="eastmoney")])
    old.to_csv(tmp_path / "510050.csv", index=False)
    MarketDataStore(tmp_path, Source()).sync_assets([ETF], DAY, DAY, fetch=True)
    frame = pd.read_csv(tmp_path / "510050.csv")
    assert frame["close"].tolist() == [2.43, 2.43]
    assert frame.iloc[1]["source"] == "finshare:tencent:raw"
    assert frame.iloc[1]["amount"] == 24200 and frame.iloc[1]["amount_source"] == "eastmoney"
    assert len(LocalCsvBarData(tmp_path, [ETF]).frames[ETF.asset_id]) == 2


def test_truncated_raw_history_cannot_publish_a_full_page_and_empty_backfill(tmp_path, monkeypatch):
    from test_raw_market_data_adapter import _adapter, _Provider
    from src.platform_core import data_sources
    monkeypatch.setattr(data_sources, "_TENCENT_PAGE_SIZE", 2)
    def qq(params):
        end = params["param"].split(",")[3]
        days = ["2024-08-19", DAY] if end == DAY else []
        return {"code": 0, "data": {"sh510050": {"day": [[d,2.4,2.4,2.4,2.4,10] for d in days]}}}
    provider = _Provider(qq)
    source = _adapter(_Provider(lambda _:None), provider)
    with pytest.raises(RuntimeError, match="truncated"):
        MarketDataStore(tmp_path, source).sync_assets([ETF], "2020-01-01", DAY, fetch=True)
    assert len(provider.calls) == 2 and not list(tmp_path.iterdir())


def test_open_rebalance_does_not_leak_today_close_of_a_valuation_only_holding():
    from src.platform_core.models import Bar, Position
    day = date.fromisoformat(DAY)
    assets = {k:Asset(k,k,k,lot_size=1) for k in "AB"}
    bars = {"A": Bar(day,"A",10,100,10,100,valuation_only_reason="unknown_volume"),
            "B": Bar(day,"B",10,10,10,10)}
    def run(bars):
        state = PortfolioState(cash=1000,positions={"A":Position("A",100,10)})
        return ExecutionEngine(ExecutionConfig(FeeProfile(0,0), price_field="open", slippage_bps=0)).apply_target(
            day, state, assets, bars, TargetPortfolio({"B":0.25}))[1]
    assert run(bars)[0].quantity == 50  # opening equity 2,000; not end-of-day 11,000
    bars["A"] = Bar(day,"A",float("nan"),100,10,100,valuation_only_reason="incomplete_ohlc",
                    valuation_reference_close=8)
    assert run(bars)[0].quantity == 45
    bars["A"] = Bar(day,"A",float("nan"),100,10,100,valuation_only_reason="incomplete_ohlc")
    with pytest.raises(ValueError, match="held asset"):
        run(bars)


def test_zero_volume_with_positive_reported_turnover_is_not_a_suspension():
    with pytest.raises(ValueError, match="positive amount"):
        normalize([bar(volume=0)])


@pytest.mark.parametrize("returned", [
    {"code":"510300.SZ","market":"sz"}, {"exchange":"SZ"},
    {"symbol":"sz510300"}, {"code":"510300.SH","symbol":"510300.SZ"},
    {"code":"510300","market":"sh","exchange":"SZ"}, {"code":"510500.SH"},
    {"symbol":"sh510300","fs_code":"159985.SZ"}, {"asset_type":"index"},
])
def test_cached_venue_mismatch_when_config_exchange_is_country_only(tmp_path, returned):
    asset = Asset("CN_ETF:510300.SH", "510300", "ETF")  # exchange defaults to CN
    path = tmp_path / "510300.csv"
    pd.DataFrame([dict(trade_date=DAY,close=2.43,**returned)]).to_csv(path,index=False)
    original = path.read_bytes()
    with pytest.raises(ValueError, match="ETF|asset_type"):
        LocalCsvBarData(tmp_path,[asset])
    with pytest.raises(ValueError, match="ETF|asset_type"):
        MarketDataStore(tmp_path).sync_assets([asset],None,None,fetch=False)
    assert path.read_bytes() == original and not (tmp_path/"data_manifest.json").exists()


@pytest.mark.parametrize("asset", [Asset("CN_ETF:510300.SZ","510300","bad"),
                                   Asset("CN_ETF:510500.SH","510300","bad"),
                                   Asset("CN_INDEX:510300.SH","510300","wrong kind")])
def test_contradictory_config_identity_never_blesses_legacy_cache(tmp_path, asset):
    pd.DataFrame([{"trade_date":DAY,"close":2.43}]).to_csv(tmp_path/"510300.csv",index=False)
    with pytest.raises(ValueError, match="Conflicting|conflicts"):
        LocalCsvBarData(tmp_path,[asset])


def test_legacy_missing_identity_stays_explicit_not_a_match(tmp_path):
    asset = Asset("CN_ETF:510300.SH","510300","ETF")
    df = pd.DataFrame([{"trade_date":"2024-08-19","close":2.4, "code":"510300.SH"},
                       {"trade_date":DAY,"close":2.43, "code":None},
                       {"trade_date":"2024-08-21","close":2.44, "code":None, "exchange":"SH"}])
    df.to_csv(tmp_path/"510300.csv",index=False)
    assert any("2 legacy rows with unverified code/exchange" in n for n in LocalCsvBarData(tmp_path,[asset]).quality.notes)
    assert any("2 legacy rows with unverified code/exchange" in n for n in MarketDataStore(tmp_path).sync_assets([asset],None,None).notes)


class FactorRefreshSource:
    def __init__(self, days):
        self.days = days
    def fetch_bars(self, *args, **kwargs):
        return pd.DataFrame([bar(trade_date=day, close_price=2.42) for day in self.days])


@pytest.mark.parametrize("column", ["adjust_factor", "hfq_factor", "qfq_factor"])
@pytest.mark.parametrize("full", [True, False])
def test_raw_refresh_archives_and_never_rewrites_independent_inline_factors(tmp_path, column, full):
    import hashlib
    days = ["2024-08-19", DAY]
    path = tmp_path / "510050.csv"
    pd.DataFrame({"trade_date":days, "close":2.43, column:[1.0,1.7],
                  column+"_source":["audited:202408","audited:202408"]}).to_csv(path,index=False)
    before = path.read_bytes()
    requested = days if full else [DAY]
    store = MarketDataStore(tmp_path, FactorRefreshSource(requested))
    store.sync_assets([ETF], requested[0], DAY, fetch=True)
    after = path.read_bytes()
    assert after != before
    stored = pd.read_csv(path)
    assert stored[column].tolist() == [1,1.7]
    assert stored[column+"_source"].tolist() == ["audited:202408"]*2
    assert stored["factor_source"].tolist() == ["audited:202408"]*2
    assert stored["close"].tolist() == ([2.42,2.42] if full else [2.43,2.42])
    archive = tmp_path / "market_versions"/"510050"
    assert (archive / (hashlib.sha256(before).hexdigest()+".csv")).read_bytes() == before
    assert LocalCsvBarData(tmp_path,[ETF]).frames[ETF.asset_id].adj_close.iloc[-1] == pytest.approx(2.42*1.7)
    store.sync_assets([ETF], requested[0], DAY, fetch=True)
    assert list(archive.iterdir()) == [archive / (hashlib.sha256(before).hexdigest()+".csv")]
    assert path.read_bytes() == after


@pytest.mark.parametrize(("old","requested","message"), [
    ({"adjust_factor":[1.2,None]}, [DAY], "Missing adjust_factor"),
    ({"hfq_factor":[2,3],"qfq_factor":[1.9,2]}, [DAY], "conflicting inline factor"),
    ({"adjust_factor":[1,1.7]}, ["2024-08-21"], "without verified factors"),
    ({"adjust_factor":[1,1.7]}, ["2024-08-18",DAY], "without verified factors"),
])
def test_invalid_or_uncovered_independent_factors_abort_market_publication(tmp_path, old, requested, message):
    path = tmp_path / "510050.csv"
    pd.DataFrame(dict(trade_date=["2024-08-19",DAY],close=2.43,**old)).to_csv(path,index=False)
    before=path.read_bytes()
    with pytest.raises(ValueError,match=message):
        MarketDataStore(tmp_path,FactorRefreshSource(requested)).sync_assets([ETF],requested[0],requested[-1],fetch=True)
    assert path.read_bytes()==before
    assert not (tmp_path/"data_manifest.json").exists()
    assert not (tmp_path/"market_versions").exists()


def test_factor_reconciliation_rejects_revised_raw_close_before_publishing(tmp_path):
    path = tmp_path/"510050.csv"
    # Historical raw ex-price=2.0; cash payout 0.2 implies factor step 1.10, not the
    # new 1+0.2/2.42 step. An unadjusted provider cannot resolve this source conflict.
    pd.DataFrame({"trade_date":["2024-08-19",DAY],"close":[2.2,2.0],"adjust_factor":[2,2.2]}).to_csv(path,index=False)
    pd.DataFrame({"code":["510050"],"ex_date":[DAY],"dividend_per_share":[.2]}).to_csv(tmp_path/"platform_dividends.csv",index=False)
    before=path.read_bytes()
    with pytest.raises(ValueError,match="inline provider factor conflicts"):
        MarketDataStore(tmp_path,FactorRefreshSource([DAY])).sync_assets([ETF],DAY,DAY,fetch=True)
    assert path.read_bytes()==before and not (tmp_path/"data_manifest.json").exists()
