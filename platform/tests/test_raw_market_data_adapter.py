from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from src.platform_core import data_sources
from src.platform_core.data_sources import FinshareDataSource
from src.platform_core.data_store import MarketDataStore
from src.platform_core.models import Asset


class _Provider:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []
        self.headers = {"test": "fixture"}

    def _make_request(self, url, params, headers):
        self.calls.append((url, params, headers))
        return self.responder(params)


def _adapter(eastmoney, tencent, generic=None):
    # Do not import or initialize Finshare or make any real HTTP requests.
    source = FinshareDataSource.__new__(FinshareDataSource)
    source._raw_providers = lambda: {"eastmoney": eastmoney, "tencent": tencent}
    source.fs = SimpleNamespace(get_historical_data=generic or _unexpected)
    return source


def _unexpected(*args, **kwargs):
    pytest.fail("Unexpected provider call")


def _eastmoney_response(code, market, day, close):
    return {
        "rc": 0,
        "data": {
            "code": code,
            "market": market,
            "klines": [f"{day},{close},{close},{close},{close},123,456"],
        },
    }


def _tencent_response(market_code, day, *, raw=True):
    security = {
        "qfqday": [[day, "1.20", "1.21", "1.22", "1.19", "123"]],
        "hfqday": [[day, "8.01", "8.02", "8.03", "8.00", "123"]],
    }
    if raw:
        security["day"] = [[day, "4.20", "4.21", "4.22", "4.19", "123"]]
    return {"code": 0, "data": {market_code: security}}


@pytest.mark.parametrize(("code", "market"), [("510300.SH", 1), ("159985.SZ", 0), ("000300.SH", 1)])
def test_raw_uses_eastmoney_fqt_zero_and_exact_exchange(code, market):
    day = "2026-12-01"
    symbol = code.split(".")[0]

    def eastmoney(params):
        assert params["secid"] == f"{market}.{symbol}"
        assert params["klt"] == 101
        assert params["beg"] == "20261201"
        assert params["end"] == "20261201"
        # Distinct prices for adjusted data. Only fqt=0 may be published.
        return _eastmoney_response(symbol, market, day, {0: 4.21, 1: 1.21, 2: 8.02}[params["fqt"]])

    east = _Provider(eastmoney)
    tencent = _Provider(_unexpected)
    frame = _adapter(east, tencent).fetch_bars(code, start=day, end=day, adjust=None)
    assert frame["close_price"].tolist() == [4.21]
    assert frame["adjustment"].tolist() == ["none"]
    assert frame["data_source"].tolist() == ["eastmoney:raw"]
    assert len(east.calls) == 1
    assert not tencent.calls


@pytest.mark.parametrize("jsonp", [False, True])
def test_tencent_fallback_selects_only_day_when_adjusted_arrays_also_exist(jsonp):
    day = "2026-12-01"
    east = _Provider(lambda _: _eastmoney_response("159985", 1, day, 9.99))  # wrong exchange

    def tencent(params):
        assert params["param"] == f"sz159985,day,{day},{day},1000,"
        assert params["_var"] == "kline_day"
        response = _tencent_response("sz159985", day)
        return "kline_day=" + json.dumps(response) + ";" if jsonp else response

    frame = _adapter(east, _Provider(tencent)).fetch_bars("159985.SZ", start=day, end=day)
    assert len(east.calls) == 1
    assert frame["close_price"].tolist() == [4.21]
    assert frame["trade_date"].tolist() == [date.fromisoformat(day)]
    assert frame["data_source"].tolist() == ["tencent:raw"]
    assert frame["adjust_factor"].tolist() == [1.0]
    assert frame["amount"].isna().all()


