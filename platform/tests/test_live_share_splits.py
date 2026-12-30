"""Isolated real-account entry points: corporate conversions are never trades or cash flows."""
import csv
from dataclasses import replace

import pytest

from src.platform_core.live import LivePortfolio
from src.platform_core.live_dividends import expected_income
from src.platform_core.live_email import load_daily_history
from src.platform_core.live_manual_trade import Trade, preview, record_confirmed
from src.platform_core.live_publication import image
from src.platform_core.live_trade_edit import editable
from src.platform_core.models import parse_date
from test_platform_live import _live_config, _write_holdings, _write_market_data


OPEN, EX, NEXT = "2024-01-29", "2024-01-30", "2024-01-31"
HEADER = "date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n"


def setup(tmp_path, *, feed=True, quantity=100):
    market = tmp_path / "data"
    _write_market_data(market, closes={"AAA": {EX: 5, NEXT: 5.5}})
    p = LivePortfolio("split", _live_config(market), output_root=tmp_path / "live")
    h = _write_holdings(tmp_path / "broker.csv", [f"AAA,{quantity},10"])
    p.reconcile(h, cash=0, asof_date=OPEN)
    ledger = p.portfolio_dir / "execution_ledger.csv"
    capital = quantity * 10
    ledger.write_text(HEADER + f"{OPEN},INITIAL_CAPITAL,,0,0,0,0,{capital},{capital}\n"
                      + f"{OPEN},BUY,AAA,{quantity},10,{capital},0,{-capital},0\n")
    if feed:
        split_file(p)
    return p, h, ledger


def split_file(p, ratio=2):
    (p.market_dir / "platform_splits.csv").write_text(f"code,split_date,split_ratio\nAAA,{OPEN},{ratio}\n")


def test_live_cycle_split_freezes_denomination_not_cash_or_fills(tmp_path):
    p, h, ledger = setup(tmp_path)
    opening, source = p._read_real_nav_rows()[0], ledger.read_bytes()
    p.cycle(EX, do_sync=False)
    v = p.mark_to_market(EX)
    assert v["total_value"] == 1000 and v["asset_changes"]["A"] == {"pct": 0, "pnl": 0}
    assert v["unit_nav"] == 1 and v["float_pnl"] == 0 and v["realized_pnl"] == 0
    state = p._load_state()
    assert (state.positions["A"].quantity, state.positions["A"].cost_basis) == (200, 5)
    assert state.cash == 0 and len(state.live_accounting["splits"]) == 1
    # Reconciled post-event shares must not be converted again; absent unit cost retains the proved basis.
    _write_holdings(h, ["AAA,200,"])
    for _ in range(2):
        p.reconcile(h, 0, EX)
        assert p.mark_to_market(EX)["total_value"] == 1000
    assert p._read_real_nav_rows()[0] == opening and ledger.read_bytes() == source
    assert p._load_state().positions["A"].cost_basis == 5
    later = p.mark_to_market(NEXT)
    assert later["total_value"] == 1100
    nav, _, weights, linked, chain = load_daily_history(p.config, p.portfolio_dir, NEXT)
    assert list(nav.total_value) == [1000, 1000, 1100]
    assert list(weights.AAA) == [1, 1, 1]
    assert list(linked.AAA) == pytest.approx([0, 0, .1])
    assert list(chain) == pytest.approx([1, 1, 1.1])


def test_split_before_same_day_trade_dividend_and_edit_replay(tmp_path):
    p, _, ledger = setup(tmp_path)
    sale = Trade(EX, "SELL", "AAA", "120", "5", "0")
    proof = preview(p, sale)
    assert float(proof["quantity"]) == 80
    for expected in (True, False):
        assert record_confirmed(p, "a"*32, sale, proof["revision"], proof["result_revision"]) is expected
    (p.market_dir / "platform_dividends.csv").write_text(
        f"code,record_date,ex_date,payment_date,dividend_per_share\nAAA,{EX},{NEXT},{NEXT},0.1\n")
    v = p.mark_to_market(NEXT)
    assert v["total_value"] == 1048 and v["unit_nav"] == 1.048
    assert expected_income(p._load_state(), ledger, parse_date(NEXT)) == 8
    assert [r["event"] for r in csv.DictReader(ledger.open())] == ["INITIAL_CAPITAL", "BUY", "SELL"]
    edit = replace(sale, quantity="100", edit_id=editable(ledger.read_bytes())[-1]["edit_id"])
    proof = preview(p, edit)
    assert record_confirmed(p, "b"*32, edit, proof["revision"], proof["result_revision"])
    s = p._load_state()
    assert s.positions["A"].quantity == 100 and s.positions["A"].cost_basis == 5
    assert s.cash == 510 and p._read_real_nav_rows()[-1]["total_value"] == "1060.00"


