"""A provider revised the 12/28 close after the NAV was booked (44.50 difference)."""
import json

import numpy as np
import pandas as pd
import pytest

from src.platform_core import live_email
from src.platform_core.live import LivePortfolio


def account(tmp_path, *, deposit=False):
    days = ["2026-12-24", "2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30"]
    booked = [10., 10.1, 10.2, 10.3, 10.4]
    market, folder = tmp_path / "market", tmp_path / "account"
    market.mkdir()
    folder.mkdir()
    pd.DataFrame({"trade_date": days, "close": [10., 10.1, 10.19, 10.3, 10.4]}).to_csv(
        market / "AAA.csv", index=False)
    rows = []
    for i, (day, price) in enumerate(zip(days, booked)):
        cash = 55500 + (1000 if deposit and i >= 2 else 0)
        rows.append(dict(date=day, cash=cash, positions_value=price*4450,
                         total_value=cash + price*4450,
                         external_flow=100000 if i == 0 else 1000 if deposit and i == 2 else 0))
    LivePortfolio._recompute_unit_chain(rows)
    pd.DataFrame(rows).to_csv(folder / "real_nav.csv", index=False)
    trades = [(days[0], "INITIAL_CAPITAL", "", 0, 0, 0, 100000, 100000),
              (days[0], "BUY", "AAA", 4450, 44500, 0, -44500, 0)]
    if deposit:
        trades.append((days[2], "DEPOSIT", "", 0, 0, 0, 1000, 1000))
    pd.DataFrame(trades, columns=["date", "event", "code", "quantity", "gross_amount", "fee",
                                  "cash_delta", "external_flow"]).to_csv(folder/"execution_ledger.csv", index=False)
    (folder / "portfolio_state.json").write_text("{}", encoding="utf-8")
    return {"data": {"data_dir": str(market)}, "assets": [{"asset_id": "A", "code": "AAA"}]}, folder


@pytest.mark.parametrize("deposit", [False, True])
def test_legacy_gap_preserves_books_and_six_charts(tmp_path, deposit, monkeypatch):
    config, folder = account(tmp_path, deposit=deposit)
    before = {p: p.read_bytes() for p in folder.iterdir()}
    with pytest.raises(ValueError, match="持仓市值"):
        live_email.load_daily_history(config, folder, "2026-12-30")
    charts = []

    def capture(curves, total, kind, colors):
        charts.append((kind, curves, total))
        return b"synthetic"

    monkeypatch.setattr(live_email, "_chart", capture)
    body, images, _ = live_email.build_daily_email(config, folder, "2026-12-30", "测试账本")
    assert len(images) == 6 and "2026-12-28" in body and "该日分项留空" in body
    assert {p: p.read_bytes() for p in folder.iterdir()} == before
    for k in [0, 3]:
        _, _, total_nav = charts[k]
        _, parts, total_contribution = charts[k+1]
        _, weights, _ = charts[k+2]
        assert weights.loc["2026-12-28"].isna().all() and weights.loc["2026-12-29"].notna().all()
        assert total_nav.loc["2026-12-28"] == pytest.approx(1.0089)
        if deposit:
            assert parts.index[0] == pd.Timestamp("2026-12-29")
            assert "自2026-12-29重新起算" in body and parts.iloc[0].eq(0).all()
        else:
            assert parts.loc["2026-12-28"].isna().all()
            assert parts.loc["2026-12-29", "AAA"] == pytest.approx(1.335)
            assert parts.loc["2026-12-30", "AAA"] == pytest.approx(1.78)
        assert np.allclose(parts.dropna().sum(axis=1), total_contribution.loc[parts.dropna().index])


def test_booking_price_beats_later_revised_quote(tmp_path):
    config, folder = account(tmp_path)
    navfile = folder / "real_nav.csv"
    rows = pd.read_csv(navfile, dtype=str)
    rows.loc[2, "valuation_prices"] = json.dumps({"AAA": 10.2})
    rows.to_csv(navfile, index=False)
    _, _adjusted, weights, linked, _ = live_email.load_daily_history(config, folder, "2026-12-30")
    assert weights.loc["2026-12-28", "AAA"] == pytest.approx(45390 / 100890)
    assert np.isfinite(linked).all().all()


@pytest.mark.parametrize("status,recorded", [
    ("verified", ""), ("unavailable", '{"AAA":10.2}'), ("unavailable", ""), ("typo", ""),
])
def test_new_price_evidence_is_not_treated_as_legacy(tmp_path, status, recorded):
    config, folder = account(tmp_path)
    file = folder / "real_nav.csv"
    rows = pd.read_csv(file, dtype=str)
    rows.loc[2, "valuation_prices_status"] = status
    rows.loc[2, "valuation_prices"] = recorded
    rows.to_csv(file, index=False)
    with pytest.raises(ValueError):
        live_email.build_daily_email(config, folder, "2026-12-30", "")


