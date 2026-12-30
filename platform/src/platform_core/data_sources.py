from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

import pandas as pd


def prepare_finshare_env(root: str | Path | None = None) -> None:
    base = Path(root) if root is not None else Path.cwd()
    local_home = base / ".finshare_home"
    local_logs = local_home / ".finshare" / "logs"
    local_appdata = local_home / "AppData" / "Roaming"
    local_logs.mkdir(parents=True, exist_ok=True)
    local_appdata.mkdir(parents=True, exist_ok=True)
    os.environ["HOME"] = str(local_home)
    os.environ["USERPROFILE"] = str(local_home)
    os.environ["APPDATA"] = str(local_appdata)


def patch_loguru_for_finshare() -> None:
    try:
        from loguru import logger as loguru_logger
    except ImportError:
        return

    if getattr(loguru_logger, "_platform_core_patch", False):
        return

    original_add = loguru_logger.add

    def safe_add(*args, **kwargs):
        kwargs["enqueue"] = False
        return original_add(*args, **kwargs)

    loguru_logger.add = safe_add
    loguru_logger._platform_core_patch = True


def _to_frame(value: Any) -> pd.DataFrame:
    if value is None:
        return pd.DataFrame()
    if isinstance(value, pd.DataFrame):
        return value.copy()
    if isinstance(value, list):
        rows = []
        for item in value:
            if hasattr(item, "model_dump"):
                rows.append(item.model_dump())
            elif hasattr(item, "__dict__"):
                rows.append(dict(item.__dict__))
            else:
                rows.append(item)
        return pd.DataFrame(rows)
    if isinstance(value, dict):
        return pd.DataFrame([value])
    if hasattr(value, "model_dump"):
        return pd.DataFrame([value.model_dump()])
    if hasattr(value, "__dict__"):
        return pd.DataFrame([dict(value.__dict__)])
    return pd.DataFrame()


class FinshareDataSource:
    def __init__(self, root: str | Path | None = None):
        prepare_finshare_env(root)
        patch_loguru_for_finshare()
        import finshare as fs

        self.fs = fs

    def _raw_providers(self) -> dict[str, Any]:
        # Use Finshare's existing request layer (retry, rate limit, cooldown)
        # without its automatic adjustment/source selection. In 2.1.0 Tencent
        # sends qfq for AdjustmentType.NONE and labels the result as raw.
        from finshare.sources import get_data_manager

        return get_data_manager().sources

    def fetch_bars(self, code: str, start: str | None = None, end: str | None = None, adjust: str | None = None) -> pd.DataFrame:
        if adjust in ("qfq", "hfq"):
            return _to_frame(self.fs.get_historical_data(code, start=start, end=end, adjust=adjust))
        if adjust not in (None, ""):
            raise ValueError(f"Unsupported historical price adjustment: {adjust!r}")
        symbol, exchange = _raw_identity(code)
        first = date.fromisoformat(start) if start else date(1990, 1, 1)
        last = date.fromisoformat(end) if end else date.today()
        if first > last:
            raise ValueError("Historical start date must not exceed end date")

        providers = self._raw_providers()
        failures = []
        # Preserve the mainland market's Eastmoney-first priority. Each
        # supported raw path makes an explicit unadjusted request; never fall
        # back to the generic Finshare manager (or to a different market).
        for name, fetch in (("eastmoney", _eastmoney_raw), ("tencent", _tencent_raw)):
            try:
                provider = providers.get(name)
                if provider is None:
                    raise ValueError("provider unavailable")
                bars = fetch(provider, symbol, exchange, first, last)
                if not bars:
                    raise ValueError("no raw bars")
                # Both adapters verified the wire identity before constructing bars.
                # Preserve that independent evidence through normalization and persistence.
                frame = pd.DataFrame(bars).assign(code=f"{symbol}.{exchange}", market=exchange.lower())
                return frame.sort_values("trade_date").reset_index(drop=True)
            except Exception as exc:
                failures.append(f"{name}: {exc}")
        raise RuntimeError(f"No verified unadjusted bars for {code}: {'; '.join(failures)}")


def _raw_identity(code: str) -> tuple[str, str]:
    identity = code.strip().upper()
    match = re.fullmatch(r"([0-9]{6})\.(SH|SZ)", identity)
    if match:
        return match.group(1), match.group(2)
    match = re.fullmatch(r"(SH|SZ)([0-9]{6})", identity)
    if match:
        return match.group(2), match.group(1)
    if re.fullmatch(r"[0-9]{6}", identity):
        # The leading digits of mainland ETFs identify their exchange. A
        # bare 000xxx is ambiguous (e.g. Shanghai index vs Shenzhen stock).
        if identity.startswith(("5", "6")):
            return identity, "SH"
        if identity.startswith(("1", "3")):
            return identity, "SZ"
    raise ValueError(f"Raw historical bars require an unambiguous SH or SZ code: {code!r}")


