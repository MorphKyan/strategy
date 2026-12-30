# -*- coding: utf-8 -*-
import argparse
import hashlib
import json
import math
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.platform_core.sync_universe import (
    discover_fixed_configs,
    etf_assets,
    load_assets_from_configs,
    merge_assets,
    parse_asset_spec,
)
from src.platform_core import action_quarantine
from src.platform_core.corporate_actions import inspect_split_against_prices, merge_event_table
from src.platform_core.dividend_units import SCHEMA, dividend_amount, payout_fields, read_payout
from src.platform_core.storage import archive_bytes, write_json


class InvalidCorporateAction(RuntimeError):
    """A contradictory financial value, not an ordinary network outage."""


def parse_dividend(text: Any, source_field: str | None = None) -> float:
    return float(dividend_amount(text, source_field))


def parse_split_ratio(text: Any) -> float:
    value = str(text).strip().replace("：", ":")
    if re.fullmatch(r"\d+(?:\.\d+)?(?::\d+(?:\.\d+)?)?", value) is None:
        raise ValueError("拆分折算比例格式不明")
    parts = [float(part) for part in value.split(":")]
    if not all(math.isfinite(part) and part > 0 for part in parts):
        raise ValueError("拆分折算比例必须为正且有限")
    ratio = parts[-1] / (parts[0] if len(parts) == 2 else 1.0)
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("拆分折算比超出有限数值范围")
    return ratio


def dividend_text(row: pd.Series) -> Any:
    fields = payout_fields(row)
    return fields[0][1] if fields else ""


def _isolate(directory: Path, kind: str, code: str, row: pd.Series, reason: str) -> None:
    payload = {"source": SCHEMA, "kind": kind, "code": code, "reason": reason,
               "row": {str(k): str(v) for k, v in row.items()}}
    key = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    path = directory / "quarantine" / "corporate_actions" / f"{key}.json"
    if not path.exists():
        write_json(path, {**payload, "observed_at": datetime.now(timezone.utc).isoformat()})