def test_opening_balance_can_have_zero_nav_flow(tmp_path):
    config, folder = account(tmp_path)
    navfile = folder / "real_nav.csv"
    rows = pd.read_csv(navfile, dtype=str)
    rows.loc[0, "external_flow"] = "0"
    rows.loc[2, "valuation_prices"] = '{"AAA":10.2}'
    rows.to_csv(navfile, index=False)
    live_email.load_daily_history(config, folder, "2026-12-30")


def test_subcent_book_rounding_does_not_distort_weights_or_hide_negative_cash(tmp_path):
    config, folder = account(tmp_path)
    market = tmp_path / "market" / "AAA.csv"
    bars = pd.read_csv(market)
    bars["close"] = [1.001, 1.004, 1.001, 1.004, 1.001]
    bars.to_csv(market, index=False)
    rows = pd.read_csv(folder/"real_nav.csv")
    ledger = pd.read_csv(folder/"execution_ledger.csv")
    ledger[["gross_amount", "cash_delta"]] = ledger[["gross_amount", "cash_delta"]].astype(float)
    ledger.loc[1, ["quantity", "gross_amount", "cash_delta"]] = [101, 101.10, -101.10]
    for initial in [1000., 100.]:
        ledger.loc[0, ["cash_delta", "external_flow"]] = initial
        ledger.to_csv(folder/"execution_ledger.csv", index=False)
        cash = initial - 101.10
        rows["cash"] = cash
        rows["positions_value"] = (bars["close"] * 101).round(2)
        rows["total_value"] = (rows["positions_value"] + cash).round(2)
        rows["external_flow"] = 0.
        rows.loc[0, "external_flow"] = initial
        records = rows.to_dict("records")
        LivePortfolio._recompute_unit_chain(records)
        rows = pd.DataFrame(records)
        rows.to_csv(folder/"real_nav.csv", index=False)
        if cash >= 0:
            *_, weights, _linked, _chain = live_email.load_daily_history(config, folder, "2026-12-30")
            assert np.allclose(weights.sum(axis=1), 1., rtol=0, atol=1e-12)
            assert len(live_email.build_daily_email(config, folder, "2026-12-30", "")[1]) == 6
        else:
            with pytest.raises(ValueError, match="现金余额为负"):
                live_email.build_daily_email(config, folder, "2026-12-30", "")


@pytest.mark.parametrize("error", ["fee", "short", "interval"])
def test_flow_in_legacy_gap_does_not_excuse_invalid_ledger(tmp_path, error):
    config, folder = account(tmp_path, deposit=True)
    path = folder / "execution_ledger.csv"
    ledger = pd.read_csv(path)
    if error == "fee":
        extra = [("BUY", 10, 102, 5, -102), ("SELL", 10, 102, 0, 102)]
    elif error == "short":
        extra = [("SELL", 4500, 45000, 0, 45000), ("BUY", 4500, 45000, 0, -45000)]
    else:
        # The endpoints tie and units changed in the gap, but the net cost
        # of a legacy internal transfer cannot reconcile to portfolio P&L.
        extra = [("INTERNAL_TRANSFER_IN", 10, 102, 0, -100), ("SELL", 10, 100, 0, 100)]
    for event, qty, gross, fee, delta in extra:
        ledger.loc[len(ledger)] = ("2026-12-28", event, "AAA", qty, gross, fee, delta, 0)
    ledger.to_csv(path, index=False)
    with pytest.raises(ValueError):
        live_email.build_daily_email(config, folder, "2026-12-30", "")


@pytest.mark.parametrize("error", ["invalid_snapshot", "wrong_snapshot", "null", "NaN", "NULL", "None",
                                   "today", "cash", "flow", "units"])
def test_report_never_excuses_new_or_unrelated_mismatch(tmp_path, error):
    config, folder = account(tmp_path)
    path = folder / "real_nav.csv"
    rows = pd.read_csv(path)
    if error in ("invalid_snapshot", "wrong_snapshot"):
        rows.loc[2, "valuation_prices"] = "{}" if error == "invalid_snapshot" else '{"AAA":10.19}'
    elif error in ("null", "NaN", "NULL", "None"):
        rows.loc[2, "valuation_prices"] = error
    elif error == "today":
        market = tmp_path / "market" / "AAA.csv"
        frame = pd.read_csv(market)
        frame.loc[4, "close"] = 10.39
        frame.to_csv(market, index=False)
    else:
        field = {"cash": "cash", "flow": "external_flow", "units": "unit_nav"}[error]
        rows.loc[2, field] += 1
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError):
        live_email.build_daily_email(config, folder, "2026-12-30", "")


