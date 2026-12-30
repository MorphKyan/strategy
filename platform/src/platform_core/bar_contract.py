"""Validate exchange-traded prices, independently of NAV and adjustment factors."""
from __future__ import annotations

import re
from math import isfinite

import pandas as pd


# Canonical *traded* prices. Adjusted series and fund NAVs are never substitutes.
PRICE_ALIASES = {
    "open": ("open", "open_price", "开盘价", "开盘"),
    "high": ("high", "high_price", "最高价", "最高"),
    "low": ("low", "low_price", "最低价", "最低"),
    "close": ("close", "close_price", "收盘价", "收盘"),
}
LIQUIDITY_ALIASES = {"volume": ("volume", "vol", "成交量"), "amount": ("amount", "turnover", "成交额")}
ETF_TYPES = {"etf", "commodity_etf", "qdii_etf"}


def numeric_field(frame, aliases, *, positive=False, required=False) -> pd.Series:
    """Coalesce sparse legacy schemas, but never choose between conflicting quotes."""
    result = pd.Series(float("nan"), index=frame.index, dtype=float)
    for name in aliases:
        if name not in frame:
            continue
        values = pd.to_numeric(frame[name], errors="raise").astype(float)
        observed = values.dropna()
        if not observed.map(isfinite).all() or (observed < 0).any() or (positive and observed.eq(0).any()):
            raise ValueError(f"Invalid {name}: observed values must be finite and {'positive' if positive else 'nonnegative'}")
        conflict = result.notna() & values.notna() & result.ne(values)
        if conflict.any():
            raise ValueError(f"Conflicting {aliases[0]} aliases at row {conflict[conflict].index[0]}")
        result = result.fillna(values)
    if required and result.isna().any():
        raise ValueError(f"Missing {aliases[0]} observations; existing history was preserved.")
    return result


def check_ohlc(frame):
    for field in ("open", "close"):
        if (frame[field].lt(frame["low"]) | frame[field].gt(frame["high"])).any():
            raise ValueError(f"Inconsistent OHLC: {field} outside low..high")
    if frame["low"].gt(frame["high"]).any():
        raise ValueError("Inconsistent OHLC: low exceeds high")


def _tokens(values):
    # Pydantic HistoricalData.model_dump() returns str-enum members, not their display repr.
    return {str(getattr(v, "value", v)).strip().lower() for v in values.dropna().unique()}


def _require_token(frame, fields, allowed, label, *, required=False):
    found = False
    for name in fields:
        if name in frame:
            found = True
            if frame[name].isna().any() or not _tokens(frame[name]) <= allowed:
                raise ValueError(f"Missing or conflicting ETF {label}: {name}")
    if required and not found:
        raise ValueError(f"Missing ETF {label}")


def _split_symbol(value):
    text = str(value).strip().upper()
    if match := re.fullmatch(r"(\d{6})(?:\.(SH|SZ))?", text):
        return match[1], match[2]
    if match := re.fullmatch(r"(SH|SZ)\.?(\d{6})", text):
        return match[2], match[1]
    raise ValueError(f"Invalid mainland ETF symbol: {text!r}")


_SYMBOL_FIELDS = ("code", "symbol", "fs_code", "security_code", "ticker")
_VENUE_FIELDS = ("market", "exchange", "venue", "exchange_code")
_VENUES = {"sh": "SH", "sse": "SH", "xshg": "SH", "sz": "SZ", "szse": "SZ", "xshe": "SZ"}


def _venue(value):
    token = str(getattr(value, "value", value)).lower().strip()
    if token not in _VENUES:
        raise ValueError(f"Unknown mainland exchange: {value!r}")
    return _VENUES[token]


def _family_venue(symbol):
    # Supported *trading* code families, not LOFs / index / subscription codes.
    if symbol.startswith(("158", "159")):
        return "SZ"
    if symbol.startswith(("510", "511", "512", "513", "515", "516", "517", "518", "520", "56", "588", "589")) and symbol.endswith("0"):
        return "SH"
    return None