@pytest.mark.parametrize("defect", ["adjusted-only", "different-market", "different-day"])
def test_unverified_raw_fallback_rejected_and_existing_file_preserved(tmp_path, defect):
    today = date.today().isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    response = {
        "adjusted-only": _tencent_response("sh510300", today, raw=False),
        "different-market": _tencent_response("hk510300", today),
        "different-day": _tencent_response("sh510300", yesterday),
    }[defect]
    adapter = _adapter(_Provider(lambda _: None), _Provider(lambda _: response))
    asset = Asset(asset_id="CN_ETF:510300.SH", code="510300", name="ETF", exchange="SH")
    path = tmp_path / "510300.csv"
    path.write_text(f"trade_date,close\n{today},4.20\n", encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="No verified unadjusted bars"):
        MarketDataStore(tmp_path, adapter).sync_assets([asset], start=today, end=today, fetch=True)
    assert path.read_bytes() == before
    assert not (tmp_path / "data_manifest.json").exists()


def test_tencent_paginates_when_raw_history_reaches_limit(monkeypatch):
    monkeypatch.setattr(data_sources, "_TENCENT_PAGE_SIZE", 2)
    first, last = "2026-12-01", "2026-12-04"
    responses = {
        last: ["2026-12-03", last],
        "2026-12-02": ["2026-12-02"],
    }

    def tencent(params):
        end = params["param"].split(",")[3]
        rows = [[day, 2.0, 2.0, 2.0, 2.0, 100] for day in responses[end]]
        return {"code": 0, "data": {"sh510300": {"day": rows}}}

    provider = _Provider(tencent)
    frame = _adapter(_Provider(lambda _: None), provider).fetch_bars("510300.SH", start=first, end=last)
    assert [day.isoformat() for day in frame["trade_date"]] == ["2026-12-02", "2026-12-03", last]
    assert len(provider.calls) == 2


@pytest.mark.parametrize(("start", "end"), [("2026-12-29", "2026-12-30"), ("2026-12-29", None), (None, None)])
def test_tencent_raw_requests_explicit_dates_and_preserves_etf_mill_precision(monkeypatch, start, end):
    class _FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 30)

    monkeypatch.setattr(data_sources, "date", _FixedDate)
    expected_first = start or "1990-01-01"
    expected_last = "2026-12-30"

    def tencent(params):
        # QQ's undated 1000-bar response can return a rounded latest ETF
        # price (1.24). The explicitly dated day series retains 1.236.
        code, period, first, last, count, adjustment = params["param"].split(",")
        assert (code, period, count, adjustment) == ("sh563020", "day", "1000", "")
        assert (first, last) == (expected_first, expected_last)
        close = "1.236" if first and last else "1.24"
        return {"code": 0, "data": {code: {"day": [
            ["2026-12-29", "1.235", "1.235", "1.239", "1.230", "123"],
            [last, "1.235", close, "1.240", "1.233", "234"],
        ]}}}

    provider = _Provider(tencent)
    adapter = _adapter(_Provider(lambda _: None), provider)
    frame = adapter.fetch_bars("563020.SH", start=start, end=end)
    assert len(provider.calls) == 1
    assert frame["close_price"].tolist() == [1.235, 1.236]
    assert [day.isoformat() for day in frame["trade_date"]] == ["2026-12-29", expected_last]


@pytest.mark.parametrize("provider", ["eastmoney", "tencent"])
def test_store_persists_verified_raw_provider_and_price(tmp_path, provider):
    today = date.today().isoformat()
    east = _Provider(lambda _: _eastmoney_response("510300", 1, today, 3.42) if provider == "eastmoney" else None)
    tencent = _Provider(lambda _: _tencent_response("sh510300", today))
    adapter = _adapter(east, tencent)
    asset = Asset(asset_id="CN_ETF:510300.SH", code="510300", name="ETF", exchange="SH")
    MarketDataStore(tmp_path, adapter).sync_assets([asset], start=today, end=today, fetch=True)
    stored = pd.read_csv(tmp_path / "510300.csv")
    assert stored["close"].tolist() == [3.42 if provider == "eastmoney" else 4.21]
    assert stored["source"].tolist() == [f"finshare:{provider}:raw"]
    assert stored["trade_date"].tolist() == [today]
    if provider == "tencent":
        assert stored["amount"].isna().all()
    else:
        assert stored["amount"].tolist() == [456]