def sync_etf_corporate_actions(
    assets: Iterable[dict[str, Any]],
    data_dir: str | Path,
    client: Any | None = None,
    dividends_only: bool = False,
) -> None:
    """Fetch and merge dividend/split histories for every supplied ETF asset.

    ``dividends_only`` 为专项采集模式：只抓分红，不抓拆分；使用本地两张事件表重算派生因子。
    """
    etfs = etf_assets(assets)
    if not etfs:
        print("No ETF assets supplied; nothing to fetch.")
        return
    if client is None:
        import akshare as client

    dividend_records: list[dict[str, Any]] = []
    split_records: list[dict[str, Any]] = []
    failures: list[str] = []
    invalid: list[str] = []
    print("Start fetching ETF dividend and split histories from EastMoney via AKShare...")

    for etf in etfs:
        code = str(etf["code"])
        name = str(etf.get("name") or code)
        print(f"Fetching {code} ({name})...")
        try:
            frame = client.fund_open_fund_info_em(symbol=code, indicator="分红送配详情")
            if frame.empty:
                print("  - No dividend events found")
            else:
                for _, row in frame.iterrows():
                    try:
                        field, raw_dividend, dividend_per_share = read_payout(row)
                    except (ArithmeticError, ValueError) as exc:
                        _isolate(Path(data_dir), "dividend", code, row, str(exc))
                        invalid.append(f"{code} 分红记录已隔离: {exc}")
                        continue
                    dates = [str(row.get(c, "")) for c in ("权益登记日", "除息日", "分红发放日")]
                    parsed = pd.to_datetime(pd.Series(dates), format="%Y-%m-%d", errors="coerce")
                    if parsed.isna().any() or not parsed.is_monotonic_increasing:
                        reason = f"{code} 分红日期不完整或时序矛盾: {dates}"
                        _isolate(Path(data_dir), "dividend_date", code, row, reason)
                        # Pending payment info is a disclosed incomplete fetch; demonstrably
                        # impossible date order is a hard integrity error, even in full mode.
                        (failures if parsed.isna().any() else invalid).append(reason)
                        continue
                    dividend_records.append(
                        {
                            "code": code,
                            "name": name,
                            "year": row.get("年份", ""),
                            "record_date": row.get("权益登记日", ""),
                            "ex_date": row.get("除息日", ""),
                            "raw_text": raw_dividend,
                            "source_field": field,
                            "source": SCHEMA,
                            "first_observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "dividend_per_share": dividend_per_share,
                            "payment_date": row.get("分红发放日", ""),
                        }
                    )
                print(f"  - Found {len(frame)} dividend events")
        except Exception as exc:
            print(f"  - Error fetching dividends: {exc}")
            failures.append(f"{code} dividends: {exc}")

        if dividends_only:
            continue
        try:
            frame = client.fund_open_fund_info_em(symbol=code, indicator="拆分详情")
            if frame.empty:
                print("  - No split events found")
            else:
                for _, row in frame.iterrows():
                    raw_split = row.get("拆分折算比例", "")
                    try:
                        split_ratio = parse_split_ratio(raw_split)
                    except ValueError as exc:
                        _isolate(Path(data_dir), "split", code, row, str(exc))
                        invalid.append(f"{code} 拆分记录已隔离: {exc}")
                        continue
                    split_records.append(
                        {
                            "code": code,
                            "name": name,
                            "year": row.get("年份", ""),
                            "split_date": row.get("拆分折算日", ""),
                            "split_type": row.get("拆分类型", ""),
                            "raw_text": raw_split,
                            "split_ratio": split_ratio,
                        }
                    )
                print(f"  - Found {len(frame)} split events")
        except Exception as exc:
            print(f"  - Error fetching splits: {exc}")
            failures.append(f"{code} splits: {exc}")

    _merge_event_records(dividend_records, split_records, Path(data_dir))
    from src.platform_core.hfq_factors import sync_corporate_action_hfq_factor
    from src.platform_core.models import Asset

    for etf in etfs:
        code = str(etf["code"])
        identity = Asset(str(etf.get("asset_id", code)), code, str(etf.get("name", code)),
                         asset_type=etf.get("asset_type", "etf"), exchange=etf.get("exchange", "CN"))
        print(f"  [hfq] {sync_corporate_action_hfq_factor(code, data_dir, asset=identity)}")
    for etf in etfs:
        action_quarantine.check(data_dir, str(etf["code"]))
    if invalid:
        raise InvalidCorporateAction("; ".join(invalid))
    if failures:
        detail = "; ".join(failures)
        raise RuntimeError(f"ETF corporate-action sync completed with {len(failures)} failed requests: {detail}")


