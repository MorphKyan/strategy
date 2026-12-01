# -*- coding: utf-8 -*-
"""
Public Tool: Sync Index, Futures & Fundamental PIT Macro Datasets for Quant Platform.

Usage:
    python platform/scripts/sync_index_benchmark_data.py [--config CONFIG_PATH] [--start-date YYYYMMDD] [--end-date YYYYMMDD]
    python platform/scripts/sync_index_benchmark_data.py --index CBA21801

Supported Data Types:
1. Stock Indices (e.g., 000300.SH, 000015.SH) via akshare stock_zh_index_daily
2. Bond Indices (e.g., CBA21801.CS) via local or bond index interface
3. Commodity Futures Main Contracts (e.g., M0.DCE, TA0.CZCE) via akshare futures_main_sina
4. ChinaBond Treasury YTM Point-in-Time Data via akshare bond_zh_us_rate
"""

from __future__ import annotations
import argparse
import sys
from math import isfinite
from pathlib import Path
import pandas as pd
import requests
import yaml

# Ensure project root is in sys.path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PLATFORM_ROOT = ROOT / "platform"
if str(PLATFORM_ROOT) not in sys.path:
    sys.path.insert(0, str(PLATFORM_ROOT))

import akshare as ak
from src.platform_core.data_store import MARKET_COLUMNS, merge_observations, normalize_market_frame, write_csv_stable

DATA_DIR = ROOT / "platform" / "data"
FUNDAMENTAL_DIR = DATA_DIR / "fundamental_macro"

CHINABOND_INDEX_ENDPOINT = (
    "https://yield.chinabond.com.cn/cbweb-mn/indices/singleIndexQueryResult"
)
CHINABOND_INDEX_IDS = {
    # 中债-30年期国债财富（总值）指数
    "CBA21801": "8a8b2cef77b239980177b485d20a6379",
}
STOCK_INDEX_CODES = ("000300", "000015")

def parse_args():
    parser = argparse.ArgumentParser(
        description="Sync Index, Futures, and Fundamental PIT Macro datasets into platform/data/."
    )
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument(
        "--config",
        type=str,
        default="platform/configs/index_benchmark/index_es_120d_hist_100k.yaml",
        help="Path to reusable platform config file.",
    )
    targets.add_argument("--index", choices=[*STOCK_INDEX_CODES, *CHINABOND_INDEX_IDS], help="Sync a single index.")
    parser.add_argument(
        "--start-date",
        type=str,
        help="Start date YYYYMMDD. Defaults to 20130101 for --config and full history for --index.",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="End date YYYYMMDD for data sync (defaults to latest available).",
    )
    parser.add_argument(
        "--sync-pit-bonds",
        action=argparse.BooleanOptionalAction,
        help="Sync ChinaBond 30Y/10Y Treasury YTM. Enabled by default for --config.",
    )
    return parser.parse_args()

def filter_date_bounds(df: pd.DataFrame, date_col: str, start_date: str | None, end_date: str | None) -> pd.DataFrame:
    """Filter DataFrame by start_date and end_date string bounds (YYYY-MM-DD or YYYYMMDD)."""
    filtered = df.copy()
    if start_date:
        s_dt = pd.to_datetime(start_date).strftime("%Y-%m-%d")
        filtered = filtered.loc[filtered[date_col] >= s_dt]
    if end_date:
        e_dt = pd.to_datetime(end_date).strftime("%Y-%m-%d")
        filtered = filtered.loc[filtered[date_col] <= e_dt]
    return filtered


