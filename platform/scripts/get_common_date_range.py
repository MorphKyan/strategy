import argparse
import sys
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.platform_core.data import LocalCsvBarData
from src.platform_core.models import Asset
from src.platform_core.runtime_config import market_data_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Find the longest common date range (intersection of history) for assets.")
    parser.add_argument("--config", nargs="+", help="One or more YAML paths, relative to platform/ or absolute.")
    parser.add_argument("--codes", nargs="+", help="One or more asset codes directly.")
    parser.add_argument("--data-dir", help="Override the config's data directory. Default without a config: data/.")
    args = parser.parse_args()

    if not args.config and not args.codes:
        print("Error: Must specify either --config or --codes", file=sys.stderr)
        return 1

    codes = {code.strip() for code in args.codes or []}
    directories = set()
    for value in args.config or []:
        config_path = ROOT / value
        if not config_path.is_file():
            print(f"Error: Config file not found: {config_path}", file=sys.stderr)
            return 1
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        codes.update(str(asset["code"]).strip() for asset in config.get("assets", []) if "code" in asset)
        directories.add((ROOT / market_data_dir(config)).resolve())

    if not codes:
        print("Error: No asset codes found.", file=sys.stderr)
        return 1

    if args.data_dir:
        data_dir = ROOT / args.data_dir
    elif len(directories) > 1:
        parser.error("The selected configs use different data directories. Provide --data-dir for a shared snapshot.")
    else:
        data_dir = next(iter(directories), ROOT / "data")

    print(f"Selected assets: {sorted(codes)}", file=sys.stderr)
    try:
        market = LocalCsvBarData(data_dir, [Asset(code, code, code) for code in sorted(codes)])
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    common_dates = market.full_common_dates
    if not common_dates:
        print("Error: No common trading dates found for the specified assets.", file=sys.stderr)
        return 1

    print(f"Longest common trading dates: {len(common_dates)} days", file=sys.stderr)
    print(f"start_date: '{common_dates[0]}'")
    print(f"end_date: '{common_dates[-1]}'")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
