from __future__ import annotations

import json
import math
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from src.platform_core.metrics import build_platform_metrics
from src.platform_core.runtime_config import PLATFORM_ROOT
from src.platform_core.slippage import SLIPPAGE_SCENARIOS
from src.platform_core.storage import committed_sim_run_files
from src.platform_core.sync_universe import discover_fixed_configs


@dataclass(frozen=True)
class ConfigRecord:
    relative_path: str
    run_name: str
    strategy_name: str
    assets: tuple[dict[str, Any], ...]
    params: dict[str, Any]
    payload: dict[str, Any]


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    path: Path
    generated_at: str
    start_date: str
    end_date: str
    metrics: dict[str, Any]
    manifest: dict[str, Any]


def filter_runs(runs: list[RunRecord], query: str) -> list[RunRecord]:
    """Filter runs with case-insensitive AND matching across useful metadata."""
    terms = query.casefold().split()
    if not terms:
        return runs
    matched: list[RunRecord] = []
    for run in runs:
        strategy = run.manifest.get("strategy") or {}
        haystack = " ".join(
            str(value)
            for value in (
                run.run_id,
                run.start_date,
                run.end_date,
                run.path,
                run.manifest.get("slippage_scenario", ""),
                strategy.get("strategy_name", "") if isinstance(strategy, dict) else strategy,
            )
        ).casefold()
        if all(term in haystack for term in terms):
            matched.append(run)
    return matched


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def discover_configs(root: Path | None = None) -> list[ConfigRecord]:
    root = (root or PLATFORM_ROOT).resolve()
    config_dir = root / "configs"
    records: list[ConfigRecord] = []
    for path in discover_fixed_configs(config_dir):
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            continue
        if not isinstance(payload, dict):
            continue
        strategy = payload.get("strategy") or {}
        platform = payload.get("platform") or {}
        assets = payload.get("assets") or []
        if not isinstance(strategy, dict) or not isinstance(platform, dict):
            continue
        params = strategy.get("params") or {}
        if not isinstance(params, dict) or not isinstance(assets, list) or not all(isinstance(asset, dict) for asset in assets):
            continue
        records.append(
            ConfigRecord(
                relative_path=path.relative_to(root).as_posix(),
                run_name=str(platform.get("run_name") or path.stem),
                strategy_name=str(strategy.get("strategy_name") or "未指定"),
                assets=tuple({**asset, "code": str(asset["code"])} if "code" in asset else asset for asset in assets),
                params=params,
                payload=payload,
            )
        )
    return records


NON_BACKTEST_DIRS = {"sensitivity", "sensitivity_raw", "backtest_cache", "sim_portfolios", "live_portfolios"}


def discover_runs(root: Path | None = None, include_temporary: bool = False) -> list[RunRecord]:
    root = (root or PLATFORM_ROOT).resolve()
    records: list[RunRecord] = []
    result_roots = [root / "results" / "backtests"]
    if include_temporary:
        result_roots.append(root / "results" / "temporary_backtests")

    for results_dir in result_roots:
        if not results_dir.exists():
            continue
        for record in _discover_runs_in_root(results_dir):
            provenance = record.manifest.get("artifact_provenance")
            fixed = isinstance(provenance, dict) and provenance.get("classification") == "fixed_full_history"
            if include_temporary or fixed:
                records.append(record)

    return sorted(records, key=lambda item: (item.generated_at, item.run_id), reverse=True)


def _discover_runs_in_root(results_dir: Path) -> Iterator[RunRecord]:
    for dirpath, dirnames, filenames in os.walk(results_dir):
        dirnames[:] = [name for name in dirnames if name not in NON_BACKTEST_DIRS]
        if "manifest.json" not in filenames or "nav.csv" not in filenames:
            continue
        run_dir = Path(dirpath)
        manifest = _read_json_mapping(run_dir / "manifest.json")
        if manifest is None:
            continue
        metrics = _read_cached_metrics(run_dir)
        if metrics is None:
            embedded = manifest.get("metrics")
            metrics = embedded if isinstance(embedded, dict) else {}
        yield RunRecord(
            run_id=str(manifest.get("run_id") or run_dir.name),
            path=run_dir,
            generated_at=str(manifest.get("generated_at") or ""),
            start_date=str(metrics.get("start_date") or ""),
            end_date=str(metrics.get("end_date") or ""),
            metrics=metrics,
            manifest=manifest,
        )