def etf_identity(asset, *, require_trading_code=True):
    """Resolve config fields independently, including canonical asset_id when exchange='CN'."""
    symbol, suffix = _split_symbol(asset.code)
    family = _family_venue(symbol)
    venues = {v for v in (suffix, family) if v}
    if str(asset.exchange).strip().upper() != "CN":
        venues.add(_venue(asset.exchange))
    if ":" in asset.asset_id:
        kind, key = asset.asset_id.split(":", 1)
        if kind.upper().startswith("CN_"):
            if kind.upper() not in {"CN_ETF", "CN_QDII_ETF", "CN_COMMODITY_ETF"}:
                raise ValueError(f"Configured asset_type conflicts with asset_id {asset.asset_id!r}")
            id_symbol, id_venue = _split_symbol(key)
            if id_symbol != symbol:
                raise ValueError(f"Configured code conflicts with ETF asset_id {asset.asset_id!r}")
            if id_venue:
                venues.add(id_venue)
    if len(venues) > 1:
        raise ValueError(f"Conflicting configured ETF exchange, code or asset_id: {asset.asset_id}")
    if require_trading_code and (asset.asset_type.lower() not in ETF_TYPES or not family):
        raise ValueError(f"No verified mainland ETF contract for {asset.code!r} ({asset.asset_type})")
    return symbol, next(iter(venues), None)


def _identity_rows(frame, symbol, venue, *, strict):
    """Reject every known contradiction; count locally retained rows without independent identity."""
    codes = [k for k in _SYMBOL_FIELDS if k in frame]
    markets = [k for k in _VENUE_FIELDS if k in frame]
    fields = codes + markets
    if not fields:
        if strict:
            raise ValueError("Missing ETF code/symbol in returned bars")
        return len(frame)
    missing = 0
    # Most histories contain a single distinct security identity. Check all combinations
    # (not just the first row) without a Python loop over every bar in a long history.
    groups = frame[fields].fillna("").value_counts(sort=False)
    for values, count in groups.items():
        if not isinstance(values, tuple):
            values = (values,)
        tokens = dict(zip(fields, values))
        has_symbol, venues = False, set()
        for key, value in tokens.items():
            if not str(value).strip():
                if strict:
                    raise ValueError(f"Missing ETF {key}")
                continue
            if key in codes:
                n, v = _split_symbol(value)
                if n != symbol:
                    raise ValueError(f"Unexpected ETF {key}: {value!r}, expected {symbol}")
                has_symbol = True
                if v:
                    venues.add(v)
            else:
                venues.add(_venue(value))
        if len(venues) > 1 or (venue and venues and venue not in venues):
            raise ValueError(f"Cached/provider ETF code/market conflict for {symbol}: {sorted(venues)} vs {venue}")
        if not (has_symbol and venues and venue):
            if strict:
                raise ValueError(f"Missing independently bound ETF code/exchange for {symbol}")
            missing += int(count)
    return missing


def etf_contract(raw, asset):
    """Validate all supplied identifiers/metadata, never set a missing symbol from a request."""
    symbol, venue = etf_identity(asset)
    _identity_rows(raw, symbol, venue, strict=True)
    _require_token(raw, ("asset_type", "security_type"), {asset.asset_type.lower(), "etf"}, "asset_type")
    _require_token(raw, ("adjustment", "adjust", "price_basis"), {"none", "raw", "unadjusted"}, "adjustment", required=True)
    _require_token(raw, ("data_source",), {"eastmoney:raw", "tencent:raw", "eastmoney"}, "raw provider", required=True)
    providers = _tokens(raw["data_source"])
    if len(providers) != 1:
        raise ValueError("Mixed ETF data sources in one provider response")
    provider = next(iter(providers))
    # Finshare 2.1 HistoricalData (Eastmoney fqt=0) has no asset_type/unit
    # fields; the bound instrument and the audited provider's wire contract
    # supply them. In particular Tencent's generic NONE path actually sends qfq.
    _require_token(raw, ("volume_unit",), {"lot_100", "lots_100", "手"}, "volume unit")
    _require_token(raw, ("amount_unit", "currency"), {"cny", "元"}, "amount unit")
    _require_token(raw, ("price_unit",), {"cny/unit", "cny/share", "元/份"}, "price unit")
    if any(k in raw for k in ("hfq_factor", "qfq_factor")):
        raise ValueError("Unexpected adjusted factor in raw ETF bars")
    for name in ("adjust_factor", "adjustment_factor"):
        if name in raw and not numeric_field(raw, (name,), positive=True, required=True).eq(1).all():
            raise ValueError(f"Non-neutral {name} in raw ETF bars")
    return f"{symbol}.{venue}", provider


