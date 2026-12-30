from datetime import date
import hashlib
import json

import pandas as pd
import pytest

from scripts.fetch_etf_dividends import parse_dividend, sync_etf_corporate_actions
from src.platform_core.data import LocalCsvBarData
from src.platform_core.dividend_units import read_payout
from src.platform_core.hfq_factors import sync_corporate_action_hfq_factor as sync_factor
from src.platform_core.models import Asset


class Provider:
    def __init__(self, field, amount):
        self.field, self.amount = field, amount

    def fund_open_fund_info_em(self, *, symbol, indicator):
        return pd.DataFrame([{"年份": "2025年", "权益登记日": "2025-01-02", "除息日": "2025-01-03",
                              "分红发放日": "2025-01-06", self.field: self.amount}])


def ingest(root, field, value):
    sync_etf_corporate_actions([{"code": "511090", "asset_id": "CN_ETF:511090.SH", "asset_type": "etf", "name": "test"}],
                               root, Provider(field, value), dividends_only=True)


@pytest.mark.parametrize("field,value,per_share", [
    ("每10份分红", .5, .05), ("每10份分红", "0.5000", .05),
    ("每100份分红", .5, .005), ("每份分红", .5, .5),
    ("每份分红", "每10份派15元", 1.5), ("分红方案", "每百份派发现金红利 1.5 元（含税）", .015),
])
def test_provider_units_through_real_parser(tmp_path, field, value, per_share):
    ingest(tmp_path, field, value)
    frame = pd.read_csv(tmp_path / "platform_dividends.csv")
    assert frame.iloc[0].dividend_per_share == pytest.approx(per_share)
    assert frame.iloc[0].source_field == field
    before = (tmp_path / "platform_dividends.csv").read_bytes()
    ingest(tmp_path, field, value)
    assert (tmp_path / "platform_dividends.csv").read_bytes() == before


@pytest.mark.parametrize("field,value", [
    ("分红方案", "0.5"), ("分红方案", "2025年度方案待定"), ("每10份分红", "每百份派现金0.5元"),
    ("每份分红", "-1"), ("每10份分红", float("inf")), ("每10份分红", "每10份派0.5美元"),
])
def test_ambiguous_unit_or_currency_quarantined_without_financial_write(tmp_path, field, value):
    with pytest.raises(RuntimeError, match="隔离"):
        ingest(tmp_path, field, value)
    assert not (tmp_path / "platform_dividends.csv").exists()
    assert len(list((tmp_path / "quarantine/corporate_actions").glob("*.json"))) == 1


def test_multiple_amount_columns_require_same_normalized_cash():
    assert read_payout(pd.Series({"每10份分红": .5, "每份分红": .05}))[2] == .05
    with pytest.raises(ValueError, match="不一致"):
        read_payout(pd.Series({"每10份分红": .5, "每份分红": .5}))
    with pytest.raises(ValueError):
        parse_dividend(float("nan"))


def test_confirmed_historical_unit_error_repaired_but_unprovable_replacement_is_blocked(tmp_path):
    p = tmp_path / "platform_dividends.csv"
    p.write_text("code,record_date,ex_date,payment_date,raw_text,dividend_per_share\n"
                 "511090,2025-01-02,2025-01-03,2025-01-06,0.5000,0.5\n")
    original = p.read_bytes()
    ingest(tmp_path, "每10份分红", "0.5")
    assert pd.read_csv(p).iloc[0].dividend_per_share == pytest.approx(.05)
    snapshot = tmp_path / "corporate_action_versions" / f"dividends-{hashlib.sha256(original).hexdigest()}.csv"
    assert snapshot.read_bytes() == original
    corrected = p.read_bytes()
    with pytest.raises(ValueError, match="未解决"):
        ingest(tmp_path, "每10份分红", "0.6")
    assert p.read_bytes() == corrected


def bars(root, closes):
    dates = ["2025-01-02", "2025-01-03", "2025-01-06"]
    pd.DataFrame({"trade_date": dates, "close": closes, "volume": [100]*3}).to_csv(root / "A.csv", index=False)
    return dates


