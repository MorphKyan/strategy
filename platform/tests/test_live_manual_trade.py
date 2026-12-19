import csv
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from src.platform_core import live_publication as txn
from src.platform_core.live_manual_trade import Trade, preview, record_confirmed
from test_platform_live import _make_portfolio, _write_holdings


@pytest.fixture
def account(tmp_path):
    p = _make_portfolio(tmp_path)
    p.reconcile(_write_holdings(tmp_path / "h.csv", []), cash=10000, asof_date="2024-01-29")
    (p.portfolio_dir / "execution_ledger.csv").write_text(
        "date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n"
        "2024-01-29,INITIAL_CAPITAL,,0,0,0,0,10000,10000\n")
    return p


BUY = Trade("2024-01-30", "BUY", "AAA", "100", "10.125", "5")
SELL = Trade("2024-01-31", "SELL", "AAA", "10", "11.1175", "1.25")
ID = "1" * 32
pytestmark = pytest.mark.skipif(os.name != "posix", reason="发布需要本地 POSIX 文件系统")


def apply(p, trade, approved, uid=ID):
    return record_confirmed(p, uid, trade, approved["revision"], approved["result_revision"])


def test_buy_sell_and_receipts(account):
    p = account
    before = txn.image(p.portfolio_dir)
    buy = preview(p, BUY)
    assert txn.image(p.portfolio_dir) == before
    assert buy["cash_delta"] == "-1017.50" and buy["cash"] == "8982.50"
    assert apply(p, BUY, buy)
    assert not apply(p, BUY, buy)
    with pytest.raises(txn.AccountConflict):
        apply(p, replace(BUY, fee="6"), buy)
    state = p._load_state()
    assert state.positions["A"].cost_basis == pytest.approx(10.175)
    assert state.positions["A"].quantity == 100
    sell = preview(p, SELL)
    assert sell["cash_delta"] == "109.93"
    assert apply(p, SELL, sell, "2"*32)
    assert not apply(p, BUY, buy)
    state = p._load_state()
    assert state.positions["A"].quantity == 90 and state.cash == 9092.43
    nav = p._read_real_nav_rows()[-1]
    assert nav["total_value"] == "9992.43" and nav["external_flow"] == "0.00"
    assert nav["units"] == "10000.000000" and nav["unit_nav"] == "0.99924300"
    with (p.portfolio_dir / "execution_ledger.csv").open() as fh:
        rows = list(csv.DictReader(fh))
    assert [r["event"] for r in rows] == ["INITIAL_CAPITAL","BUY","SELL"]
    assert rows[-1]["gross_amount"] == "111.18"


@pytest.mark.parametrize("completed", [0, 1, 2, 3])
def test_after_process_death_repair_before_next_live_writer(account, completed):
    p = account
    approved = preview(p, BUY)
    # Real process exit, not an exception: exercises kernel lock cleanup.
    child = os.fork()
    if child == 0:
        count = 0
        original = txn._replace
        def stop(path, data):
            nonlocal count
            if count == completed:
                os._exit(71)
            original(path, data)
            count += 1
            if count == completed:
                os._exit(71)
        txn._replace = stop
        try:
            apply(p, BUY, approved)
        finally:
            os._exit(72)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 71
    with pytest.raises(txn.AccountConflict, match="尚待恢复"):
        preview(p, BUY)
    p.mark_to_market(BUY.day)
    assert not apply(p, BUY, approved)
    assert p._load_state().cash == 8982.50
    assert (p.portfolio_dir / "execution_ledger.csv").read_text().count(",BUY,") == 1


def test_queued_stale_and_unknown_external_version(account, monkeypatch):
    p = account
    approved = preview(p, BUY)
    p.state_path.write_bytes(p.state_path.read_bytes() + b"\n")
    with pytest.raises(txn.AccountConflict, match="重新预览"):
        apply(p, BUY, approved)
    approved = preview(p, BUY)
    with monkeypatch.context() as m:
        def fail(path, data):
            raise OSError("simulated disk failure")
        m.setattr(txn, "_replace", fail)
        with pytest.raises(OSError):
            apply(p, BUY, approved)
    p.real_nav_path.write_bytes(p.real_nav_path.read_bytes()+b"\n")
    before = txn.image(p.portfolio_dir)
    with pytest.raises(txn.AccountConflict, match="外部更改"):
        p.plan(BUY.day)
    assert txn.image(p.portfolio_dir) == before


def test_two_writers_and_stale_preview(account):
    p = account
    started, finished = Event(), Event()
    def concurrent_writer():
        started.set()
        p.mark_to_market(BUY.day)
        finished.set()
    approved = preview(p, BUY)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with txn.writer(p.portfolio_dir):
            job = executor.submit(concurrent_writer)
            assert started.wait(2)
            assert not finished.wait(.1)
        job.result(5)
    with pytest.raises(txn.AccountConflict):
        apply(p, BUY, approved)


