from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import date, datetime
from io import BytesIO, StringIO
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import pandas as pd

from src.platform_core.bar_contract import (LIQUIDITY_ALIASES, PRICE_ALIASES, check_ohlc, numeric_field,
                                            raw_etf_frame, validate_cached_identity)
from src.platform_core.data_sources import FinshareDataSource
from src.platform_core.models import Asset
from src.platform_core.storage import archive_bytes, write_json


MARKET_COLUMNS = ["trade_date", "open", "high", "low", "close", "volume", "amount", "adjust_factor", "source", "updated_at"]
CLOSE_COLUMNS = list(PRICE_ALIASES["close"])

# 主备数据源之间 volume/amount 常有小数级噪音（如 10171325.0 vs 10171324.85，
# 手/份换算差异），价格列一致时按容差视为同一行，避免换源日反复 churn。
JITTER_COLUMNS = {"volume", "amount"}
JITTER_RELATIVE_TOLERANCE = 0.01


def validate_market_dates(latest: dict[str, date | None], today: date) -> None:
    """检查整批标的的有效末日；历史样本窗口不改变当前行情前置条件。"""
    detail = ", ".join(f"{asset_id}={day}" for asset_id, day in latest.items())
    if not latest or any(day is None for day in latest.values()):
        raise RuntimeError(f"Missing valid market dates: {detail}")
    if len(set(latest.values())) != 1:
        raise RuntimeError(f"Market dates are not aligned; sync every required asset: {detail}")
    day = next(iter(latest.values()))
    if day > today:
        raise RuntimeError(f"Future market date after today ({today}): {detail}")
    if (today - day).days > 7:
        raise RuntimeError(f"Stale market data; latest date is older than 7 days from today ({today}): {detail}")


def _stringify_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """按 to_csv 的实际序列化结果把 frame 转成字符串表，保证比较与落盘同构。"""
    buffer = StringIO()
    frame.to_csv(buffer, index=False, lineterminator="\n")
    buffer.seek(0)
    return pd.read_csv(buffer, dtype=str, keep_default_na=False)


def _rows_equivalent(new_row: dict, old_row: dict, columns: list[str]) -> bool:
    for column in columns:
        new_value = new_row.get(column, "")
        old_value = old_row.get(column, "")
        if new_value == old_value:
            continue
        if column in JITTER_COLUMNS:
            try:
                new_num, old_num = float(new_value), float(old_value)
            except (TypeError, ValueError):
                return False
            base = max(abs(old_num), 1e-12)
            if abs(new_num - old_num) / base <= JITTER_RELATIVE_TOLERANCE:
                continue
        return False
    return True


def write_csv_stable(path: Path, frame: pd.DataFrame, key_column: str | None = None, *,
                     inline_input_sha256: str | None = None) -> bool:
    """内容感知 CSV 写盘：diff 只反映真实数据变化。返回是否写盘。

    - key_column 给定且新旧行等价（价格列严格相等、volume/amount 在容差内）时，
      **保留旧行原样**（含 updated_at 时间戳与噪音前的数值）；
    - 全文件内容与磁盘一致时完全不写（mtime 都不动）；
    - 写盘时保留文件原有行尾（仓库快照历史上是 CRLF——pandas 在 Windows 直写
      文件的默认行为——改行尾会制造一次性全文件假 diff）。

    行情快照随 git 版本管理后，每日同步给所有行重打 updated_at 曾制造数万行
    假 diff、天天弄脏工作区；本函数是该问题的根治点，事件表与合成数据生成器
    也复用它。
    """
    candidate = _stringify_frame(frame)
    existing: pd.DataFrame | None = None
    if path.exists():
        try:
            existing = pd.read_csv(path, dtype=str, keep_default_na=False)
        except Exception:
            existing = None
    if (
        key_column
        and existing is not None
        and key_column in existing.columns
        and key_column in candidate.columns
    ):
        compare_columns = [c for c in candidate.columns if c != "updated_at" and c in existing.columns]
        old_by_key = {row[key_column]: row for row in existing.to_dict("records")}
        restored = []
        for row in candidate.to_dict("records"):
            old = old_by_key.get(row[key_column])
            if old is not None and _rows_equivalent(row, old, compare_columns):
                row = {column: old.get(column, row.get(column, "")) for column in candidate.columns}
            restored.append(row)
        candidate = pd.DataFrame(restored, columns=list(candidate.columns))

    buffer = StringIO()
    candidate.to_csv(buffer, index=False, lineterminator="\n")
    text = buffer.getvalue()  # 统一 LF 的规范形

    newline_style = os.linesep
    if inline_input_sha256 is not None:
        prior = path.read_bytes()
        if hashlib.sha256(prior).hexdigest() != inline_input_sha256:
            raise ValueError(f"Protected inline factor history changed during sync: {path}")
    if path.exists():
        try:
            raw = path.read_bytes()
            if raw:
                newline_style = "\r\n" if b"\r\n" in raw else "\n"
            if raw.decode("utf-8").replace("\r\n", "\n") == text:
                return False
        except (OSError, UnicodeDecodeError):
            pass
    output = text if newline_style == "\n" else text.replace("\n", "\r\n")
    if inline_input_sha256 is not None:
        archive_bytes(path.parent / "market_versions" / path.stem / f"{inline_input_sha256}.csv", prior)
    temporary = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent,
                                prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(output)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


