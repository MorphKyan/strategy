"""Optional exact prices used by a booked daily real-account valuation.

An empty field is legacy/unavailable evidence, not a zero-price snapshot.
The status distinguishes newly unavailable evidence from old untracked rows.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from math import isfinite

import pandas as pd


def decode_valuation_prices(raw: object, expected_codes: Iterable[str]) -> dict[str, float] | None:
    """Read a complete code-to-price JSON object, failing closed on corruption."""
    if not isinstance(raw, str):
        if pd.api.types.is_scalar(raw) and pd.isna(raw):
            return None
        raise ValueError("valuation_prices 必须为 JSON 对象")
    if not raw.strip():
        return None

    def unique_object(pairs):
        result = {}
        for code, value in pairs:
            if code in result:
                raise ValueError(f"valuation_prices 资产代码重复: {code}")
            result[code] = value
        return result

    prices = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(prices, dict) or prices.keys() != set(expected_codes):
        raise ValueError("valuation_prices 必须覆盖且仅包含配置中的全部资产代码")
    result = {}
    for code, value in prices.items():
        if type(value) not in (int, float):
            raise ValueError(f"valuation_prices 价格无效: {code}")
        try:
            price = float(value)
        except OverflowError as exc:
            raise ValueError(f"valuation_prices 价格无效: {code}") from exc
        if not isfinite(price) or price <= 0:
            raise ValueError(f"valuation_prices 价格无效: {code}")
        result[code] = price
    return result


def close_snapshot(
    data, day, used_prices: Mapping[str, float], code_to_asset_id: Mapping[str, str],
) -> dict[str, float] | None:
    """Snapshot only genuine, complete same-day bars, never synthetic prior closes.

    Use the exact price dictionary used for accounting (bar.close, not adj_close).
    Incomplete/synthetic bars retain the existing valuation semantics but cannot
    establish an authoritative complete price snapshot.
    """
    if any(
        asset_id not in used_prices or day not in data.frames[asset_id].index
        for asset_id in code_to_asset_id.values()
    ):
        return None
    if any(getattr(bar, "valuation_only_reason", None) == "unverified_ex_price"
           for bar in data.bars_on(day).values()):
        return None
    prices = {code: float(used_prices[asset_id]) for code, asset_id in code_to_asset_id.items()}
    if any(not isfinite(price) or price <= 0 for price in prices.values()):
        return None
    return prices


def snapshot_fields(
    existing_row: Mapping[str, str] | None, prices: Mapping[str, float] | None,
) -> dict[str, str]:
    """New book entries have evidence; revaluing a legacy row is not a backfill.

    Revaluation updates an existing snapshot to the exact prices of the newly
    booked amount. A partial source cannot replace an already evidenced row.
    """
    existing_raw = (existing_row or {}).get("valuation_prices") or ""
    status = (existing_row or {}).get("valuation_prices_status") or ""
    has_snapshot = bool(existing_raw.strip())
    if (status not in {"", "verified", "unavailable"}
            or (status == "verified" and not has_snapshot)
            or (status == "unavailable" and has_snapshot)):
        raise ValueError("已有估值价格快照及证据状态不一致，拒绝覆盖")
    if prices is None and has_snapshot:
        raise ValueError("同日重估缺少完整收盘行情，拒绝覆盖已有估值价格快照")
    if existing_row is not None and not has_snapshot and not status:
        # A previously booked legacy row has no trustworthy evidence of the
        # price at its original valuation: do not add a retroactive snapshot.
        return {"valuation_prices": "", "valuation_prices_status": ""}
    if prices is None:
        return {"valuation_prices": "", "valuation_prices_status": "unavailable"}
    return {
        "valuation_prices": json.dumps(prices, sort_keys=True, separators=(",", ":"), allow_nan=False),
        "valuation_prices_status": "verified",
    }
