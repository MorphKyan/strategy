"""Synthetic integration of confirmed inbox requests and the scheduled worker."""
from datetime import datetime

import pytest

from scripts import run_live_scheduler as scheduler
from src.platform_core import live_publication as txn, manual_inbox as inbox
from test_live_manual_trade import BUY, account, preview
from test_platform_live import _with_dividend


def submit(p):
    uid = inbox.draft(p, BUY, preview(p, BUY))
    assert inbox.confirm(p.portfolio_id, uid)["status"] == "pending"
    return uid


@pytest.mark.parametrize("dependency", ["missing bars", "misaligned bars", "missing dividends"])
def test_dependency_at_next_day_trigger(account, tmp_path, monkeypatch, dependency):
    p = account
    monkeypatch.setenv("TM_STRATEGY_WRITE", "1")
    monkeypatch.setenv("TM_STRATEGY_INBOX", str(tmp_path))
    _with_dividend(p, tmp_path)
    uid = submit(p)
    source = tmp_path/"dividends.csv" if dependency == "missing dividends" else p.market_dir/"BBB.csv"
    saved = source.read_bytes()
    if dependency == "misaligned bars":
        source.write_bytes(saved.splitlines(keepends=True)[0] + saved.splitlines(keepends=True)[1])
    else:
        source.unlink()
    original = txn.image(p.portfolio_dir)
    # Start before the next weekday's target; first drain occurs at that target.
    stamps = iter([datetime(2024, 1, 29, 19), datetime(2024, 1, 30, 18, 15)])
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return next(stamps, datetime(2024, 1, 30, 18, 15)).replace(tzinfo=tz)
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler.signal, "signal", lambda *_: None)
    monkeypatch.setattr(inbox, "account", lambda *_: p)
    monkeypatch.setattr(scheduler.sys, "argv", ["scheduler","--config","unused","--portfolio",p.portfolio_id])
    # A regression must fail promptly rather than sleep and retry forever.
    monkeypatch.setattr(scheduler.threading.Event, "wait", lambda *_: pytest.fail("unexpected retry"))
    calls = []
    def run(cmd, *, stop_event, **kwargs):
        calls.append(cmd)
        assert "--sync" in cmd
        assert txn.image(p.portfolio_dir) == original
        row = inbox.confirm(p.portfolio_id, uid)
        assert row["status"] == "rejected" and "重新预览" in row["reason"]
        source.write_bytes(saved)  # stand-in for upstream data recovery
        stop_event.set()
        return 0
    monkeypatch.setattr(scheduler, "execute_with_retries", run)
    assert scheduler.main() == 0 and len(calls) == 1
    inbox.drain(p)
    assert txn.image(p.portfolio_dir) == original
    fresh = submit(p)
    inbox.drain(p)
    inbox.drain(p)
    assert inbox.confirm(p.portfolio_id, fresh)["status"] == "applied"
    assert (p.portfolio_dir/"execution_ledger.csv").read_text().count(",BUY,") == 1


def test_durable_failure_remains_pending_until_recovered(account, tmp_path, monkeypatch):
    p = account
    monkeypatch.setenv("TM_STRATEGY_INBOX", str(tmp_path))
    uid = submit(p)
    with monkeypatch.context() as m:
        def fail(*_):
            raise FileNotFoundError("publication file unavailable")
        m.setattr(txn, "_replace", fail)
        for _ in range(2):
            with pytest.raises(FileNotFoundError):
                inbox.drain(p)
            assert inbox.confirm(p.portfolio_id, uid)["status"] == "pending"
        with pytest.raises(txn.AccountConflict, match="恢复"):
            preview(p, BUY)
    inbox.drain(p)
    inbox.drain(p)
    assert inbox.confirm(p.portfolio_id, uid)["status"] == "applied"
    assert (p.portfolio_dir/"execution_ledger.csv").read_text().count(",BUY,") == 1


def test_recovery_after_next_weekday_target_runs_current_cycle(monkeypatch):
    # A pending journal blocks Monday, then becomes recoverable on Tuesday
    # after its trigger. Never backdate the cycle or skip Tuesday as well.
    monday = datetime(2024, 1, 29, 18, 14)
    tuesday = datetime(2024, 1, 30, 18, 16)
    now = monday
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.replace(tzinfo=tz)
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler.signal, "signal", lambda *_: None)
    monkeypatch.setattr(scheduler.sys, "argv", ["scheduler","--config","unused","--portfolio","synthetic"])
    monkeypatch.setenv("TM_STRATEGY_WRITE", "1")
    monkeypatch.setattr(inbox, "account", lambda *_: object())
    drains, cycles = [], []
    def drain(_):
        drains.append(now)
        if now == monday:
            raise OSError("journal unavailable")
        assert len(drains) == 2
    def wait(_, seconds):
        nonlocal now
        assert seconds == 15 and now == monday
        now = tuesday
        return False
    def run(cmd, *, stop_event, **kwargs):
        cycles.append(cmd)
        stop_event.set()
        return 0
    monkeypatch.setattr(inbox, "drain", drain)
    monkeypatch.setattr(scheduler.threading.Event, "wait", wait)
    monkeypatch.setattr(scheduler, "execute_with_retries", run)
    assert scheduler.main() == 0
    assert len(cycles) == 1 and "--asof-date" not in cycles[0] and "--sync" in cycles[0]
