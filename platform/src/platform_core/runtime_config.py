from __future__ import annotations

import copy
from pathlib import Path
from typing import Any


PLATFORM_ROOT = Path(__file__).resolve().parents[2]


def market_data_dir(config: dict[str, Any]) -> Path:
    data = config.get("data") or {}
    if data.get("market_store_dir"):
        raise ValueError("Specify the market data directory with data.data_dir.")
    return Path(data.get("data_dir") or PLATFORM_ROOT / "data")


def apply_runtime_dates(config: dict[str, Any], start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
    runtime = copy.deepcopy(config)
    if start_date is not None or end_date is not None:
        backtest = runtime.get("backtest") or {}
        runtime["backtest"] = backtest
        if start_date is not None:
            backtest["start_date"] = start_date
        if end_date is not None:
            backtest["end_date"] = end_date
    return runtime
