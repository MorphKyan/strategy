import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from src.platform_core.data import LocalCsvBarData
from src.platform_core.models import parse_date
from src.platform_core.valuation_prices import close_snapshot, decode_valuation_prices
from test_platform_live import _make_portfolio, _write_holdings, _write_market_data


def test_real_valuation_prices_are_raw_used_prices_and_follow_revaluation(tmp_path):
    p = _make_portfolio(tmp_path)
    market_dir = Path(p.market_dir)
    _write_market_data(market_dir, closes={"AAA": {"2024-01-30": 11.125}, "BBB": {"2024-01-30": 9.2}})
    # HFQ-adjusted price is intentionally different from the value used by NAV.
    a = market_dir / "AAA.csv"
    frame = pd.read_csv(a)
    frame["adjust_factor"] = 2
    frame.to_csv(a, index=False)
    holdings = _write_holdings(tmp_path / "h.csv", ["AAA,100,10"])
    p.reconcile(holdings, cash=9000, asof_date="2024-01-29")
    p.mark_to_market("2024-01-30")
    rows = p._read_real_nav_rows()
    assert json.loads(rows[0]["valuation_prices"]) == {"AAA": 10, "BBB": 10}
    assert json.loads(rows[1]["valuation_prices"]) == {"AAA": 11.125, "BBB": 9.2}
    assert rows[1]["valuation_prices_status"] == "verified"
    assert rows[1]["total_value"] == "10112.50"

    _write_market_data(market_dir, closes={"AAA": {"2024-01-30": 11.25}, "BBB": {"2024-01-30": 9.2}})
    p.mark_to_market("2024-01-30")  # same-day corrected source: validates current book price
    rows = p._read_real_nav_rows()
    assert rows[1]["total_value"] == "10125.00"
    assert json.loads(rows[1]["valuation_prices"]) == {"AAA": 11.25, "BBB": 9.2}
    p.mark_to_market("2024-01-31")
    before = p.real_nav_path.read_bytes()
    _write_market_data(market_dir, closes={"AAA": {"2024-01-30": 12.5}})
    assert not p.mark_to_market("2024-01-30")["written"]
    assert p.real_nav_path.read_bytes() == before


def test_legacy_rows_never_gain_a_manufactured_snapshot(tmp_path):
    p = _make_portfolio(tmp_path)
    holdings = _write_holdings(tmp_path / "h.csv", ["AAA,100,10"])
    p.reconcile(holdings, cash=9000, asof_date="2024-01-29")
    frame = pd.read_csv(p.real_nav_path).drop(columns=["valuation_prices", "valuation_prices_status"])
    frame.to_csv(p.real_nav_path, index=False)
    p.mark_to_market("2024-01-29")
    p.mark_to_market("2024-01-30")
    p.amend_flow("2024-01-30", 250)
    rows = p._read_real_nav_rows()
    assert rows[0]["valuation_prices"] == ""
    assert rows[0]["valuation_prices_status"] == ""
    assert json.loads(rows[1]["valuation_prices"]) == {"AAA": 10, "BBB": 10}
    assert rows[1]["valuation_prices_status"] == "verified"


def test_actual_valuation_on_missing_bar_day_does_not_claim_complete_prices(tmp_path, monkeypatch):
    p = _make_portfolio(tmp_path)
    holdings = _write_holdings(tmp_path / "h.csv", ["AAA,100,10"])
    p.reconcile(holdings, cash=9000, asof_date="2024-01-29")
    # Missing non-held BBB bar: the pre-existing valuation has enough prices
    # for the held asset but cannot claim a complete same-day price snapshot.
    b = Path(p.market_dir) / "BBB.csv"
    frame = pd.read_csv(b)
    frame.loc[frame.trade_date != "2024-01-30"].to_csv(b, index=False)
    data = LocalCsvBarData(p.market_dir, p.assets.values(), end_date="2024-01-31")
    day = parse_date("2024-01-30")
    bars = data.bars_on(day)
    assert not bars["B"].is_suspended
    assert bars["B"].valuation_only_reason == "missing_market_bar"
    prices = {a: bar.close for a, bar in bars.items()}
    assert close_snapshot(data, day, prices, p.code_to_asset_id) is None
    # Exercise the valuation writer itself independently of the existing
    # live daily latest-date alignment gate.
    monkeypatch.setattr(p, "_load_data", lambda asof: data)
    result = p.mark_to_market(day)
    assert result["total_value"] == 10000
    assert p._read_real_nav_rows()[-1]["valuation_prices"] == ""
    assert p._read_real_nav_rows()[-1]["valuation_prices_status"] == "unavailable"

    # A genuine same-date revaluation after the missing close arrives has
    # complete evidence for its newly booked amount; this is not a backfill.
    _write_market_data(Path(p.market_dir), closes={"AAA": {"2024-01-30": 11}})
    complete = LocalCsvBarData(p.market_dir, p.assets.values(), end_date="2024-01-31")
    monkeypatch.setattr(p, "_load_data", lambda asof: complete)
    p.mark_to_market(day)
    row = p._read_real_nav_rows()[-1]
    assert row["total_value"] == "10100.00"
    assert row["valuation_prices_status"] == "verified"
    assert json.loads(row["valuation_prices"]) == {"AAA": 11, "BBB": 10}