@pytest.mark.parametrize("kind,closes,day,value,field,amount", [
    ("dividends", [10, 9, 9], 1, 1, "ex_date", "dividend_per_share"),
    ("splits", [10, 5, 5], 0, 2, "split_date", "split_ratio"),
])
def test_backdated_action_converges_with_clean_full_build_and_archives_first_difference(
        tmp_path, kind, closes, day, value, field, amount):
    days = bars(tmp_path, closes)
    # An earlier bootstrap produced an all-1 derived series; never reinterpret its old values as anchor.
    f = tmp_path / "A_hfq_factor.csv"
    pd.DataFrame({"trade_date": days, "hfq_factor": [1.]*3, "source": "corporate_actions",
                  "updated_at": "old"}).to_csv(f, index=False)
    prior = f.read_bytes()
    e = pd.DataFrame({"code": ["A"], field: [days[day]], amount: [value]})
    e.to_csv(tmp_path / f"platform_{kind}.csv", index=False)
    # Live/research load before sync must not use stale factors and must not change any stored price/factor.
    observed = LocalCsvBarData(tmp_path, [Asset("A","A","A")])
    assert observed.frames["A"]["adj_close"].tolist() == pytest.approx([10.]*3)
    assert f.read_bytes() == prior
    assert "restated from 2025-01-03" in sync_factor("A", tmp_path)
    manifest = json.loads((tmp_path / "A_hfq_factor.meta.json").read_text())
    assert manifest["last_restatement"]["from"] == "2025-01-03"
    assert (tmp_path / "factor_versions/A" / (hashlib.sha256(prior).hexdigest()+".csv")).read_bytes() == prior
    assert pd.read_csv(f).iloc[0].updated_at == "old"
    other = tmp_path / "clean"
    other.mkdir(); bars(other, closes); e.to_csv(other/f"platform_{kind}.csv", index=False); sync_factor("A", other)
    assert pd.read_csv(f).hfq_factor.tolist() == pytest.approx(pd.read_csv(other / f.name).hfq_factor.tolist())
    stored = f.read_bytes(); sync_factor("A", tmp_path)
    assert f.read_bytes() == stored


def test_backdated_ledger_change_inside_frozen_vendor_prefix_is_flagged(tmp_path):
    days = bars(tmp_path, [10, 9, 9])
    ledger = tmp_path / "platform_dividends.csv"
    pd.DataFrame(columns=["code","ex_date","dividend_per_share"]).to_csv(ledger,index=False)
    vendor = tmp_path / "A_hfq_factor.csv"
    pd.DataFrame({"trade_date":days,"hfq_factor":[2.]*3}).to_csv(vendor,index=False)
    original=vendor.read_bytes()
    sync_factor("A",tmp_path)
    pd.DataFrame({"code":["A"],"ex_date":[days[1]],"dividend_per_share":[1.]}).to_csv(ledger,index=False)
    with pytest.raises(ValueError,match="frozen provider"):
        sync_factor("A",tmp_path)
    assert vendor.read_bytes()==original


def test_losing_source_ledger_cannot_erase_history(tmp_path):
    days=bars(tmp_path, [10, 9, 9])
    ledger=tmp_path/"platform_dividends.csv"
    pd.DataFrame({"code":["A"],"ex_date":[days[1]],"dividend_per_share":[1.]}).to_csv(ledger,index=False)
    sync_factor("A",tmp_path)
    original=(tmp_path/"A_hfq_factor.csv").read_bytes()
    ledger.rename(tmp_path/"unavailable-dividends")
    with pytest.raises(ValueError,match="missing"):
        sync_factor("A",tmp_path)
    assert (tmp_path/"A_hfq_factor.csv").read_bytes()==original


def test_corrupted_factor_not_consumed_or_overwritten(tmp_path):
    dates = bars(tmp_path, [10, 9, 9])
    pd.DataFrame({"code":["A"], "ex_date":[dates[1]], "dividend_per_share":[1]}).to_csv(
        tmp_path / "platform_dividends.csv", index=False)
    sync_factor("A", tmp_path)
    p=tmp_path/"A_hfq_factor.csv"
    p.write_bytes(p.read_bytes().replace(b"1.1111111111111112", b"8.8888888888888888"))
    before=p.read_bytes()
    with pytest.raises(ValueError,match="manifest"):
        sync_factor("A",tmp_path)
    assert p.read_bytes() == before
    with pytest.raises(ValueError,match="manifest"):
        LocalCsvBarData(tmp_path,[Asset("A","A","A")])