def _read_cached_metrics(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "metrics.json"
    try:
        if path.stat().st_mtime_ns < (run_dir / "manifest.json").stat().st_mtime_ns:
            return None
    except OSError:
        return None
    return _read_json_mapping(path)


def read_run_metrics(run_dir: Path) -> dict[str, Any]:
    """Derive dashboard metrics from the economically active NAV window."""
    effective_start = effective_nav_start_date(run_dir)
    if effective_start is not None:
        return build_platform_metrics(run_dir, start_date=effective_start)

    metrics = _read_cached_metrics(run_dir)
    return metrics if metrics is not None else build_platform_metrics(run_dir)


def effective_nav_start_date(run_dir: Path, nav: pd.DataFrame | None = None) -> pd.Timestamp | None:
    """Return the baseline NAV date immediately before the first invested day.

    Modern artifacts use the first trade date.  Legacy runs without trades.csv
    fall back to the first NAV change.  Keeping the preceding NAV observation
    preserves the first invested day's return while removing long cash-only
    prefixes from charts and annualized dashboard metrics.
    """
    if nav is None:
        try:
            nav = pd.read_csv(run_dir / "nav.csv", usecols=["date", "net_value"])
        except (OSError, ValueError):
            return None
    if nav.empty or not {"date", "net_value"} <= set(nav):
        return None
    nav = pd.DataFrame({
        "date": pd.to_datetime(nav["date"], errors="coerce"),
        "net_value": pd.to_numeric(nav["net_value"], errors="coerce"),
    }).dropna().sort_values("date")
    if len(nav) < 2:
        return None

    try:
        trades = pd.read_csv(run_dir / "trades.csv", usecols=["date"])
        active_date = pd.to_datetime(trades["date"], errors="coerce").min()
    except (OSError, ValueError):
        active_date = pd.NaT

    if pd.isna(active_date):
        initial_value = float(nav["net_value"].iloc[0])
        changed = nav.loc[~nav["net_value"].sub(initial_value).abs().le(1e-12), "date"]
        if changed.empty:
            return None
        active_date = pd.Timestamp(changed.iloc[0])

    prior = nav.loc[nav["date"] < active_date, "date"]
    return pd.Timestamp(prior.iloc[-1] if not prior.empty else active_date)


def read_run_table(run_dir: Path, name: str) -> pd.DataFrame:
    """Read a single artifact table so inactive dashboard sections do no I/O."""
    if name not in {"nav", "positions", "orders", "skipped_orders", "trades"}:
        raise ValueError(f"Unsupported run table: {name}")
    path = run_dir / f"{name}.csv"
    try:
        frame = pd.read_csv(path) if path.exists() and path.stat().st_size else pd.DataFrame()
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
        return pd.DataFrame()
    if not frame.empty and "date" in frame:
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        if name == "nav":
            frame = frame.dropna(subset=["date"]).sort_values("date")
            effective_start = effective_nav_start_date(run_dir, frame)
            if effective_start is not None:
                frame = frame[frame["date"] >= effective_start].copy()
            if "net_value" in frame:
                frame["drawdown"] = frame["net_value"] / frame["net_value"].cummax() - 1.0
    return frame


def latest_positions(positions: pd.DataFrame) -> pd.DataFrame:
    if positions.empty or "date" not in positions:
        return pd.DataFrame()
    latest_date = positions["date"].max()
    columns = [
        column
        for column in ("asset_id", "quantity", "price", "market_value", "weight", "cost_basis")
        if column in positions
    ]
    return positions.loc[positions["date"] == latest_date, columns].sort_values(
        "weight" if "weight" in columns else columns[0], ascending=False
    )


def discover_market_symbols(root: Path | None = None) -> list[str]:
    """Return symbols backed by a canonical OHLCV csv, excluding factor files."""
    data_dir = (root or PLATFORM_ROOT).resolve() / "data"
    if not data_dir.exists():
        return []
    return sorted(
        path.stem for path in data_dir.glob("*.csv")
        if path.stem.isdigit() and not path.name.endswith("_hfq_factor.csv")
    )


def read_market_history(root: Path, symbol: str) -> pd.DataFrame:
    """Read one local market series with only chart-relevant columns."""
    if not symbol.isdigit():
        raise ValueError("Invalid market symbol")
    path = root.resolve() / "data" / f"{symbol}.csv"
    if not path.exists():
        return pd.DataFrame()
    wanted = ["trade_date", "open", "high", "low", "close", "volume", "amount", "adjust_factor"]
    try:
        frame = pd.read_csv(path, usecols=lambda column: column in wanted)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
        return pd.DataFrame()
    if "trade_date" not in frame or "close" not in frame:
        return pd.DataFrame()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
    for column in set(wanted) & set(frame.columns) - {"trade_date"}:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.dropna(subset=["trade_date", "close"]).sort_values("trade_date")


def market_history_for_window(
    history: pd.DataFrame,
    start_date: str | None,
    end_date: str | None,
) -> pd.DataFrame:
    """Return market rows inside the inclusive backtest window."""
    if history.empty or "trade_date" not in history:
        return history.copy()
    dates = pd.to_datetime(history["trade_date"], errors="coerce")
    mask = dates.notna()
    start = pd.to_datetime(start_date, errors="coerce")
    end = pd.to_datetime(end_date, errors="coerce")
    if not pd.isna(start):
        mask &= dates >= start
    if not pd.isna(end):
        mask &= dates <= end
    return history.loc[mask].copy()


def read_corporate_actions(root: Path, symbol: str) -> dict[str, pd.DataFrame]:
    """Read dividends and split/transfer records for a symbol."""
    result: dict[str, pd.DataFrame] = {}
    for key, filename, date_column in (
        ("dividends", "platform_dividends.csv", "ex_date"),
        ("splits", "platform_splits.csv", "split_date"),
    ):
        path = root.resolve() / "data" / filename
        try:
            frame = pd.read_csv(path, dtype={"code": str}) if path.exists() else pd.DataFrame()
        except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
            frame = pd.DataFrame()
        if not frame.empty and "code" in frame:
            frame = frame[frame["code"].str.zfill(6) == symbol.zfill(6)].copy()
            if date_column in frame:
                frame[date_column] = pd.to_datetime(frame[date_column], errors="coerce")
                frame = frame.sort_values(date_column)
        result[key] = frame
    return result


def infer_slippage_scenario(run_id: str, metrics: dict[str, Any]) -> str:
    """Infer scenario without silently treating legacy unknown runs as default."""
    explicit = str(metrics.get("slippage_scenario") or "").lower()
    if explicit in SLIPPAGE_SCENARIOS:
        return explicit
    lowered = run_id.lower()
    for scenario in ("dynamic_participation", "stress", "default"):
        if scenario in lowered:
            return scenario
    return "unknown"


# ---------------------------------------------------------------- 组合页（蓝图 B3/B4）
# sim/live 组合目录只有文件、没有元数据库（A1 有意未接 SQLite），读取层全部
# 基于文件契约：portfolio_state.json / real_nav.csv / runs/*/nav.csv / tickets/。


@dataclass(frozen=True)
class PortfolioRecord:
    portfolio_id: str
    kind: str  # "sim" | "live"
    path: Path
    state: dict[str, Any]


def read_portfolio_state(portfolio_dir: Path) -> dict[str, Any]:
    return _read_json_mapping(portfolio_dir / "portfolio_state.json") or {}


def discover_portfolios(root: Path | None = None) -> list[PortfolioRecord]:
    """扫描 results/{live,sim}_portfolios/ 下有状态文件的组合，live 在前。"""
    root = (root or PLATFORM_ROOT).resolve()
    records: list[PortfolioRecord] = []
    for kind, dirname in (("live", "live_portfolios"), ("sim", "sim_portfolios")):
        base = root / "results" / dirname
        if not base.exists():
            continue
        for portfolio_dir in sorted(path for path in base.iterdir() if path.is_dir()):
            state = read_portfolio_state(portfolio_dir)
            if state:
                records.append(PortfolioRecord(portfolio_dir.name, kind, portfolio_dir, state))
    return records


def _read_sim_history(portfolio_dir: Path, name: str, state: dict[str, Any] | None) -> pd.DataFrame:
    if state is None:
        state = read_portfolio_state(portfolio_dir)
    parts = []
    for path in committed_sim_run_files(portfolio_dir, f"{name}.csv", state):
        try:
            parts.append(pd.read_csv(path))
        except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
            continue
    if not parts:
        return pd.DataFrame()
    frame = pd.concat(parts, ignore_index=True)
    if state and "date" in frame:
        frame = frame.loc[frame["date"].astype(str) <= (state.get("last_date") or "")]
    return frame


def read_portfolio_nav(portfolio_dir: Path, kind: str, *, state: dict[str, Any] | None = None) -> pd.DataFrame:
    """组合净值序列，统一为 date/net_value 列（蓝图 9.2：sim 历史产物用
    total_value 列，勿改产物，读取层归一）。

    live 读 real_nav.csv（reconcile/每日估值追加的真实净值台账）；
    sim 拼接 runs/*/nav.csv 的增量段——advance() 每次只写新处理的日期段，
    全史 = 各段并集；同日重复时保留时间戳更新的一段。
    """
    if kind == "live":
        try:
            frame = pd.read_csv(portfolio_dir / "real_nav.csv")
        except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
            return pd.DataFrame()
    else:
        frame = _read_sim_history(portfolio_dir, "nav", state)
    if "date" not in frame or "total_value" not in frame:
        return pd.DataFrame()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["total_value"] = pd.to_numeric(frame["total_value"], errors="coerce")
    # 收益口径优先用单位净值（份额化后申赎不污染收益率；旧档案无此列回退总值）
    if "unit_nav" in frame:
        frame["net_value"] = pd.to_numeric(frame["unit_nav"], errors="coerce")
    else:
        frame["net_value"] = frame["total_value"]
    valid = frame["date"].notna() & frame["net_value"].map(lambda value: math.isfinite(value) and value > 0)
    invalid_count = int((~valid).sum())
    frame = frame[valid]
    # 稳定排序保持段内先后，同日保留最后（=最新一次 advance）的估值
    frame = frame.sort_values("date", kind="stable").drop_duplicates("date", keep="last")
    columns = [
        column
        for column in ("date", "net_value", "total_value", "cash", "positions_value", "external_flow", "pending_intent_count")
        if column in frame
    ]
    result = frame[columns].reset_index(drop=True)
    if invalid_count:
        result.attrs["quality_note"] = f"已略过 {invalid_count} 行无效日期或净值；单位净值缺失时不会改用账户金额计算收益，请核对台账。"
    return result


def latest_ticket(portfolio_dir: Path) -> dict[str, Any] | None:
    """最近一张下单票：txt 正文必有（含"无操作"日），csv 明细仅调仓日存在。"""
    tickets_dir = portfolio_dir / "tickets"
    if not tickets_dir.exists():
        return None
    txt_paths = sorted(tickets_dir.glob("ticket_*.txt"))
    if not txt_paths:
        return None
    txt_path = txt_paths[-1]
    try:
        text = txt_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    csv_path = txt_path.with_suffix(".csv")
    orders = pd.DataFrame()
    if csv_path.exists():
        try:
            orders = pd.read_csv(csv_path, dtype={"code": str})
        except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
            orders = pd.DataFrame()
    return {"date": txt_path.stem.removeprefix("ticket_"), "text": text, "orders": orders}


def read_live_executions(portfolio_dir: Path) -> pd.DataFrame:
    columns = ["date", "code", "event", "quantity", "price", "gross_amount", "fee"]
    try:
        ledger = pd.read_csv(portfolio_dir / "execution_ledger.csv", dtype={"code": str}, usecols=columns)
    except (FileNotFoundError, pd.errors.EmptyDataError):
        return pd.DataFrame(columns=columns)
    quantity = pd.to_numeric(ledger["quantity"], errors="coerce")
    executed = ledger["event"].isin(["BUY", "SELL"]) & quantity.between(0, float("inf"), inclusive="neither")
    return ledger.loc[executed, columns].sort_values("date", ascending=False, kind="stable", ignore_index=True)


def read_sim_run_table(portfolio_dir: Path, name: str, *, state: dict[str, Any] | None = None) -> pd.DataFrame:
    """拼接 sim 组合 runs/*/{name}.csv 增量段（同 read_portfolio_nav 的口径）。

    同日重跑 advance 会产生重复行，按整行去重。
    """
    if name not in {"trades", "suggested_orders"}:
        raise ValueError(f"Unsupported sim run table: {name}")
    frame = _read_sim_history(portfolio_dir, name, state).drop_duplicates()
    if "date" in frame:
        frame = frame.sort_values("date", ascending=False)
    return frame.reset_index(drop=True)
