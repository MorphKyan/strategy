"""Daily price bands, not rounding of modelled average/slipped fill prices."""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
import csv
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd

from src.platform_core.bar_contract import numeric_field
from src.platform_core.exchange_calendar import CalendarUnavailableError, next_scheduled_session
from src.platform_core.models import Asset
from src.platform_core.split_observations import (first_cash_price_observation_on_or_after,
                                                      prepare_observations, resolve_split_observation)


_CN_EXCHANGES = {"CN", "SH", "SZ", "SSE", "SZSE", "XSHG", "XSHE"}
_FUNDS = {"etf", "fund", "lof", "qdii"}


def _cn_fund(asset: Asset) -> bool:
    kind = asset.asset_type.lower()
    return asset.exchange.upper() in _CN_EXCHANGES and (kind in _FUNDS or kind.endswith("_etf"))


def _tick(asset: Asset) -> Decimal:
    if asset.price_tick is not None:
        return Decimal(str(asset.price_tick))
    if _cn_fund(asset):
        return Decimal("0.001")
    # RMB A-shares: 0.01. For historical *virtual* index/futures proxies, keep the
    # previous two-decimal convention unless the config declares its own tick.
    return Decimal("0.01")


def _on_grid(value: Decimal, tick: Decimal) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick


def daily_price_limits(asset: Asset, reference_close: float | None) -> tuple[float | None, float | None]:
    """Use the configured ratio and half-up in units of tick (including ticks like 0.05)."""
    if asset.price_limit_pct is None or reference_close is None:
        return None, None
    ref = Decimal(str(reference_close))
    if not ref.is_finite() or ref <= 0:
        raise ValueError(f"Invalid daily price-limit reference for {asset.asset_id}: {reference_close}")
    tick = _tick(asset)
    pct = Decimal(str(asset.price_limit_pct))
    base = _on_grid(ref, tick)
    upper, lower = _on_grid(ref * (1 + pct), tick), _on_grid(ref * (1 - pct), tick)
    if pct > 0:
        # For low-priced securities the band extends by at least one quotation unit.
        upper, lower = max(upper, base + tick), min(lower, base - tick)
    return float(upper), float(max(tick, lower))


def event_paths(config: dict, *, live: bool = False) -> dict[str, Path]:
    """Optional overrides; an explicitly configured source may not silently disappear."""
    paths = {}
    for kind in ("dividends", "splits"):
        path = (config.get("live") or {}).get(f"{kind}_path") if live else None
        path = path or (config.get("data") or {}).get(f"{kind}_csv")
        if path:
            paths[kind] = Path(path).resolve()
    return paths


def load_reference_events(root: Path, paths: dict[str, Path], assets) -> dict:
    """Only the ex-date and per-unit terms, not holder entitlement or settlement."""
    codes = {str(a.code) for a in assets if _cn_fund(a)}
    by_code = defaultdict(list)
    if not codes:
        return by_code
    for kind, date_key, value_key in (("splits", "split_date", "split_ratio"),
                                      ("dividends", "ex_date", "dividend_per_share")):
        path = paths.get(kind, root / f"platform_{kind}.csv")
        if not path.exists() and kind not in paths:
            continue
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = csv.DictReader(handle)
            if not {"code", date_key, value_key} <= set(rows.fieldnames or ()):
                raise ValueError(f"Incomplete {kind} reference-price ledger: {path}")
            seen = set()
            for row in rows:
                code = row["code"].strip()
                if code not in codes:
                    continue
                when, value = date.fromisoformat(row[date_key].strip()), Decimal(row[value_key].strip())
                if ((code, when) in seen or not value.is_finite() or value < 0
                        or (kind == "splits" and value == 0)):
                    raise ValueError(f"Invalid or duplicate {kind} reference event for {code} on {when}")
                seen.add((code, when))
                if value != (1 if kind == "splits" else 0):
                    by_code[code].append((kind, when, value, row))
    return by_code


def _timely(row: dict, day: date) -> bool:
    # A proved announcement may predate our first ingestion. If only a date is
    # known, don't assume information from later on the execution day was available.
    when = row.get("announced_at") or row.get("first_observed_at")
    if not when:
        return True  # legacy economic-event ledger, not proof of a vintage PIT feed
    stamp = pd.Timestamp(when)
    if pd.isna(stamp):
        raise ValueError(f"Invalid reference announcement time: {when!r}")
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert("Asia/Shanghai")
    return stamp.date() < day