@pytest.mark.parametrize("operation", ["mark", "reconcile"])
def test_cannot_replace_verified_snapshot_with_missing_evidence(tmp_path, monkeypatch, operation):
    p = _make_portfolio(tmp_path)
    holdings = _write_holdings(tmp_path / "h.csv", ["AAA,100,10"])
    p.reconcile(holdings, cash=9000, asof_date="2024-01-29")
    p.mark_to_market("2024-01-30")
    ledger = p.portfolio_dir / "execution_ledger.csv"
    ledger.write_text("date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n",
                      encoding="utf-8")
    paths = (p.state_path, p.real_nav_path, ledger)
    before = {path: path.read_bytes() for path in paths}

    _write_market_data(Path(p.market_dir), closes={"AAA": {"2024-01-30": 12}})
    b = Path(p.market_dir) / "BBB.csv"
    frame = pd.read_csv(b)
    frame.loc[frame.trade_date != "2024-01-30"].to_csv(b, index=False)
    data = LocalCsvBarData(p.market_dir, p.assets.values(), end_date="2024-01-31")
    day = parse_date("2024-01-30")
    monkeypatch.setattr(p, "_load_data", lambda asof: data)
    with pytest.raises(ValueError, match="拒绝覆盖已有估值价格快照"):
        if operation == "mark":
            p.mark_to_market(day)
        else:
            p.reconcile(holdings, cash=8000, asof_date=day)
    assert {path: path.read_bytes() for path in paths} == before


def test_reconstructed_missing_valuation_does_not_claim_original_price_snapshot(tmp_path, monkeypatch):
    from src.platform_core import live_email

    class Today(date):
        @classmethod
        def today(cls):
            return cls(2024, 1, 31)

    monkeypatch.setattr(live_email, "date", Today, raising=False)
    p = _make_portfolio(tmp_path)
    p.reconcile(_write_holdings(tmp_path / "h.csv", ["AAA,100,10"]),
                cash=9000, asof_date="2024-01-29", external_flow=10000)
    (p.portfolio_dir / "execution_ledger.csv").write_text(
        "date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n"
        "2024-01-29,INITIAL_CAPITAL,,0,0,0,0,10000,10000\n"
        "2024-01-29,BUY,AAA,100,10,1000,0,-1000,0\n",
        encoding="utf-8",
    )
    p.mark_to_market("2024-01-31")
    known = {row["date"]: row["valuation_prices"] for row in p._read_real_nav_rows()}
    assert p.backfill_missing_valuations("2024-01-31") == ["2024-01-30"]
    rows = p._read_real_nav_rows()
    assert rows[1]["valuation_prices"] == ""
    assert rows[1]["valuation_prices_status"] == "unavailable"
    assert rows[1]["total_value"] == "10000.00"
    assert {row["date"]: row["valuation_prices"] for row in (rows[0], rows[2])} == known


@pytest.mark.parametrize("raw", [None, "", " ", float("nan"), pd.NA])
def test_decode_missing_snapshot(raw):
    assert decode_valuation_prices(raw, ["AAA", "BBB"]) is None


@pytest.mark.parametrize("raw", [
    '{"AAA": 2}', '{"AAA": 2, "BBB": 3, "CCC": 4}', '{"AAA": 2, "AAA": 2, "BBB": 3}',
    '{"AAA": true, "BBB": 3}', '{"AAA": "2", "BBB": 3}', '{"AAA": null, "BBB": 3}',
    '{"AAA": NaN, "BBB": 3}', '{"AAA": Infinity, "BBB": 3}', '{"AAA": 1e999, "BBB": 3}',
    '{"AAA": 0, "BBB": 3}', '{"AAA": -1, "BBB": 3}', '[]', "not json", 10,
])
def test_decode_rejects_malformed_snapshot(raw):
    with pytest.raises(ValueError):
        decode_valuation_prices(raw, ["AAA", "BBB"])


def test_decode_code_keys_preserve_leading_zero():
    assert decode_valuation_prices('{"000123": 1.25, "159985": 2}', ["000123", "159985"]) == {
        "000123": 1.25, "159985": 2.0,
    }