_INLINE_FACTORS = ("hfq_factor", "adjust_factor", "qfq_factor")


def _preserve_inline_factors(path: Path, old: pd.DataFrame, incoming: pd.DataFrame) -> bool:
    """A raw bar request carries no independent corporate-action factor evidence."""
    columns = [key for key in _INLINE_FACTORS if key in old]
    evidence = [key for key in old if key in {"factor_source", "factor_method", "factor_updated_at"}
                or any(key.startswith(f"{name}_") for name in _INLINE_FACTORS)]
    nonneutral = [key for key in columns
                  if numeric_field(old, (key,), positive=True).dropna().ne(1).any()]
    declared = bool(evidence and old[evidence].notna().any().any())
    if not nonneutral and not declared:
        return False
    if not columns:
        raise ValueError(f"{path.stem}: inline factor source without observations; original preserved")
    if not incoming["trade_date"].isin(old["trade_date"]).all():
        raise ValueError(f"{path.stem}: raw bars would extend independent inline factor history without "
                         "verified factors for the new dates; import a complete independent series first")
    # Fail on pre-existing holes or conflicting independent aliases rather than
    # letting replacement rows erase them before the read-side validation can see them.
    checked = {key: numeric_field(old, (key,), positive=True, required=True)
               for key in (nonneutral or columns)}
    chosen = next(iter(checked.values()))
    for other in checked.values():
        if ((chosen - other).abs() > 1e-10 * chosen.abs()).any():
            raise ValueError(f"{path.stem}: conflicting inline factor columns; original preserved")
    by_day = old.set_index("trade_date")
    reference = incoming["trade_date"].map(pd.Series(chosen.to_numpy(), index=old["trade_date"]))
    for key in _INLINE_FACTORS:
        if key not in incoming:
            continue
        candidate = numeric_field(incoming, (key,), positive=True)
        if candidate.dropna().ne(1).any() and (candidate.isna().any()
                or ((candidate - reference).abs() > 1e-10 * reference.abs()).any()):
            raise ValueError(f"{path.stem}: raw observation conflicts with independent inline factor")
    for key in [*columns, *evidence]:
        incoming[key] = incoming["trade_date"].map(by_day[key])
    if "factor_source" not in old:
        # A raw quote's new provider did not supply this independently preserved factor.
        # Keep explicit per-series sources if present; do not invent a provider for a legacy series.
        source_col = next((f"{key}_source" for key in (nonneutral or columns)
                           if f"{key}_source" in old), None)
        old["factor_source"] = old[source_col] if source_col else "legacy:inline-unattributed"
        incoming["factor_source"] = incoming["trade_date"].map(old.set_index("trade_date")["factor_source"])
    return True