@pytest.mark.parametrize("changed", [dict(event="TRANSFER"), dict(quantity="0.1"),
    dict(day="2024-01-29"), dict(code="XXX"), dict(price="NaN"),
    dict(quantity="10000"), dict(event="SELL"), dict(fee="-1")])
def test_invalid_never_writes(account, changed):
    before = txn.image(account.portfolio_dir)
    with pytest.raises(ValueError):
        preview(account, replace(BUY, **changed))
    assert txn.image(account.portfolio_dir) == before


def test_rejects_prepared_price_revision_and_issued_plan(account):
    p = account
    approved = preview(p, BUY)
    # Change only the execution day's official close, keeping the base ledger intact.
    from test_platform_live import _write_market_data
    _write_market_data(p.market_dir, closes={"AAA": {BUY.day: 11}})
    before = txn.image(p.portfolio_dir)
    with pytest.raises(txn.AccountConflict, match="核算结果"):
        apply(p, BUY, approved)
    assert txn.image(p.portfolio_dir) == before
    p.plan(BUY.day)
    with pytest.raises(txn.AccountConflict, match="未对齐估值"):
        preview(p, BUY)


@pytest.mark.parametrize(("suffix", "runtime"), [
    ("txt", {}), ("csv", {"_live_strategy_runtime": {"plan_date": "2024-01-29"}}),
])
def test_legacy_ticket_freezes_same_day_retry(account, monkeypatch, suffix, runtime):
    from src.platform_core.storage import write_json
    p = account
    state = p._load_state()
    state.strategy_state.update(runtime)
    write_json(p.state_path, state.to_dict())
    p.tickets_dir.mkdir()
    old = p.tickets_dir / f"ticket_{BUY.day}.{suffix}"
    old.write_bytes(b"legacy advice\n")
    assert apply(p, BUY, preview(p, BUY))
    assert p._load_state().cash == 8982.50
    with monkeypatch.context() as m:
        m.setattr(p, "plan", lambda *a: pytest.fail("same-day strategy rerun"))
        retry = p.cycle(BUY.day, do_sync=False, notifier=lambda *a: pytest.fail("duplicate notification"))
    assert retry.preserved_plan and not retry.notified
    assert list(p.tickets_dir.iterdir()) == [old] and old.read_bytes() == b"legacy advice\n"
    with pytest.raises(ValueError, match="冻结"):
        p.plan(BUY.day)


def test_ticket_appearing_after_preview_requires_new_approval(account):
    p = account
    approved = preview(p, BUY)
    before = txn.image(p.portfolio_dir)
    p.tickets_dir.mkdir()
    (p.tickets_dir / f"ticket_{BUY.day}.txt").touch()
    with pytest.raises(txn.AccountConflict, match="核算结果"):
        apply(p, BUY, approved)
    assert txn.image(p.portfolio_dir) == before


def test_dashboard_cannot_read_mixed_publication(tmp_path, monkeypatch):
    from src.platform_dashboard import api
    # Test the reader used by the overview/list endpoints on the actual layout.
    from test_platform_live import _live_config, _write_market_data
    from src.platform_core.live import LivePortfolio
    market = tmp_path / "market"
    _write_market_data(market)
    p = LivePortfolio("synthetic", _live_config(market), tmp_path/"results"/"live_portfolios")
    p.reconcile(_write_holdings(tmp_path/"holdings.csv", []), 10000, "2024-01-29")
    (p.portfolio_dir/"execution_ledger.csv").write_text(
        "date,event,code,quantity,price,gross_amount,fee,cash_delta,external_flow\n"
        "2024-01-29,INITIAL_CAPITAL,,0,0,0,0,10000,10000\n")
    monkeypatch.setattr(api, "ROOT", tmp_path)
    approved = preview(p, BUY)
    partial, proceed = Event(), Event()
    original = txn._replace
    def paused(path, data):
        original(path, data)
        if path == p.state_path:
            partial.set()
            assert proceed.wait(5)
    monkeypatch.setattr(txn, "_replace", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writing = pool.submit(apply, p, BUY, approved)
        assert partial.wait(5)
        reading = pool.submit(api.portfolio_choices, True)
        with pytest.raises(api.HTTPException) as busy:
            reading.result(2)
        assert busy.value.status_code == 503
        proceed.set()
        assert writing.result(5)
        assert api.portfolio_choices(True)[0]["totalValue"] == 9982.50
    # Independent report/dashboard take no part in repair if the worker dies.
    sell = preview(p, SELL)
    def stop(path, data):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(txn, "_replace", stop)
    with pytest.raises(OSError):
        apply(p, SELL, sell, "2"*32)
    with pytest.raises(api.HTTPException) as error:
        api.portfolio_choices(summary=True)
    assert error.value.status_code == 503
    from src.platform_core.attribution import load_real_nav
    with pytest.raises(txn.AccountConflict):
        load_real_nav(p.portfolio_dir)
