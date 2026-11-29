import argparse
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import yaml


ROOT = Path(__file__).resolve().parents[1]


def get_asset_dates(data_dir: Path, code: str) -> set[date]:
    path = data_dir / f"{code}.csv"
    try:
        quotes = pd.read_csv(path, usecols=["trade_date", "close"])
    except (OSError, ValueError) as exc:
        print(f"Warning: Cannot read quotes for {code}: {exc}", file=sys.stderr)
        return set()
    close = pd.to_numeric(quotes["close"], errors="coerce")
    valid = close.between(0, float("inf"), inclusive="neither")
    dates = pd.to_datetime(quotes.loc[valid, "trade_date"], errors="coerce").dropna()
    return set(dates.dt.date)


def main() -> int:
    parser = argparse.ArgumentParser(description="Find the longest common date range (intersection of history) for assets.")
    parser.add_argument("--config", nargs="+", help="One or more YAML paths, relative to platform/ or absolute.")
    parser.add_argument("--codes", nargs="+", help="One or more asset codes directly.")
    parser.add_argument("--data-dir", default="data", help="Local data directory, relative to platform/ or absolute.")
    args = parser.parse_args()

    if not args.config and not args.codes:
        print("Error: Must specify either --config or --codes", file=sys.stderr)
        return 1

    codes = {code.strip() for code in args.codes or []}
    data_dir = ROOT / args.data_dir
    for value in args.config or []:
        config_path = ROOT / value
        if not config_path.is_file():
            print(f"Error: Config file not found: {config_path}", file=sys.stderr)
            return 1
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        codes.update(str(asset["code"]).strip() for asset in config.get("assets", []) if "code" in asset)

    if not codes:
        print("Error: No asset codes found.", file=sys.stderr)
        return 1

    print(f"Selected assets: {sorted(codes)}", file=sys.stderr)
    date_sets = (get_asset_dates(data_dir, code) for code in sorted(codes))
    common_dates = next(date_sets)
    for dates in date_sets:
        common_dates.intersection_update(dates)

    if not common_dates:
        print("Error: No common trading dates found for the specified assets.", file=sys.stderr)
        return 1

    start_date = min(common_dates)
    end_date = max(common_dates)

    print(f"Longest common trading dates: {len(common_dates)} days", file=sys.stderr)
    print(f"start_date: '{start_date}'")
    print(f"end_date: '{end_date}'")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