@pytest.mark.parametrize("inline,correct", [([2, 2, 2], False), ([2, 2.22222222222222, 2.22222222222222], True)])
def test_nontrivial_inline_history_never_rebased_to_one_on_sync(tmp_path, inline, correct):
    days=bars(tmp_path,[10,9,9]); p=tmp_path/"A.csv"
    raw=pd.read_csv(p);raw["adjust_factor"]=inline;raw.to_csv(p,index=False)
    before=p.read_bytes()
    pd.DataFrame({"code":["A"],"ex_date":[days[1]],"dividend_per_share":[1.]}).to_csv(
        tmp_path/"platform_dividends.csv",index=False)
    if correct:
        prior=LocalCsvBarData(tmp_path,[Asset("A","A","A")]).frames["A"]["adj_close"].tolist()
        assert "inline" in sync_factor("A",tmp_path)
        assert LocalCsvBarData(tmp_path,[Asset("A","A","A")]).frames["A"]["adj_close"].tolist()==prior
        assert prior==pytest.approx([20.]*3)
    else:
        with pytest.raises(ValueError,match="inline provider factor conflicts"):
            sync_factor("A",tmp_path)
        with pytest.raises(ValueError,match="inline provider factor conflicts"):
            LocalCsvBarData(tmp_path,[Asset("A","A","A")])
    assert p.read_bytes()==before
    assert not (tmp_path/"A_hfq_factor.csv").exists()


@pytest.mark.parametrize("payday,hard", [("",False),("2025-01-01",True)])
def test_full_mode_quarantines_incomplete_or_inconsistent_dividend_dates(tmp_path,payday,hard):
    from scripts.fetch_etf_dividends import InvalidCorporateAction
    class Client(Provider):
        def fund_open_fund_info_em(self, *, symbol, indicator):
            if indicator == "拆分详情":
                return pd.DataFrame()
            return super().fund_open_fund_info_em(symbol=symbol, indicator=indicator).assign(分红发放日=payday)
    with pytest.raises(RuntimeError,match="分红日期") as caught:
        sync_etf_corporate_actions([{"code":"511090","asset_type":"etf"}],tmp_path,Client("每份分红",.05))
    assert isinstance(caught.value,InvalidCorporateAction) is hard
    assert not (tmp_path/"platform_dividends.csv").exists()
    assert len(list((tmp_path/"quarantine/corporate_actions").glob("*.json")))==1


@pytest.mark.parametrize("kind,closes", [("dividends", [10, 9, 9]), ("splits", [10, 5, 5])])
def test_explicit_event_override_drives_signal_and_keeps_default_sidecar_untouched(tmp_path, kind, closes):
    from src.platform_core.data import load_backtest_market
    from src.platform_core.corporate_actions import load_corporate_actions
    days = bars(tmp_path, closes)
    different = tmp_path / ("alternate_" + kind + ".csv")
    default = tmp_path / ("platform_" + kind + ".csv")
    if kind == "dividends":
        row = {"code":"A", "record_date":days[0], "ex_date":days[1], "payment_date":days[-1],
               "dividend_per_share":1}
        smaller = {**row, "dividend_per_share":.5}
    else:
        row = {"code":"A", "split_date":days[0], "split_ratio":2}
        smaller = {**row, "split_ratio":1.0}
    pd.DataFrame([row]).to_csv(different,index=False)
    pd.DataFrame([smaller]).to_csv(default,index=False)
    # Identity split is not a correction and must not trigger a misleading half-price comparison.
    if kind != "splits":
        sync_factor("A", tmp_path)
    stored = {p.name:p.read_bytes() for p in tmp_path.glob("A_hfq_factor*")}
    config = {"assets":[{"code":"A","asset_id":"A","asset_type":"etf"}],
              "data":{"data_dir":str(tmp_path), f"{kind}_csv":str(different)}}
    assert load_corporate_actions(config, kind)
    market = load_backtest_market(config)
    assert market.frames["A"].adj_close.tolist() == pytest.approx([10.]*3)
    assert stored == {p.name:p.read_bytes() for p in tmp_path.glob("A_hfq_factor*")}
    different.unlink()
    with pytest.raises(FileNotFoundError):
        load_backtest_market(config)