def raw_etf_frame(raw, asset, start, end):
    symbol, provider = etf_contract(raw, asset)
    out = pd.DataFrame(index=raw.index)
    date_col = next((col for col in ("trade_date", "date", "datetime", "日期") if col in raw), None)
    if date_col is None:
        raise ValueError("Missing ETF trade_date")
    dates = pd.to_datetime(raw[date_col].astype(str), errors="raise")
    if dates.isna().any() or dates.dt.tz is not None or dates.ne(dates.dt.normalize()).any():
        raise ValueError("Invalid ETF daily trade_date")
    if not dates.between(pd.Timestamp(start), pd.Timestamp(end)).all():
        raise ValueError("ETF trade_date outside requested dates")
    out["trade_date"] = dates.dt.strftime("%Y-%m-%d")
    if out["trade_date"].duplicated().any():
        raise ValueError("Duplicate ETF trade_date; ambiguous provider history rejected")
    for name, aliases in PRICE_ALIASES.items():
        out[name] = numeric_field(raw, aliases, positive=True, required=True)
    check_ohlc(out)
    out["volume"] = numeric_field(raw, LIQUIDITY_ALIASES["volume"], required=True)
    out["amount"] = numeric_field(raw, LIQUIDITY_ALIASES["amount"])
    if (out["volume"].eq(0) & out["amount"].gt(0)).any():
        raise ValueError("Zero-volume ETF bar contradicts positive amount")
    if provider == "tencent:raw" and out["amount"].notna().any():
        raise ValueError("Tencent raw day arrays have no documented CNY turnover")
    source = f"finshare:{provider}"
    out = out.assign(adjust_factor=1.0, source=source, symbol=symbol, asset_type=asset.asset_type.lower(),
                     adjustment="none", price_unit="CNY/unit", volume_unit="lot_100", amount_unit="CNY",
                     amount_source=out["amount"].map(lambda a: source if pd.notna(a) else None))
    ref_cols = ("pre_close", "prev_close", "previous_close")
    if any(k in raw for k in ref_cols):
        out["pre_close"] = numeric_field(raw, ref_cols, positive=True)
    if "is_suspended" in raw:
        out["is_suspended"] = suspension_flags(raw["is_suspended"])
        if (out["is_suspended"].eq(True) & out["volume"].gt(0)).any():
            raise ValueError("Suspended ETF bar contradicts positive volume")
    return out.sort_values("trade_date").reset_index(drop=True)


def suspension_flags(values):
    def parse(v):
        if pd.isna(v):
            return pd.NA
        token = str(v).strip().lower()
        if token in {"true", "1", "1.0"}:
            return True
        if token in {"false", "0", "0.0"}:
            return False
        raise ValueError(f"Invalid is_suspended status: {v!r}")
    return values.map(parse).astype("boolean")


def validate_cached_identity(frame, asset):
    """Return the number of rows without proved identity. An explicit mismatch is fatal."""
    kind = asset.asset_type.lower()
    accepted = {kind, "etf"} if kind in ETF_TYPES else {kind}
    for key in ("asset_type", "security_type"):
        if key in frame and not _tokens(frame[key]) <= accepted:
            raise ValueError(f"Unexpected cached {key} for {asset.asset_id}")
    if kind not in ETF_TYPES:
        return 0
    for key, allowed in (("adjustment", {"none", "raw", "unadjusted"}), ("adjust", {"none", "raw", "unadjusted"}),
                         ("price_basis", {"none", "raw", "unadjusted"}), ("price_unit", {"cny/unit"}),
                         ("volume_unit", {"lot_100"}), ("amount_unit", {"cny"})):
        if key in frame and not _tokens(frame[key]) <= allowed:
            raise ValueError(f"Unverified cached {key} for {asset.asset_id}")
    if not re.fullmatch(r"(?:[0-9]{6}(?:\.(?:SH|SZ))?|(?:SH|SZ)\.?[0-9]{6})", str(asset.code).upper()):
        return 0  # local simulated symbols: not upstream mainland ETF code families
    symbol, venue = etf_identity(asset, require_trading_code=False)
    unverified = _identity_rows(frame, symbol, venue, strict=False)
    for key in ("source", "data_source"):
        if key not in frame:
            continue
        source = _tokens(frame[key])
        if source & {"tencent", "finshare:tencent"}:
            raise ValueError(f"Unverified Tencent adjustment for {asset.asset_id}; reimport verified raw bars")
        if source & {"chinabond_official", "sina_futures", "sina_index"}:
            raise ValueError(f"Non-ETF cached source for {asset.asset_id}")
    return unverified