def fetch_chinabond_index(code: str) -> pd.DataFrame:
    """Fetch a supported ChinaBond wealth index from the official endpoint."""
    index_id = CHINABOND_INDEX_IDS.get(code)
    if index_id is None:
        raise ValueError(f"Unsupported ChinaBond index code: {code}")

    params = {
        "indexid": index_id,
        "qxlxt": "00",
        "zslxt": "CFZS",
        "ltcslx": "",
        "zslxt1": "",
        "lx": "1",
        "locale": "",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "X-Requested-With": "XMLHttpRequest",
    }
    session = requests.Session()
    # Keep the official source independent of machine-level proxy settings.
    session.trust_env = False
    response = session.post(
        CHINABOND_INDEX_ENDPOINT,
        params=params,
        headers=headers,
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    raw_values = payload.get("CFZS_00")
    if not isinstance(raw_values, dict) or not raw_values:
        raise ValueError(f"ChinaBond returned no CFZS_00 values for {code}.")

    frame = pd.DataFrame(
        {
            "timestamp_ms": list(raw_values.keys()),
            "close": list(raw_values.values()),
        }
    )
    timestamps = pd.to_numeric(frame.pop("timestamp_ms"), errors="coerce")
    frame["trade_date"] = (
        pd.to_datetime(timestamps, unit="ms", utc=True, errors="coerce")
        .dt.tz_convert("Asia/Shanghai")
        .dt.strftime("%Y-%m-%d")
    )
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    if frame[["trade_date", "close"]].isna().any().any() or frame["trade_date"].duplicated().any():
        raise ValueError(f"ChinaBond returned missing, invalid or duplicate observations for {code}.")

    return normalize_market_frame(frame, "chinabond_official")[0].reset_index(drop=True)



def merge_chinabond_history(
    out_path: Path,
    fetched: pd.DataFrame,
    start_date: str | None,
    end_date: str | None,
) -> pd.DataFrame:
    """Apply requested bounds without deleting existing history outside them."""
    bounded = filter_date_bounds(fetched, "trade_date", start_date, end_date)
    if bounded.empty:
        raise ValueError("No ChinaBond observations remain after date filtering.")
    if not out_path.exists():
        return bounded

    existing = pd.read_csv(out_path)
    if "trade_date" not in existing.columns:
        raise ValueError(f"Existing ChinaBond file has no trade_date column: {out_path}")
    existing["trade_date"] = pd.to_datetime(
        existing["trade_date"], errors="coerce"
    ).dt.strftime("%Y-%m-%d")
    if existing["trade_date"].isna().any() or existing["trade_date"].duplicated().any():
        raise ValueError("Existing ChinaBond file has missing or duplicate dates; history was preserved.")
    if pd.to_datetime(fetched["trade_date"]).max() < pd.to_datetime(existing["trade_date"]).max():
        raise RuntimeError("Refusing an older ChinaBond snapshot; existing history was preserved.")
    missing_columns = [column for column in MARKET_COLUMNS if column not in existing.columns]
    if missing_columns:
        raise ValueError(
            f"Existing ChinaBond file violates the market-data contract; missing={missing_columns}."
        )
    lower = pd.to_datetime(start_date).strftime("%Y-%m-%d") if start_date else bounded["trade_date"].min()
    upper = pd.to_datetime(end_date).strftime("%Y-%m-%d") if end_date else bounded["trade_date"].max()
    # The official snapshot is authoritative inside the requested interval.
    # Keeping obsolete dates from an older snapshot would create artificial
    # zero/one-day returns after methodology or calendar corrections.
    existing_outside = existing.loc[
        (existing["trade_date"] < lower) | (existing["trade_date"] > upper),
        MARKET_COLUMNS,
    ]
    merged = pd.concat([existing_outside, bounded], ignore_index=True)
    merged = merged.drop_duplicates("trade_date", keep="last").sort_values("trade_date")
    return merged.reset_index(drop=True)

def sync_index_data(symbol: str, start_date: str | None = None, end_date: str | None = None) -> bool:
    """Sync stock/bond index daily close prices."""
    code = symbol.split(":")[-1].split(".")[0]
    out_path = DATA_DIR / f"{code}.csv"
    print(f"[{code}] Syncing index daily series...")

    try:
        if code in STOCK_INDEX_CODES:
            df = ak.stock_zh_index_daily(symbol=f"sh{code}")
            normalized, _ = normalize_market_frame(df, "sina_index")
            bounded = filter_date_bounds(normalized, "trade_date", start_date, end_date)
            out_df = merge_observations(out_path, bounded)
        elif code in CHINABOND_INDEX_IDS:
            fetched = fetch_chinabond_index(code)
            out_df = merge_chinabond_history(out_path, fetched, start_date, end_date)
        else:
            raise ValueError(f"Unsupported index code: {code}")
        written = write_csv_stable(out_path, out_df, key_column="trade_date")
        action = "Saved" if written else "Unchanged"
        print(
            f"   SUCCESS: {action} {out_path.name} "
            f"({len(out_df)} rows, {out_df.iloc[0]['trade_date']} ~ {out_df.iloc[-1]['trade_date']})"
        )
        return True
    except Exception as e:
        print(f"   ERROR syncing index {code}: {e}")
    return False

def sync_futures_main_data(symbol: str, start_date: str | None = None, end_date: str | None = None) -> bool:
    """Sync futures main continuous contract close prices."""
    code = symbol.split(":")[-1].split(".")[0]
    out_path = DATA_DIR / f"{code}.csv"
    print(f"[{code}] Syncing futures main continuous series...")

    try:
        df = ak.futures_main_sina(symbol=code)
        normalized, _ = normalize_market_frame(df, "sina_futures")
        bounded = filter_date_bounds(normalized, "trade_date", start_date, end_date)
        out_df = merge_observations(out_path, bounded)
        written = write_csv_stable(out_path, out_df, key_column="trade_date")
        action = "Saved" if written else "Unchanged"
        print(f"   SUCCESS: {action} {out_path.name} ({len(out_df)} rows, {out_df.iloc[0]['trade_date']} ~ {out_df.iloc[-1]['trade_date']})")
        return True
    except Exception as e:
        print(f"   ERROR syncing futures {code}: {e}")
    return False

def sync_pit_china_bond_ytm(start_date: str | None = None, end_date: str | None = None) -> bool:
    """Sync ChinaBond 30Y and 10Y Treasury YTM Point-in-Time dataset."""
    out_path = FUNDAMENTAL_DIR / "china_bond_yields_daily_pit.csv"
    print(f"[PIT Bonds] Syncing ChinaBond Treasury YTM series to {out_path.name}...")

    try:
        df_rates = ak.bond_zh_us_rate()
        date_col = next((c for c in df_rates.columns if "日" in c or "date" in c.lower()), df_rates.columns[0])
        df_rates["date"] = pd.to_datetime(df_rates[date_col])
        df_rates = df_rates.sort_values("date")

        col_30y = next((c for c in df_rates.columns if "中国" in c and "30年" in c), None)
        col_10y = next((c for c in df_rates.columns if "中国" in c and "10年" in c), None)

        if not (col_30y and col_10y):
            print("   ERROR: Could not locate 30Y and 10Y ChinaBond columns.")
            return False

        df_out = pd.DataFrame({
            "date": df_rates["date"].dt.strftime("%Y-%m-%d"),
            "bond_ytm_30y": pd.to_numeric(df_rates[col_30y], errors="coerce"),
            "bond_ytm_10y": pd.to_numeric(df_rates[col_10y], errors="coerce"),
        }).dropna()

        df_out = filter_date_bounds(df_out, "date", start_date, end_date)
        if not df_out[["bond_ytm_30y", "bond_ytm_10y"]].map(isfinite).all().all():
            raise ValueError("Bond yields must be finite; existing history was preserved.")
        df_out = merge_observations(out_path, df_out, date_column="date")
        FUNDAMENTAL_DIR.mkdir(parents=True, exist_ok=True)
        write_csv_stable(out_path, df_out, key_column="date")
        print(f"   SUCCESS: Saved {out_path.name} ({len(df_out)} rows, {df_out.iloc[0]['date']} ~ {df_out.iloc[-1]['date']})")
        return True
    except Exception as e:
        print(f"   ERROR syncing PIT bond yields: {e}")
    return False


def main():
    args = parse_args()
    start_date = args.start_date
    if args.index:
        label = args.index
        assets_map = {args.index: {"asset_type": "index"}}
        universe = [args.index]
    else:
        config_path = Path(args.config)
        if not config_path.is_file():
            raise SystemExit(f"Error: Config file not found at {config_path}")
        cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        label = config_path.name
        assets_map = {
            asset["asset_id"]: asset
            for asset in cfg.get("assets", [])
            if isinstance(asset, dict) and asset.get("asset_id")
        }
        universe = cfg.get("strategy", {}).get("params", {}).get("universe") or list(assets_map)
        start_date = start_date or "20130101"

    print(f"=== Platform Data Sync Tool for {label} ===")
    print(f"Target Universe ({len(universe)} symbols): {universe}\n")

    failures: list[str] = []
    for symbol in universe:
        asset_info = assets_map.get(symbol, {})
        asset_type = str(asset_info.get("asset_type", "")).lower()

        # Fallback to symbol string inference if asset_type is not declared in YAML assets
        if not asset_type:
            if "CN_INDEX" in symbol or symbol.startswith("000") or symbol.startswith("CBA"):
                asset_type = "index"
            elif "CN_FUTURES" in symbol or symbol.startswith(("M0", "TA0", "CU0")):
                asset_type = "futures"
            elif "CN_ETF" in symbol:
                asset_type = "etf"

        if asset_type == "index":
            if not sync_index_data(symbol, start_date, args.end_date):
                failures.append(symbol)
        elif asset_type == "futures":
            if not sync_futures_main_data(symbol, start_date, args.end_date):
                failures.append(symbol)
        elif asset_type == "etf":
            code = str(asset_info.get("code") or symbol.split(":")[-1].split(".")[0])
            out_csv = DATA_DIR / f"{code}.csv"
            if out_csv.exists():
                print(f"[{code}] ETF daily bar managed via standard platform store ({out_csv.name})")
            else:
                print(f"[{code}] ERROR: ETF daily bar missing at {out_csv}. Run sync_platform_data.py --fetch.")
                failures.append(symbol)
        else:
            print(f"[{symbol}] Unrecognized asset type: {asset_type or 'unknown'}.")
            failures.append(symbol)

    sync_bonds = args.sync_pit_bonds if args.sync_pit_bonds is not None else args.index is None
    if sync_bonds and not sync_pit_china_bond_ytm(start_date, args.end_date):
        failures.append("PIT_BOND_YIELDS")

    if failures:
        print(f"\nData sync failed for: {failures}", file=sys.stderr)
        raise SystemExit(1)
    print("\nData sync completed cleanly.")

if __name__ == "__main__":
    main()