def test_prior_unversioned_generated_history_not_erased_by_partial_event_inputs(tmp_path):
    days=bars(tmp_path,[10,9,9])
    old=tmp_path/"A_hfq_factor.csv"
    pd.DataFrame({"trade_date":days,"hfq_factor":[1,10/9,10/9],"source":"corporate_actions"}).to_csv(old,index=False)
    before=old.read_bytes()
    pd.DataFrame(columns=["code","split_date","split_ratio"]).to_csv(tmp_path/"platform_splits.csv",index=False)
    with pytest.raises(ValueError,match="missing source ledger"):
        sync_factor("A",tmp_path)
    with pytest.raises(ValueError,match="missing source ledger"):
        LocalCsvBarData(tmp_path,[Asset("A","A","A")])
    assert old.read_bytes() == before
    assert not (tmp_path/"A_hfq_factor.meta.json").exists()


def test_inline_history_does_not_bypass_missing_manifest_sidecar(tmp_path):
    bars(tmp_path,[10,5,5]);p=tmp_path/"A.csv"
    pd.read_csv(p).assign(hfq_factor=[1,2,2]).to_csv(p,index=False)
    (tmp_path/"A_hfq_factor.meta.json").write_text('{"code":"A","method":"bogus","factor_sha256":"abc"}')
    with pytest.raises(ValueError,match="manifest"):
        sync_factor("A",tmp_path)
    with pytest.raises(ValueError,match="manifest"):
        LocalCsvBarData(tmp_path,[Asset("A","A","A")])
    assert not (tmp_path/"A_hfq_factor.csv").exists()


@pytest.mark.parametrize("extra", [{"price_basis":"qfq"}, {"data_source":"tencent","adjust":"none"},
                                    {"close_price":23}, {"symbol":"159985.SZ","market":"sz"}])
def test_direct_publisher_validates_raw_close_aliases_price_basis_and_identity(tmp_path,extra):
    days=bars(tmp_path,[10,9,9]);p=tmp_path/"A.csv"
    pd.read_csv(p).assign(**extra).to_csv(tmp_path/"510300.csv",index=False)
    pd.DataFrame([{"code":"510300","ex_date":days[1],"dividend_per_share":1}]).to_csv(
        tmp_path/"platform_dividends.csv",index=False)
    with pytest.raises(ValueError):
        sync_factor("510300",tmp_path)
    assert not (tmp_path/"510300_hfq_factor.csv").exists()


def test_hfq_split_waits_for_observed_post_split_price(tmp_path):
    days = bars(tmp_path, [10,10,5])
    p=tmp_path/"A.csv"
    pd.read_csv(p).assign(volume=[100,0,100],is_suspended=[False,True,False]).to_csv(p,index=False)
    pd.DataFrame([{"code":"A","split_date":days[0],"split_ratio":2}]).to_csv(
        tmp_path/"platform_splits.csv",index=False)
    assert "updated" in sync_factor("A",tmp_path)
    assert pd.read_csv(tmp_path/"A_hfq_factor.csv").hfq_factor.tolist() == pytest.approx([1,1,2])
    assert LocalCsvBarData(tmp_path,[Asset("A","A","A")]).frames["A"].adj_close.tolist() == pytest.approx([10]*3)


def test_dividends_before_one_available_reinvestment_are_additive(tmp_path):
    days=["2025-01-02","2025-01-06"]
    pd.DataFrame({"trade_date":days,"close":[10,8],"volume":[100,100]}).to_csv(tmp_path/"A.csv",index=False)
    pd.DataFrame({"code":["A","A"],"ex_date":["2025-01-03",days[1]],
                  "dividend_per_share":[1,1]}).to_csv(tmp_path/"platform_dividends.csv",index=False)
    sync_factor("A",tmp_path)
    assert pd.read_csv(tmp_path/"A_hfq_factor.csv").hfq_factor.tolist() == pytest.approx([1,1.25])
    assert LocalCsvBarData(tmp_path,[Asset("A","A","A")]).frames["A"].adj_close.tolist() == pytest.approx([10,10])


def test_research_does_not_mark_suspended_cum_dividend_price_plus_cash():
    from src.platform_core.execution import ExecutionConfig, ExecutionEngine
    from src.platform_core.models import Bar, PortfolioState, Position
    day=date(2025,1,3)
    stale=Bar(day,"A",10,10,10,10,is_suspended=True,valuation_only_reason="unverified_ex_price")
    held=PortfolioState(100, positions={"A":Position("A",100,10)})
    with pytest.raises(ValueError,match="除息"):
        held.validated_close_marks({"A":stale})
    assert held.cash == 100 and held.positions["A"].quantity == 100
    assert PortfolioState(1000).validated_close_marks({"A":stale}) == {}
    assert ExecutionEngine(ExecutionConfig.from_config({}))._price_for_bar(stale) is None