def test_tencent_missing_amount_preserves_known_same_day_amount_including_zero(tmp_path):
    days = [(date.today() - timedelta(days=offset)).isoformat() for offset in range(3, -1, -1)]
    path = tmp_path / "510300.csv"
    pd.DataFrame({
        "trade_date": days[:3], "close": [3.1, 3.2, 3.3],
        "volume": [100, 100, 100], "amount": [123456.0, 0.0, None],
    }).to_csv(path, index=False)

    def tencent(_):
        # Neither today's volume nor an undocumented trailing field may be
        # reported as turnover merely because the API lacks amount.
        rows = [[day, 4.2, 4.21, 4.22, 4.19, 500, 999999] for day in days]
        return {"code": 0, "data": {"sh510300": {"day": rows}}}

    asset = Asset(asset_id="CN_ETF:510300.SH", code="510300", name="ETF", exchange="SH")
    adapter = _adapter(_Provider(lambda _: None), _Provider(tencent))
    report = MarketDataStore(tmp_path, adapter).sync_assets([asset], start=days[0], end=days[-1], fetch=True)
    stored = pd.read_csv(path)
    assert stored["close"].tolist() == [4.21] * 4
    assert stored["volume"].tolist() == [500] * 4
    assert stored["amount"].iloc[:2].tolist() == [123456.0, 0.0]
    assert stored["amount"].iloc[2:].isna().all()
    assert any("Tencent raw amount unavailable" in note for note in report.notes)
    # The persisted CSV distinguishes missing (blank) from explicit zero
    # and can still be read by the existing execution/bar interface.
    from src.platform_core.data import LocalCsvBarData

    bars = LocalCsvBarData(tmp_path, [asset])
    assert bars.bars_on(date.today())[asset.asset_id].close == 4.21
    assert not bars.bars_on(date.today())[asset.asset_id].is_suspended


def test_explicit_raw_amount_zero_can_correct_previous_nonzero_amount(tmp_path):
    today = date.today().isoformat()
    path = tmp_path / "510300.csv"
    pd.DataFrame({"trade_date": [today], "close": [3.1], "amount": [123456.0]}).to_csv(path, index=False)
    response = _eastmoney_response("510300", 1, today, 4.21)
    response["data"]["klines"] = [f"{today},4.2,4.21,4.22,4.19,123,0"]
    asset = Asset(asset_id="CN_ETF:510300.SH", code="510300", name="ETF", exchange="SH")
    source = _adapter(_Provider(lambda _: response), _Provider(_unexpected))
    MarketDataStore(tmp_path, source).sync_assets([asset], start=today, end=today, fetch=True)
    assert pd.read_csv(path)["amount"].tolist() == [0.0]


@pytest.mark.parametrize(("adjust", "expected"), [("qfq", 1.21), ("hfq", 8.02)])
def test_explicit_adjusted_request_keeps_existing_finshare_path(adjust, expected):
    day = "2026-12-01"

    def generic(code, start, end, adjust):
        assert (code, start, end) == ("510300.SH", day, day)
        return [{"trade_date": day, "close_price": {"qfq": 1.21, "hfq": 8.02}[adjust]}]

    adapter = _adapter(_Provider(_unexpected), _Provider(_unexpected), generic)
    frame = adapter.fetch_bars("510300.SH", start=day, end=day, adjust=adjust)
    assert frame["close_price"].tolist() == [expected]


@pytest.mark.parametrize("code", ["000300", "510300.HK", "AAPL.US", "CBA21801"])
def test_unsupported_raw_identity_fails_instead_of_querying_another_market(code):
    adapter = _adapter(_Provider(_unexpected), _Provider(_unexpected))
    with pytest.raises(ValueError, match="unambiguous SH or SZ"):
        adapter.fetch_bars(code)
