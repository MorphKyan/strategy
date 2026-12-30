from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from math import isfinite
from numbers import Real
from typing import Any

import pandas as pd


# AKShare's historical “每份分红” column also contains fully qualified free text
# such as “每10份派现金15元”. For such rows, the explicit sentence is the contract.
DENOMINATORS = {"每份分红": 1, "每10份分红": 10, "每十份分红": 10,
                "每100份分红": 100, "每百份分红": 100}
PAYOUT_FIELDS = (*DENOMINATORS, "分红方案")
NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"
UNITS = {"": 1, "一": 1, "十": 10, "百": 100}
PAYOUT = re.compile(
    rf"每(?P<count>\d+|一|十|百)?份(?:基金份额)?(?:分红|派发现金(?:红利)?|派现金(?:红利)?|派息|派|派发)"
    rf"(?:人民币)?(?P<amount>{NUMBER})元(?:\(含税\))?"
)
SIMPLE = re.compile(rf"(?P<amount>{NUMBER})(?:元)?")
SCHEMA = "eastmoney.fund_open_fund_info_em"


def dividend_amount(value: Any, source_field: str | None = None) -> Decimal:
    """Return CNY per fund share, refusing implicit units and unrelated numbers."""
    if isinstance(value, bool) or not isinstance(value, (str, Real, Decimal)):
        raise ValueError("无有效分红金额")
    text = "".join(unicodedata.normalize("NFKC", str(value)).split())
    match = PAYOUT.fullmatch(text)
    if match:
        count = match["count"] or ""
        denom = int(count) if count.isdecimal() else UNITS[count]
        # The generic legacy column is not authoritative over explicit payout text.
        if source_field not in (None, "每份分红", "分红方案") and DENOMINATORS.get(source_field) != denom:
            raise ValueError("分红方案与专用单位列冲突")
    else:
        match = SIMPLE.fullmatch(text)
        denom = DENOMINATORS.get(source_field or "")
        if not match or denom is None:
            raise ValueError("分红数值或每份/每十份/每百份单位不明确")
    if not denom:
        raise ValueError("分红份数不能为零")
    amount = Decimal(match["amount"]) / Decimal(denom)
    if not amount.is_finite() or amount <= 0 or not isfinite(float(amount)) or float(amount) <= 0:
        raise ValueError("分红金额必须是正的有限数")
    return amount


def payout_fields(row: pd.Series) -> list[tuple[str, Any]]:
    return [(field, row[field]) for field in PAYOUT_FIELDS if field in row
            and pd.notna(row[field]) and str(row[field]).strip()]


def read_payout(row: pd.Series) -> tuple[str, str, float]:
    fields = payout_fields(row)
    if not fields:
        raise ValueError("缺少分红方案或单位列")
    values = [dividend_amount(value, field) for field, value in fields]
    if len(set(values)) != 1:
        raise ValueError("多列给出的每份分红不一致")
    return fields[0][0], str(fields[0][1]), float(values[0])