def _known_unit_restatements(existing: pd.DataFrame | None, fetched: pd.DataFrame,
                              path: Path) -> pd.DataFrame | None:
    """Only repair a mechanically provable legacy unit bug. Never alter a broker ledger.

    A bare old amount equal to the raw provider number + unchanged raw text and dates +
    a now explicit per-10/per-100 column is evidence. Other disagreements are quarantined.
    """
    if existing is None or existing.empty:
        return existing
    keys = ["code", "ex_date"]
    if existing.duplicated(keys).any() or fetched.duplicated(keys).any():
        raise ValueError("重复分红键，拒绝更新")
    answer = existing.copy()
    keyed = {tuple(str(row[k]) for k in keys): index for index, row in existing.iterrows()}
    corrections = []
    conflicts = []
    for _, row in fetched.iterrows():
        index = keyed.get(tuple(str(row[k]) for k in keys))
        if index is None:
            continue
        old = existing.loc[index]
        old_amount = Decimal(str(old["dividend_per_share"]))
        new_amount = Decimal(str(row["dividend_per_share"]))
        date_differences = [d for d in ("record_date", "payment_date")
                            if str(old.get(d, "")) != str(row.get(d, ""))]
        if date_differences:
            reason = "已记分红日期与上游冲突：" + "，".join(
                f"{field} {old.get(field)} / {row.get(field)}" for field in date_differences)
            _isolate(path.parent, "dividend_conflict", str(row["code"]), row, reason)
            action_quarantine.hold(path.parent, "dividends", row["code"], row["ex_date"], reason)
            conflicts.append(f"{row['code']} {row['ex_date']}")
            continue
        if old_amount == new_amount:
            continue
        try:
            same_bare_text = Decimal(str(old.get("raw_text", "")).strip()) == Decimal(str(row["raw_text"]).strip())
        except InvalidOperation:
            same_bare_text = False
        dates_match = all(str(old.get(d, "")) == str(row.get(d, "")) for d in ("record_date", "ex_date", "payment_date"))
        if (dates_match and not str(old.get("source_field", "")).strip() and same_bare_text
                and row["source_field"] in {"每10份分红", "每十份分红", "每100份分红", "每百份分红"}
                and old_amount == Decimal(str(old["raw_text"])).normalize()):
            corrections.append(index)
            for field in ("dividend_per_share", "source_field", "source", "first_observed_at"):
                answer.loc[index, field] = str(row[field])
        else:
            reason = f"冲突的每份分红：已保留本地 {old_amount}，上游 {new_amount}，须裁决"
            _isolate(path.parent, "dividend_conflict", str(row["code"]), row, reason)
            action_quarantine.hold(path.parent, "dividends", row["code"], row["ex_date"], reason)
            conflicts.append(f"{row['code']} {row['ex_date']}")
    if conflicts:
        raise ValueError("未解决的分红冲突: " + ", ".join(conflicts))
    if corrections:
        data = path.read_bytes()
        archive = path.parent / "corporate_action_versions" / f"dividends-{hashlib.sha256(data).hexdigest()}.csv"
        archive_bytes(archive, data)
        print(f"已核实并更正 {len(corrections)} 条历史每份单位；原表已保留 {archive.name}")
    return answer


def _merge_event_records(
    dividend_records: list[dict[str, Any]],
    split_records: list[dict[str, Any]],
    data_dir: Path,
) -> None:
    from src.platform_core.data_store import write_csv_stable

    data_dir.mkdir(parents=True, exist_ok=True)

    dividend_frame = pd.DataFrame(dividend_records)
    if not dividend_frame.empty:
        output_path = data_dir / "platform_dividends.csv"
        existing = pd.read_csv(output_path, dtype=str).fillna("") if output_path.exists() else None
        existing = _known_unit_restatements(existing, dividend_frame, output_path)
        merged, notes, additions = _merge_scoped_events(existing, dividend_frame, ["code", "ex_date"])
        for note in notes:
            print(f"  [dividends] {note}")
        if additions:
            merged = pd.concat([merged, pd.DataFrame(additions)], ignore_index=True)
        merged = merged.sort_values(by=["code", "ex_date"], ascending=[True, False])
        changed = write_csv_stable(output_path, merged)
        for _, row in dividend_frame.iterrows():
            action_quarantine.resolved(data_dir, "dividends", row["code"], row["ex_date"])
        print(
            f"\nDividends: +{len(additions)} new events; "
            f"file {'updated' if changed else 'unchanged'} ({output_path})"
        )

    split_frame = pd.DataFrame(split_records)
    if not split_frame.empty:
        output_path = data_dir / "platform_splits.csv"
        existing = pd.read_csv(output_path, dtype=str).fillna("") if output_path.exists() else None
        merged, notes, additions = _merge_scoped_events(existing, split_frame, ["code", "split_date"])
        for note in notes:
            print(f"  [splits] {note}")
        current = {(str(r.code),str(r.split_date)): Decimal(str(r.split_ratio))
                   for r in existing.itertuples()} if existing is not None else {}
        checked, accepted = [], []
        for _, row in split_frame.iterrows():
            key = str(row["code"]), str(row["split_date"])
            if key in current:
                if current[key] != Decimal(str(row["split_ratio"])):
                    reason = f"拆分比例冲突：本地 {current[key]}，上游 {row['split_ratio']}"
                    _isolate(data_dir, "split_conflict", key[0], row, reason)
                    action_quarantine.hold(data_dir, "splits", *key, reason)
                    raise InvalidCorporateAction(f"{key}: {reason}")
                checked.append(key)
        for row in additions:
            evidence = inspect_split_against_prices(row["code"], row["split_date"], float(row["split_ratio"]), data_dir)
            print(f"  [splits] {evidence.status}: {evidence.reason}")
            if evidence.status == "confirmed":
                accepted.append(row)
                checked.append((row["code"], row["split_date"]))
            elif evidence.status == "unverifiable":
                _isolate(data_dir, "split_conflict", row["code"], pd.Series(row), evidence.reason)
                action_quarantine.hold(data_dir, "splits", row["code"], row["split_date"], evidence.reason)
                raise InvalidCorporateAction(f"{row['code']} {row['split_date']} 拆分与可核验行情冲突：{evidence.reason}")
        if accepted:
            merged = pd.concat([merged, pd.DataFrame(accepted)], ignore_index=True)
        merged = merged.sort_values(by=["code", "split_date"], ascending=[True, False])
        changed = write_csv_stable(output_path, merged)
        for code, day in checked:
            action_quarantine.resolved(data_dir, "splits", code, day)
        print(
            f"Splits: +{len(accepted)} accepted / {len(additions) - len(accepted)} rejected; "
            f"file {'updated' if changed else 'unchanged'} ({output_path})"
        )