@pytest.mark.parametrize("day", [1, 2])
@pytest.mark.parametrize("broken", ["", "NaN", "Infinity", "nonsense", "-100", "0", "123456.789"])
def test_legacy_quote_gap_never_excuses_corrupt_booked_units(tmp_path, day, broken):
    config, folder = account(tmp_path, deposit=True)
    path = folder / "real_nav.csv"
    rows = pd.read_csv(path, dtype=str)
    rows.loc[day, "units"] = broken
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError, match="账载基金份额"):
        live_email.build_daily_email(config, folder, "2026-12-30", "")


def test_legacy_nav_without_units_col_remains_readable(tmp_path, monkeypatch):
    config, folder = account(tmp_path)
    path = folder / "real_nav.csv"
    pd.read_csv(path).drop(columns=["units"]).to_csv(path, index=False)
    monkeypatch.setattr(live_email, "_chart", lambda *args: b"synthetic")
    assert len(live_email.build_daily_email(config, folder, "2026-12-30", "")[1]) == 6


def test_booked_units_precision_scales_with_large_account(tmp_path, monkeypatch):
    config, folder = account(tmp_path, deposit=True)
    path = folder / "real_nav.csv"
    ledger_path = folder / "execution_ledger.csv"
    rows, ledger = pd.read_csv(path), pd.read_csv(ledger_path)
    factor = 100_000
    columns = ["total_value", "positions_value", "cash", "external_flow"]
    rows[columns] *= factor
    columns = ["quantity", "gross_amount", "fee", "cash_delta", "external_flow"]
    ledger[columns] *= factor
    ledger.to_csv(ledger_path, index=False)
    records = rows.to_dict("records")
    LivePortfolio._recompute_unit_chain(records)
    rows = pd.DataFrame(records)
    rows.to_csv(path, index=False)
    # A large holding of units magnifies ordinary eight-decimal NAV rounding.
    rows = pd.read_csv(path)
    assert (rows["units"] * rows["unit_nav"] - rows["total_value"]).abs().max() > .01
    monkeypatch.setattr(live_email, "_chart", lambda *args: b"synthetic")
    assert len(live_email.build_daily_email(config, folder, "2026-12-30", "")[1]) == 6


@pytest.mark.parametrize("book_cash,ledger_cash", [(-.01, 0.), (0., -.01), (-.01, -.01)])
def test_legacy_quote_gap_never_excuses_cent_overdraft(tmp_path, book_cash, ledger_cash):
    config, folder = account(tmp_path)
    path = folder / "real_nav.csv"
    rows = pd.read_csv(path)
    rows["cash"] = book_cash
    rows["total_value"] = rows["positions_value"] + book_cash
    rows["external_flow"] = 0.
    rows.loc[0, "external_flow"] = 44500 + ledger_cash
    records = rows.to_dict("records")
    LivePortfolio._recompute_unit_chain(records)
    pd.DataFrame(records).to_csv(path, index=False)
    path = folder / "execution_ledger.csv"
    ledger = pd.read_csv(path)
    ledger[["cash_delta", "external_flow"]] = ledger[["cash_delta", "external_flow"]].astype(float)
    ledger.loc[0, ["cash_delta", "external_flow"]] = 44500 + ledger_cash
    ledger.to_csv(path, index=False)
    with pytest.raises(ValueError, match="现金余额为负"):
        live_email.build_daily_email(config, folder, "2026-12-30", "")


def test_tiny_floating_cash_noise_is_not_an_overdraft(tmp_path, monkeypatch):
    config, folder = account(tmp_path)
    path = folder / "real_nav.csv"
    rows = pd.read_csv(path)
    rows["cash"] = 0.
    rows["total_value"] = rows["positions_value"]
    rows["external_flow"] = 0.
    rows.loc[0, "external_flow"] = 44500
    records = rows.to_dict("records")
    LivePortfolio._recompute_unit_chain(records)
    pd.DataFrame(records).to_csv(path, index=False)
    path = folder / "execution_ledger.csv"
    ledger = pd.read_csv(path)
    ledger[["cash_delta", "external_flow"]] = ledger[["cash_delta", "external_flow"]].astype(float)
    ledger.loc[0, ["cash_delta", "external_flow"]] = 44500.
    for event, delta in [("DEPOSIT", .3), ("WITHDRAWAL", -.1), ("WITHDRAWAL", -.2)]:
        ledger.loc[len(ledger)] = ("2026-12-24", event, "", 0, 0, 0, delta, delta)
    ledger.to_csv(path, index=False)
    monkeypatch.setattr(live_email, "_chart", lambda *args: b"synthetic")
    assert len(live_email.build_daily_email(config, folder, "2026-12-30", "")[1]) == 6