def cash_mark_intervals(raw, events) -> tuple[tuple[tuple[date, date | None], ...], tuple[tuple[date, date | None], ...]]:
    """Pending ex-date marks have no known denomination until a trade or independent ex-reference.

    Keep the raw quote untouched. A cash entitlement and an unchanged, stale
    pre-ex quote must not be counted together as a proved account NAV.
    """
    dividends = [(when, value, row) for kind, when, value, row in events if kind == "dividends"]
    if not dividends or raw.empty:
        return (), ()
    prepared = prepare_observations(raw)
    prices = prepared.rows
    official = numeric_field(raw, ("pre_close", "prev_close", "previous_close"), positive=True)
    independent = dict(zip(pd.to_datetime(raw["trade_date"]).dt.date, official))
    pending, intervals = [], []
    for when, _, _ in dividends:
        if when < prices.day.iat[0]:
            continue
        effective = first_cash_price_observation_on_or_after(prepared, when)
        if effective == when:
            continue
        pending.append((when, effective))  # no actual reinvestment price for the factor yet
        # Only a dated independent exchange reference that actually matches the
        # supplied mark (and differs from the old basis) can establish an ex-price
        # in the absence of a trade. A historical pre_close alone is not a license
        # to calculate and install an artificial mark.
        prior = prices[(prices.day < when) & prices.close.notna()]
        intermediate = prices[prices.day >= when]
        if effective is not None:
            intermediate = intermediate[intermediate.day < effective]
        if not prior.empty and not intermediate.empty and intermediate.day.iat[0] == when:
            ref = independent.get(when)
            mark = intermediate.close.iat[0]
            if (pd.notna(ref) and pd.notna(mark) and ref == mark
                    and ref < prior.close.iat[-1]):
                changed = intermediate.loc[intermediate.close.notna() & intermediate.close.ne(ref)]
                if changed.empty:
                    continue
                when = changed.day.iat[0]  # subsequent unproved price change cannot be carried
        intervals.append((when, effective))
    return tuple(pending), tuple(intervals)


def set_price_limits(frame, raw, asset, events) -> int:
    """Only use a single, verified basis at each bar; no inference from its future close."""
    if asset.price_limit_pct is None:
        frame["limit_up"] = frame["limit_down"] = None
        return 0

    official = numeric_field(raw, ("pre_close", "prev_close", "previous_close"), positive=True).reindex(frame.index)
    refs = frame["close"].shift(1)
    dates = frame["date"].tolist()
    affected = defaultdict(list)
    observations = prepare_observations(raw) if events else None
    for kind, when, value, row in events:
        # The split reference day precedes its first verified post-conversion
        # quote. Explicit inactive rows are not an ex-rights observation.
        observation = None
        if kind == "splits":
            observation = resolve_split_observation(observations, when, float(value))
            effective = observation.require_effective_date()
            if effective is None:
                continue
            i = bisect_left(dates, effective)
        else:
            if not dates or when < dates[0]:
                continue  # history begins in the already ex-dividend basis
            effective = first_cash_price_observation_on_or_after(observations, when)
            if effective is None:
                continue
            i = bisect_left(dates, effective)
        if i < len(dates):
            affected[i].append((kind, value, row, observation, when))
    # Yesterday's last observed bar is a valid fallback only if no scheduled
    # session is missing. Unexpected gaps/unknown suspension need an exchange
    # reference; do not infer one from today's OHLC or end-of-day HFQ factor.
    if _cn_fund(asset):
        for i in range(1, len(dates)):
            if (dates[i] - dates[i - 1]).days == 1 or pd.notna(official.iat[i]):
                continue
            try:
                contiguous = next_scheduled_session(dates[i - 1], as_of=dates[i]) == dates[i]
            except CalendarUnavailableError:
                contiguous = False
            if not contiguous:
                refs.iat[i] = float("nan")
    for i, terms in affected.items():
        if pd.notna(official.iat[i]):
            continue
        prior = refs.iat[i]
        reference = None
        if len(terms) == 1:
            kind, value, row, observation, when = terms[0]
            if _timely(row, dates[i]):
                if kind == "dividends" and when == dates[i] and pd.notna(prior):
                    reference = Decimal(str(prior)) - value
                elif (kind == "splits" and row.get("reference_method") == "previous_close_div_ratio"
                      and (row.get("reference_source") or "").strip()):
                    # The same validated old-unit observation as the share
                    # ledger, not an arbitrary stale suspension row; only when
                    # the applicable exchange/fund explicitly gives this method.
                    reference = Decimal(str(observation.previous_close)) / value
        ref = _on_grid(reference, _tick(asset)) if reference is not None else None
        refs.iat[i] = float(ref) if ref is not None and ref > 0 else float("nan")
    refs = official.combine_first(refs)
    frame["valuation_reference_close"] = refs
    missing = refs.isna() & frame["valuation_only_reason"].eq("")
    frame.loc[missing, "valuation_only_reason"] = "missing_price_limit_reference"
    limits = [daily_price_limits(asset, float(ref) if pd.notna(ref) else None) for ref in refs]
    frame["limit_up"] = [band[0] for band in limits]
    frame["limit_down"] = [band[1] for band in limits]
    return int(missing.sum())