def _merge_scoped_events(
    existing: pd.DataFrame | None,
    fetched: pd.DataFrame,
    key_columns: list[str],
) -> tuple[pd.DataFrame, list[str], list[dict[str, Any]]]:
    """Compare only fetched symbols while retaining every unrelated ledger row."""
    if existing is None:
        return merge_event_table(None, fetched, key_columns)
    fetched_codes = set(fetched["code"].astype(str))
    existing_codes = existing["code"].astype(str)
    untouched = existing[~existing_codes.isin(fetched_codes)]
    scoped = existing[existing_codes.isin(fetched_codes)]
    merged_scoped, notes, additions = merge_event_table(scoped, fetched, key_columns)
    merged = pd.concat([untouched, merged_scoped], ignore_index=True)
    return merged, notes, additions


def _resolve_path(value: str) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    for candidate in (Path.cwd() / path, ROOT / path, ROOT.parent / path):
        if candidate.exists():
            return candidate
    return ROOT / path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch dividend and split histories for ETFs from configs or command-line codes."
    )
    parser.add_argument("--config", action="append", default=[], help="Platform YAML config; repeatable.")
    parser.add_argument(
        "--asset",
        action="append",
        default=[],
        help="Asset as CODE[.EXCHANGE][:TYPE][=NAME]; only resolved ETFs are queried. Repeatable.",
    )
    parser.add_argument("--data-dir", default="data", help="Local platform data directory.")
    parser.add_argument("--dividends-only", action="store_true",
                        help="Fetch dividends only; refresh derived HFQ from the resulting local event tables.")
    args = parser.parse_args(argv)

    if args.config:
        configured = load_assets_from_configs([_resolve_path(value) for value in args.config])
    elif args.asset:
        configured = []
    else:
        paths = discover_fixed_configs(ROOT / "configs")
        configured = load_assets_from_configs(paths)
        print(f"No --config supplied; discovered ETFs from {len(paths)} fixed platform configs.")
    direct = [parse_asset_spec(value) for value in args.asset]
    assets = etf_assets(merge_assets(configured, direct))
    if not assets:
        parser.error("no ETF assets were resolved")
    sync_etf_corporate_actions(assets, data_dir=_resolve_path(args.data_dir),
                               dividends_only=args.dividends_only)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (InvalidCorporateAction, ValueError) as exc:
        print(f"企业行为存在实质冲突：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
