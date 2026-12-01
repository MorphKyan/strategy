import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml


def _script(name, monkeypatch):
    monkeypatch.chdir(Path.cwd())
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("explicit,expected", [(None, ["default", "stress"]), ("all", ["default", "stress", "dynamic_participation"])])
def test_backtest_cli_defaults_to_user_directed_scenarios(tmp_path, monkeypatch, explicit, expected):
    module = _script("run_platform_backtest", monkeypatch)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"platform": {}, "execution": {}}))
    calls = []
    loads = []
    market = object()

    def load_market(config):
        loads.append(config)
        return market

    class Engine:
        def __init__(self, config, **kwargs):
            assert kwargs["market"] is market
            calls.append(config["execution"]["slippage_scenario"])

        def run(self):
            return SimpleNamespace(output_dir=tmp_path, run_id="test", metrics={})

    monkeypatch.setattr(module, "load_backtest_market", load_market)
    monkeypatch.setattr(module, "PlatformBacktestEngine", Engine)
    arguments = ["run", "--config", str(path)]
    if explicit:
        arguments += ["--slippage-scenario", explicit]
    monkeypatch.setattr(sys, "argv", arguments)
    assert module.main() == 0
    assert calls == expected
    assert len(loads) == 1


def test_experiment_cli_defaults_to_two_scenarios(tmp_path, monkeypatch):
    module = _script("run_platform_experiment", monkeypatch)
    calls = []

    def run(**kwargs):
        calls.append(kwargs["slippage_scenario"])
        assert kwargs["report_root"] == module.ROOT / "results/temporary_backtests/experiments/summaries"
        return SimpleNamespace(report_dir=tmp_path, candidate=SimpleNamespace(output_dir=tmp_path), baseline=None)

    monkeypatch.setattr(module, "run_platform_experiment", run)
    monkeypatch.setattr(sys, "argv", ["run", "--config", str(tmp_path / "config.yaml")])
    assert module.main() == 0
    assert calls == ["default", "stress"]


@pytest.mark.parametrize("spacing_args,expected_days", [
    ([], ("2024-01-02", "2024-03-04", "2024-05-06", "2024-06-28")),
    (["--calendar-month-step", "2"], ("2024-01-02", "2024-05-06")),
    (["--step", "3"], ("2024-01-02", "2024-05-06")),
])
def test_sensitivity_start_dates_and_default_scenarios(tmp_path, monkeypatch, spacing_args, expected_days):
    module = _script("run_sensitivity", monkeypatch)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "data": {"data_dir": str(tmp_path)},
        "assets": [{"asset_id": code, "code": code} for code in "AB"],
        "strategy": {"strategy_name": "monthly_equal_weight"},
    }))
    dates = ["2024-01-02", "2024-01-03", "2024-03-04", "2024-05-06", "2024-06-28", "2024-07-01"]
    pd.DataFrame({"trade_date": dates, "close": 10}).to_csv(tmp_path / "A.csv", index=False)
    pd.DataFrame({"trade_date": [*dates, "2024-02-01"], "close": 10}).to_csv(tmp_path / "B.csv", index=False)
    calls = []
    markets = []
    load_backtest_market = module.load_backtest_market

    def load_market(config):
        assert config["backtest"] == {"start_date": "2024-01-02", "end_date": "2024-06-28"}
        market = load_backtest_market(config)
        markets.append(market)
        return market

    monkeypatch.setattr(module, "load_backtest_market", load_market)
    monkeypatch.setattr(module, "render_sensitivity_charts", lambda *args: None)

    def run(config, *args, **kwargs):
        assert kwargs["market"] is markets[0]
        calls.append((config["execution"]["slippage_scenario"], config["backtest"]["start_date"]))
        return SimpleNamespace(run_id="test", output_dir=tmp_path, metrics={})

    monkeypatch.setattr(module, "run_backtest", run)
    arguments = ["run", "--config", str(path), "--raw-root", str(tmp_path / "raw"),
                 "--start-date", "2024-01-02", "--end-date", "2024-06-28"]
    monkeypatch.setattr(sys, "argv", arguments + spacing_args)
    assert module.main() == 0
    assert len(markets) == 1
    assert calls == [(scenario, day) for scenario in ("default", "stress") for day in expected_days]
    assert len(list((tmp_path / "results/sensitivity/summaries").rglob("manifest.json"))) == 1
    assert not (tmp_path / "reports").exists()


def test_sensitivity_without_common_dates_exits_before_writing_outputs(tmp_path, monkeypatch):
    module = _script("run_sensitivity", monkeypatch)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "data": {"data_dir": str(tmp_path)},
        "assets": [{"asset_id": "A", "code": "A"}],
        "strategy": {"strategy_name": "monthly_equal_weight"},
    }))
    pd.DataFrame({"trade_date": ["2024-01-02"], "close": [10]}).to_csv(tmp_path / "A.csv", index=False)
    monkeypatch.setattr(sys, "argv", ["run", "--config", str(path), "--end-date", "2024-01-01"])

    with pytest.raises(SystemExit) as error:
        module.main()

    assert error.value.code == 2
    assert not (tmp_path / "results").exists()


def test_common_dates_uses_configured_market_data_directory(tmp_path, monkeypatch, capsys):
    module = _script("get_common_date_range", monkeypatch)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    market = tmp_path / "quotes"
    market.mkdir()
    today = date.today().isoformat()
    pd.DataFrame({"trade_date": [today], "close_price": [10]}).to_csv(market / "A.csv", index=False)
    path = tmp_path / "config.yaml"
    path.write_text("data: {data_dir: quotes}\nassets: [{code: A}]\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["range", "--config", str(path)])
    assert module.main() == 0
    assert capsys.readouterr().out.splitlines() == [f"start_date: '{today}'", f"end_date: '{today}'"]


def test_sim_cli_resumes_existing_portfolio_without_resetting_checkpoint(tmp_path, monkeypatch):
    module = _script("run_sim_portfolio", monkeypatch)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"output": {"sim_dir": str(tmp_path / "sims")}}))
    state_path = tmp_path / "sims" / "existing" / "portfolio_state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text("{}")
    calls = []

    def load(*args, **kwargs):
        calls.append("load")
        return SimpleNamespace(advance=lambda asof: SimpleNamespace(
            output_dir=tmp_path, portfolio_id="existing", metrics={"processed_days": 1}))

    monkeypatch.setattr(module.SimPortfolio, "load", load)
    monkeypatch.setattr(module.SimPortfolio, "create_from_checkpoint",
                        lambda *args, **kwargs: pytest.fail("已有组合不应从旧 checkpoint 重新创建"))
    monkeypatch.setattr(sys, "argv", ["run", "--config", str(path), "--portfolio-id", "existing",
                                      "--asof-date", "2024-01-31"])
    assert module.main() == 0
    assert calls == ["load"]