def merge_observations(path: Path, fetched: pd.DataFrame, date_column: str = "trade_date", *, asset: Asset | None = None) -> pd.DataFrame:
    """仅更新响应实际包含的日期，保留短窗和临时缺行之外的本地历史。"""
    if fetched.empty:
        raise ValueError("No fetched observations; existing history was preserved.")
    frames = [fetched.copy()]
    if path.exists():
        original = path.read_bytes()
        existing = pd.read_csv(BytesIO(original), dtype={"code": str, "symbol": str, "fs_code": str, "security_code": str})
        if asset is not None:
            validate_cached_identity(existing, asset)
            # Old HistoricalData files use *_price; concat of mismatched schemas
            # would leave blank canonical closes throughout the retained history.
            for key, aliases in {**PRICE_ALIASES, **LIQUIDITY_ALIASES}.items():
                if any(name in existing for name in aliases):
                    existing[key] = numeric_field(existing, aliases, positive=key in PRICE_ALIASES)
                    existing = existing.drop(columns=[n for n in aliases if n != key and n in existing])
            if "source" not in existing and "data_source" in existing:
                existing["source"] = existing["data_source"]
        frames.insert(0, existing)
    for frame in frames:
        dates = pd.to_datetime(frame[date_column], errors="raise")
        if dates.isna().any() or dates.duplicated().any():
            raise ValueError(f"Missing or duplicate {date_column}; existing history was preserved.")
        frame[date_column] = dates.dt.strftime("%Y-%m-%d")
    if len(frames) == 2 and asset is not None:
        existing, incoming = frames
        if "amount" in existing:
            # Preserve an independent observation, including a true zero. Do
            # not attribute the cached turnover to today's price provider.
            old = existing.set_index(date_column)
            known = incoming["amount"].isna() & incoming[date_column].isin(old.index[old["amount"].notna()])
            days = incoming.loc[known, date_column]
            incoming.loc[known, "amount"] = days.map(old["amount"])
            lineage = old.get("amount_source", pd.Series(None, index=old.index, dtype=object))
            lineage = lineage.fillna(old.get("source", pd.Series(None, index=old.index, dtype=object)))
            incoming.loc[known, "amount_source"] = days.map(lineage.fillna("legacy:unattributed"))
    protected = (len(frames) == 2 and date_column == "trade_date"
                 and _preserve_inline_factors(path, frames[0], frames[1]))
    merged = (pd.concat(frames, ignore_index=True).drop_duplicates(date_column, keep="last")
              .sort_values(date_column).reset_index(drop=True))
    if protected:
        # Reconcile *after* updating the raw close: same-date ex-price corrections
        # may invalidate the old independent factor. Never publish a broken pair.
        from src.platform_core.hfq_factors import factor_values_for_read
        factor_values_for_read(path.stem, path.parent, merged)
        merged.attrs["inline_input_sha256"] = hashlib.sha256(original).hexdigest()
    return merged



@dataclass
class DataQualityReport:
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"notes": self.notes, "generated_at": datetime.now().isoformat(timespec="seconds")}


def assets_from_config(items: list[dict[str, Any]]) -> list[Asset]:
    assets = [
        Asset(
            asset_id=item["asset_id"],
            code=str(item["code"]),
            name=item.get("name", item["code"]),
            asset_type=item.get("asset_type", "etf"),
            exchange=item.get("exchange", "CN"),
            lot_size=item.get("lot_size", 100 if item.get("asset_type", "etf") == "etf" else 1),
            price_tick=item.get("price_tick"),
            price_limit_pct=item.get("price_limit_pct", 0.10 if item.get("asset_type", "etf") == "etf" else None),
        )
        for item in items
    ]
    for field_name in ("asset_id", "code"):
        values = [getattr(asset, field_name) for asset in assets]
        if len(values) != len(set(values)):
            raise ValueError(f"Duplicate asset {field_name} in config.")
    return assets


def _first_column(frame: pd.DataFrame, candidates: list[str]) -> str | None:
    lower_map = {column.lower(): column for column in frame.columns}
    for candidate in candidates:
        if candidate in frame.columns:
            return candidate
        if candidate.lower() in lower_map:
            return lower_map[candidate.lower()]
    return None


def normalize_market_frame(raw: pd.DataFrame, source: str, *, asset: Asset | None = None,
                           start: str | None = None, end: str | None = None) -> tuple[pd.DataFrame, list[str]]:
    if raw.empty:
        return pd.DataFrame(columns=MARKET_COLUMNS), ["empty market frame"]
    notes = []
    if source == "finshare":
        if asset is None or start is None or end is None:
            raise ValueError("Finshare raw ingestion requires expected identity and date bounds")
        out = raw_etf_frame(raw, asset, start, end)
        if out["amount"].isna().any():
            provider = "Tencent" if out["source"].iat[0] == "finshare:tencent:raw" else "Provider"
            notes.append(f"{provider} raw amount unavailable; preserving existing amount where known")
    else:
        # Dedicated published-index/futures adapters; do not promote a NAV
        # column to a close, reject duplicated rows and non-finite observations.
        date_col = _first_column(raw, ["trade_date", "date", "datetime", "日期"])
        if date_col is None:
            raise ValueError("Market data requires trade_date")
        dates = pd.to_datetime(raw[date_col].astype(str), errors="raise")
        if dates.isna().any() or dates.dt.normalize().duplicated().any():
            raise ValueError("Missing or duplicate market trade_date")
        out = pd.DataFrame({"trade_date": dates.dt.strftime("%Y-%m-%d")})
        for key, aliases in PRICE_ALIASES.items():
            out[key] = numeric_field(raw, aliases, positive=True, required=key == "close")
        check_ohlc(out)
        for key, aliases in LIQUIDITY_ALIASES.items():
            out[key] = numeric_field(raw, aliases)
        out["adjust_factor"] = (numeric_field(raw, ("adjust_factor",), required=True, positive=True)
                                if "adjust_factor" in raw else 1.0)
        out["source"] = source
    out["updated_at"] = datetime.now().isoformat(timespec="seconds")
    return out[[*MARKET_COLUMNS, *(c for c in out if c not in MARKET_COLUMNS)]].sort_values("trade_date"), notes


