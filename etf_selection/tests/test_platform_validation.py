from types import SimpleNamespace

import pytest
import yaml

from src.selection import run_platform_validation


@pytest.mark.parametrize("failure_index", [None, 0, 1, 2])
def test_validation_matches_windows_runs_both_sensitivities_and_stops_on_failure(tmp_path, monkeypatch, failure_index):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"backtest": {"start_date": "2020-01-02", "end_date": "2025-06-30"}}))
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        failed = len(calls) - 1 == failure_index
        return SimpleNamespace(returncode=int(failed), stdout="result", stderr="failure" if failed else "")

    monkeypatch.setattr("src.selection.subprocess.run", run)
    baseline = tmp_path / "custom_base.yaml"
    results = run_platform_validation([path], "platform/scripts/run_platform_experiment.py", tmp_path, baseline)
    assert len(results) == (3 if failure_index is None else failure_index + 1)
    assert [row["phase"] for row in results] == ["experiment", "candidate_sensitivity", "baseline_sensitivity"][:len(results)]
    assert calls[0][calls[0].index("--baseline-config") + 1] == str(baseline)
    if len(calls) == 3:
        assert calls[2][calls[2].index("--config") + 1] == str(baseline)
    for command in calls:
        assert command[command.index("--start-date") + 1] == "2020-01-02"
        assert command[command.index("--end-date") + 1] == "2025-06-30"
        assert command[command.index("--slippage-scenario") + 1] == "standard"
        if "run_sensitivity.py" in command[1]:
            assert command[command.index("--calendar-month-step") + 1] == "1"


def test_validation_runs_baseline_sensitivity_once_per_sample_window(tmp_path, monkeypatch):
    paths = []
    for index, start in enumerate(["2020-01-02", "2020-01-02", "2021-01-04"]):
        path = tmp_path / f"candidate_{index}.yaml"
        path.write_text(yaml.safe_dump({"backtest": {"start_date": start, "end_date": "2025-06-30"}}))
        paths.append(path)
    monkeypatch.setattr("src.selection.subprocess.run",
                        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""))

    runs = run_platform_validation(paths, "platform/scripts/run_platform_experiment.py", tmp_path, tmp_path / "base.yaml")

    assert [run["config"] for run in runs if run["phase"] == "baseline_sensitivity"] == [str(paths[0]), str(paths[2])]
    assert [run["config"] for run in runs if run["phase"] == "candidate_sensitivity"] == [str(path) for path in paths]
