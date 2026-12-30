import json
import os
from dataclasses import replace

import pytest

from src.platform_core.live_manual_trade import preview, record_confirmed
from src.platform_core.live_publication import image
from src.platform_core.live_trade_edit import editable
from test_live_manual_trade import account, BUY, SELL
from test_platform_live import _write_market_data

pytestmark = pytest.mark.skipif(os.name != "posix", reason="发布需要本地 POSIX 文件系统")


def _record(p, trade, uid):
    approved = preview(p, trade)
    assert record_confirmed(p, uid * 32, trade, approved["revision"], approved["result_revision"])


def test_same_day_append_and_history_edit_use_valuation_book_prices(account):
    p = account
    p.amend_flow("2024-01-29", 10000)
    _record(p, BUY, "1")
    assert json.loads(p._read_real_nav_rows()[-1]["valuation_prices"]) == {"AAA": 10, "BBB": 10}
    _write_market_data(p.market_dir, closes={"AAA": {BUY.day: 11}, "BBB": {BUY.day: 8}})
    # The existing row was booked at 10 and its close is frozen for a manual
    # trade append/correction, even when the upstream history changes.
    _record(p, replace(BUY, quantity="20"), "2")
    rows = p._read_real_nav_rows()
    assert rows[-1]["positions_value"] == "1200.00"
    assert json.loads(rows[-1]["valuation_prices"]) == {"AAA": 10, "BBB": 10}
    _record(p, SELL, "3")
    original_snapshots = [row["valuation_prices"] for row in p._read_real_nav_rows()]
    first = editable(image(p.portfolio_dir)["execution_ledger.csv"])[0]
    _record(p, replace(BUY, fee="6", edit_id=first["edit_id"]), "4")
    corrected = p._read_real_nav_rows()
    assert corrected[1]["positions_value"] == "1200.00"
    assert [row["valuation_prices"] for row in corrected] == original_snapshots


def test_manual_append_on_legacy_valuation_does_not_invent_snapshot(account):
    p = account
    p.amend_flow("2024-01-29", 10000)
    p.mark_to_market(BUY.day)
    rows = p._read_real_nav_rows()
    # Simulate faithfully a row created before the feature shipped.
    import pandas as pd
    frame = pd.DataFrame(rows)
    frame.loc[frame.date == BUY.day, ["valuation_prices", "valuation_prices_status"]] = ""
    frame.to_csv(p.real_nav_path, index=False)
    _record(p, BUY, "1")
    assert p._read_real_nav_rows()[-1]["valuation_prices"] == ""