class MarketDataStore:
    def __init__(self, store_dir: str | Path, source=None):
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.source = source

    def sync_assets(self, assets: list[Asset], start: str | None, end: str | None, fetch: bool = False) -> DataQualityReport:
        if fetch and self.source is None:
            self.source = FinshareDataSource(Path.cwd())
        report = DataQualityReport()
        latest = {}
        pending_writes = []
        for asset in assets:
            path = self.store_dir / f"{asset.code}.csv"
            is_synthetic = asset.code.endswith("_3X")
            if fetch and not is_synthetic:
                fetch_start = start or "1990-01-01"
                fetch_end = end or date.today().isoformat()
                raw = self.source.fetch_bars(self._finshare_code(asset), start=fetch_start, end=fetch_end, adjust=None)
                normalized, notes = normalize_market_frame(raw, "finshare", asset=asset, start=fetch_start, end=fetch_end)
                if normalized.empty:
                    raise RuntimeError(
                        f"Market data provider returned no valid rows for {asset.asset_id} "
                        f"between {fetch_start} and {fetch_end}; existing file was preserved."
                    )
                frame = merge_observations(path, normalized, asset=asset)
                preserved = len(frame) - len(normalized)
                if preserved:
                    report.notes.append(
                        f"{asset.asset_id}: kept {preserved} local rows absent from fetched history (short-window source guard)"
                    )
                pending_writes.append((asset.asset_id, path, frame))
                report.notes.extend(f"{asset.asset_id}: {note}" for note in notes)
            else:
                if not path.exists():
                    hint = ("Regenerate the synthetic snapshot." if is_synthetic
                            else "Run sync with --fetch or import CSV first.")
                    raise FileNotFoundError(f"Market data missing for {asset.asset_id}: {path}. {hint}")
                frame = pd.read_csv(path, dtype={"code": str, "symbol": str, "fs_code": str, "security_code": str})
                if fetch:
                    report.notes.append(f"{asset.asset_id}: synthetic asset preserved; provider fetch skipped")
            unverified = validate_cached_identity(frame, asset)
            if unverified:
                report.notes.append(f"{asset.asset_id}: {unverified} legacy rows with unverified code/exchange.")
            missing = [column for column in MARKET_COLUMNS if column not in frame.columns]
            if missing:
                report.notes.append(f"{asset.asset_id}: missing market columns {missing}")
            close_col = _first_column(frame, CLOSE_COLUMNS)
            if "trade_date" not in frame or close_col is None:
                raise ValueError(f"{asset.asset_id}: market data requires trade_date and a close column")
            dates = pd.to_datetime(frame["trade_date"], errors="coerce").dt.normalize()
            if dates.isna().any() or dates.duplicated().any():
                raise ValueError(f"{asset.asset_id}: missing or duplicate trade_date rows")
            close = numeric_field(frame, PRICE_ALIASES["close"], positive=True)
            if (close <= 0).any() or not close.dropna().map(isfinite).all():
                raise ValueError(f"{asset.asset_id}: close values must be finite and positive")
            valid_dates = dates.loc[close.notna()].dropna()
            latest[asset.asset_id] = valid_dates.max().date() if not valid_dates.empty else None
        validate_market_dates(latest, date.today())
        for asset_id, path, frame in pending_writes:
            if not write_csv_stable(path, frame, key_column="trade_date",
                                    inline_input_sha256=frame.attrs.get("inline_input_sha256")):
                report.notes.append(f"{asset_id}: data unchanged; file untouched")
        write_json(self.store_dir / "data_manifest.json", report.to_dict())
        return report

    @staticmethod
    def _finshare_code(asset: Asset) -> str:
        if "." in asset.code:
            return asset.code
        return f"{asset.code}.{asset.exchange}" if asset.exchange in {"SH", "SZ"} else asset.code