def _raw_bar(row: list, provider: str, first: date, last: date, *, amount: bool) -> dict:
    if not isinstance(row, list) or len(row) < (7 if amount else 6):
        raise ValueError("invalid raw daily bar")
    trade_date = date.fromisoformat(row[0])
    if not first <= trade_date <= last:
        raise ValueError(f"raw daily bar outside requested dates: {trade_date}")
    open_, close, high, low, volume = map(float, row[1:6])
    # Tencent's raw day arrays do not promise a turnover/amount field.
    turnover = float(row[6]) if amount else None
    if not all(isfinite(x) and x > 0 for x in (open_, close, high, low)):
        raise ValueError("invalid raw prices")
    if not low <= min(open_, close) <= max(open_, close) <= high:
        raise ValueError("inconsistent raw OHLC")
    if not isfinite(volume) or volume < 0 or (turnover is not None and (not isfinite(turnover) or turnover < 0)):
        raise ValueError("invalid raw volume/amount")
    return {
        "trade_date": trade_date,
        "open_price": open_,
        "high_price": high,
        "low_price": low,
        "close_price": close,
        "volume": volume,
        "amount": turnover,
        "adjust_factor": 1.0,
        "adjustment": "none",
        "data_source": f"{provider}:raw",
    }


def _checked_bars(rows: list[dict]) -> list[dict]:
    if len({row["trade_date"] for row in rows}) != len(rows):
        raise ValueError("duplicate raw trade dates")
    return rows


def _eastmoney_raw(provider: Any, symbol: str, exchange: str, first: date, last: date) -> list[dict]:
    market = 1 if exchange == "SH" else 0
    response = provider._make_request(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        {
            "secid": f"{market}.{symbol}",
            "klt": 101,
            "fqt": 0,
            "beg": first.strftime("%Y%m%d"),
            "end": last.strftime("%Y%m%d"),
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "ut": "fa5fd1943c7b386f172d6893dbfba10b",
        },
        getattr(provider, "headers", None),
    )
    if not isinstance(response, dict) or response.get("rc") != 0:
        raise ValueError("invalid Eastmoney response")
    data = response.get("data")
    if not isinstance(data, dict) or data.get("code") != symbol or data.get("market") != market:
        raise ValueError("Eastmoney security identity mismatch")
    rows = data.get("klines")
    if not isinstance(rows, list):
        raise ValueError("Eastmoney raw series missing")
    return _checked_bars([
        _raw_bar(row.split(","), "eastmoney", first, last, amount=True) for row in rows
    ])


_TENCENT_PAGE_SIZE = 1000


def _tencent_raw(provider: Any, symbol: str, exchange: str, first: date, last: date) -> list[dict]:
    market_code = exchange.lower() + symbol
    bars = []
    page_end = last
    while page_end >= first:
        response = provider._make_request(
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
            {"param": f"{market_code},day,{first},{page_end},{_TENCENT_PAGE_SIZE},", "_var": "kline_day"},
            getattr(provider, "headers", None),
        )
        if isinstance(response, str):
            # The API can return a JSONP assignment or an ordinary JSON
            # object. Parse only that assignment, never the quote metadata.
            payload = response.strip().rstrip(";")
            if payload.startswith("kline_day="):
                payload = payload[len("kline_day="):]
            response = json.loads(payload)
        if not isinstance(response, dict) or response.get("code") != 0:
            raise ValueError("invalid Tencent response")
        data = response.get("data")
        security = data.get(market_code) if isinstance(data, dict) else None
        rows = security.get("day") if isinstance(security, dict) else None
        # qfqday/hfqday must never stand in for day. Do not try a different
        # exchange prefix if the requested security is absent.
        if not isinstance(rows, list):
            raise ValueError("Tencent unadjusted day series missing")
        page = _checked_bars([
            _raw_bar(row, "tencent", first, page_end, amount=False) for row in rows
        ])
        if len(page) > _TENCENT_PAGE_SIZE:
            raise ValueError("Tencent exceeded requested page size")
        if not page and bars:
            # A full previous page is not proof of complete history: the service
            # may have truncated all earlier data. Never publish that as a successful backfill.
            raise ValueError(f"Tencent raw history truncated; no earlier page through {page_end}")
        bars.extend(page)
        if len(page) < _TENCENT_PAGE_SIZE:
            break
        page_end = min(row["trade_date"] for row in page) - timedelta(days=1)
    return _checked_bars(bars)