def test_cached_market_detects_new_action_file_instead_of_mixing_quotes_and_new_cash(tmp_path):
    days=bars(tmp_path,[10,9,9])
    market=LocalCsvBarData(tmp_path,[Asset("A","A","A")])
    market.with_window().assert_event_version()
    pd.DataFrame([{"code":"A","ex_date":days[1],"dividend_per_share":1}]).to_csv(
        tmp_path/"platform_dividends.csv",index=False)
    with pytest.raises(ValueError,match="after this market snapshot"):
        market.with_window().assert_event_version()


class FullActionFeed:
    def __init__(self, dividend=None, split=None):
        self.dividend, self.split = dividend, split

    def fund_open_fund_info_em(self, *, symbol, indicator):
        entry = self.split if indicator == "拆分详情" else self.dividend
        return pd.DataFrame([entry]) if entry else pd.DataFrame()


def test_changed_payment_date_blocks_even_after_upstream_omits_event(tmp_path):
    from src.platform_core.action_quarantine import check
    asset = [{"code":"511090","asset_type":"etf"}]
    original={"年份":"2025","权益登记日":"2025-01-02","除息日":"2025-01-03",
              "分红发放日":"2025-01-06","每份分红":.5}
    sync_etf_corporate_actions(asset,tmp_path,FullActionFeed(dividend=original))
    p=tmp_path/"platform_dividends.csv";before=p.read_bytes()
    revised={**original,"分红发放日":"2025-01-08"}
    with pytest.raises(ValueError,match="未解决"):
        sync_etf_corporate_actions(asset,tmp_path,FullActionFeed(dividend=revised))
    assert p.read_bytes() == before
    with pytest.raises(ValueError,match="payment_date"):
        sync_etf_corporate_actions(asset,tmp_path,FullActionFeed())
    with pytest.raises(ValueError,match="payment_date"):
        check(tmp_path,"511090")
    # An affirmatively agreed record retires only the pointer, not the captured evidence.
    sync_etf_corporate_actions(asset,tmp_path,FullActionFeed(dividend=original))
    check(tmp_path,"511090")
    assert p.read_bytes()==before and list((tmp_path/"quarantine/corporate_actions").glob("*.json"))


@pytest.mark.parametrize("existing", [False,True])
def test_disputed_split_terms_stop_full_fetch_and_leave_original_intact(tmp_path,existing):
    from scripts.fetch_etf_dividends import InvalidCorporateAction
    asset=[{"code":"511090","asset_type":"etf"}]
    pd.DataFrame({"trade_date":["2025-01-02","2025-01-03"],"close":[10,5],"volume":[100,100]}).to_csv(
        tmp_path/"511090.csv",index=False)
    def feed(ratio,day="2025-01-02"):
        return FullActionFeed(split={"拆分折算日":day,"拆分折算比例":ratio})
    p=tmp_path/"platform_splits.csv"
    if existing:
        sync_etf_corporate_actions(asset,tmp_path,feed("1:2"))
    original=p.read_bytes() if p.exists() else None
    with pytest.raises(InvalidCorporateAction,match="冲突"):
        sync_etf_corporate_actions(asset,tmp_path,feed("1:0.01"))
    assert (p.read_bytes() if p.exists() else None) == original
    assert list((tmp_path/"quarantine/corporate_actions/open").glob("*.json"))
    sync_etf_corporate_actions(asset,tmp_path,feed("1:2"))
    assert pd.read_csv(p).split_ratio.tolist() == [2.]
    # A future reference day with no subsequent observation stays pending, not a fictitious confirmed split.
    sync_etf_corporate_actions(asset,tmp_path,feed("1:2","2025-01-10"))
    assert pd.read_csv(p).split_ratio.tolist() == [2.]


def test_official_ex_reference_wins_over_stale_no_trade_open():
    from src.platform_core.execution import ExecutionConfig, ExecutionEngine
    from src.platform_core.models import Bar
    d=date(2025,1,3); bar=Bar(d,"A",10,10,9,9,is_suspended=True,valuation_only_reason="zero_volume",
                              valuation_reference_close=9.)
    assert ExecutionEngine(ExecutionConfig.from_config({}))._price_for_bar(bar) == 9.