def test_late_or_conflicting_split_rejected_without_mutating_history(tmp_path):
    p, _, _ = setup(tmp_path, feed=False)
    p.mark_to_market(EX)
    before = image(p.portfolio_dir)
    split_file(p)
    with pytest.raises(ValueError, match="拆分已跨过"):
        p.plan(NEXT)
    assert image(p.portfolio_dir) == before


def test_conflict_after_booking_and_missing_price_evidence_rejected(tmp_path):
    p, _, _ = setup(tmp_path)
    p.mark_to_market(EX)
    before = image(p.portfolio_dir)
    split_file(p, ratio=3)
    with pytest.raises(ValueError, match="冲突|拆分价格依据不足"):
        p.mark_to_market(NEXT)
    assert image(p.portfolio_dir) == before


def test_fractional_entitlement_does_not_guess_cash_in_lieu(tmp_path):
    p, _, _ = setup(tmp_path, quantity=1)
    # Plausible post-price; nevertheless the fractional disposition is unknowable.
    _write_market_data(p.market_dir, closes={"AAA": {EX: 6.666, NEXT: 6.7}})
    split_file(p, ratio=1.5)
    before = image(p.portfolio_dir)
    with pytest.raises(ValueError, match="零碎份额"):
        p.mark_to_market(EX)
    assert image(p.portfolio_dir) == before


def test_skipped_effective_date_caught_up_before_valuation_without_rewriting_closed_rows(tmp_path):
    p, _, ledger = setup(tmp_path)
    original = p._read_real_nav_rows()[0]
    v = p.mark_to_market(NEXT)
    assert v["total_value"] == 1100 and len(p._load_state().live_accounting["splits"]) == 1
    assert p.backfill_missing_valuations(NEXT) == [EX]
    assert p._read_real_nav_rows()[0] == original
    assert p._read_real_nav_rows()[1]["total_value"] == "1000.00"
    assert len(list(csv.DictReader(ledger.open()))) == 2


def test_no_unexplained_adjustment_when_source_holdings_disagree(tmp_path):
    import json
    p, _, _ = setup(tmp_path)
    state = json.loads(p.state_path.read_text())
    state["positions"]["A"]["quantity"] += 1
    p.state_path.write_text(json.dumps(state))
    before = image(p.portfolio_dir)
    with pytest.raises(ValueError, match="拆分前份额与持仓检查点"):
        p.mark_to_market(EX)
    assert image(p.portfolio_dir) == before


def test_later_broker_reconcile_does_not_reset_converted_basis_to_current_close(tmp_path):
    p, h, _ = setup(tmp_path)
    p.mark_to_market(EX)
    _write_holdings(h, ["AAA,200,"])
    p.reconcile(h, 0, NEXT)
    assert p._load_state().positions["A"].cost_basis == 5
    _write_holdings(h, ["AAA,215,"])
    before = image(p.portfolio_dir)
    with pytest.raises(ValueError, match="券商实际单位成本"):
        p.reconcile(h, 0, NEXT)
    assert image(p.portfolio_dir) == before


def test_mark_across_split_cannot_repair_closed_units_under_the_covers(tmp_path):
    p, _, _ = setup(tmp_path)
    rows = p._read_real_nav_rows()
    rows[0]["units"] = "900.000000"
    with p.real_nav_path.open("w", newline="") as writer:
        csvout = csv.DictWriter(writer, fieldnames=list(rows[0]))
        csvout.writeheader()
        csvout.writerows(rows)
    before = image(p.portfolio_dir)
    with pytest.raises(ValueError, match="不能用新估值改写历史"):
        p.mark_to_market(EX)
    assert image(p.portfolio_dir) == before
