from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import run_live_cycle as cli


def _run_cycle(monkeypatch, tmp_path, runner, *flags):
    """跑 CLI 的 cycle，返回（调用顺序, 已发送消息）。"""
    order, sent = [], []
    config = tmp_path / "demo.yaml"
    config.write_text("notify: {}\n", encoding="utf-8")

    class FakePortfolio:
        market_dir = tmp_path

        def __init__(self, *args, **kwargs):
            pass

        def cycle(self, notifier, **kwargs):
            if kwargs.get("do_sync"):
                order.append("market")
                kwargs["after_market_sync"]()
            order.append("cycle")
            if notifier:
                notifier("组合日报 2024-01-31 · 100元", "日报正文")
                notifier("调仓提醒 2024-01-31", "订单")
            return SimpleNamespace(preserved_plan=False, skipped_non_trading=True)

    def fake_run(command, **kwargs):
        order.append("dividends")
        assert "--dividends-only" not in command and kwargs["timeout"] == cli.DIVIDEND_SYNC_TIMEOUT_SECONDS
        return runner(command, **kwargs)

    monkeypatch.setattr(cli, "LivePortfolio", FakePortfolio)
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli, "send_notification", lambda title, text, *a, **k: sent.append(text) or True)
    monkeypatch.setattr(sys, "argv", ["run_live_cycle.py", "cycle", "--config", str(config), *flags])
    assert cli.main() == 0
    return order, sent


def _ok(command, **kwargs):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def _failed(command, **kwargs):
    return SimpleNamespace(returncode=1, stdout="", stderr="upstream unavailable")


def _hung(command, **kwargs):
    raise subprocess.TimeoutExpired(command, kwargs["timeout"])


def test_dividends_are_checked_before_valuation(monkeypatch, tmp_path):
    order, sent = _run_cycle(monkeypatch, tmp_path, _ok, "--sync", "--notify")
    assert order == ["market", "dividends", "cycle"]
    assert sent == ["日报正文", "订单"]


@pytest.mark.parametrize("runner", [_failed, _hung])
def test_failed_or_hung_check_still_sends_digest_with_leading_warning(monkeypatch, tmp_path, runner):
    order, sent = _run_cycle(monkeypatch, tmp_path, runner, "--sync", "--notify")
    assert order == ["market", "dividends", "cycle"]
    assert sent[0].startswith("⚠️ 今日分红及拆分检查未成功") and sent[0].endswith("日报正文")
    assert sent[1] == "订单"


def test_no_dividend_request_without_sync(monkeypatch, tmp_path):
    order, _ = _run_cycle(monkeypatch, tmp_path, _ok)
    assert order == ["cycle"]



def test_contradictory_actions_do_not_emit_valuation_or_order(monkeypatch, tmp_path):
    def conflict(command, **kwargs):
        return SimpleNamespace(returncode=2, stdout="", stderr="历史拆分比例冲突")
    with pytest.raises(ValueError, match="不估值或出票"):
        _run_cycle(monkeypatch, tmp_path, conflict, "--sync", "--notify")
