"""Prove a fund's post-conversion quote basis without treating a stale row as a trade.

A split_date is the reference (old unit) day, not an automatic resumption. The
same evidence rules govern event admission, the position ledger, limits and HFQ.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isclose, isfinite

import pandas as pd

from src.platform_core.bar_contract import LIQUIDITY_ALIASES, PRICE_ALIASES, numeric_field, suspension_flags


OBSERVATION_EVIDENCE_COLUMNS = tuple(
    dict.fromkeys((*LIQUIDITY_ALIASES["volume"], *LIQUIDITY_ALIASES["amount"], "is_suspended"))
)


@dataclass(frozen=True)
class SplitObservation:
    status: str
    reason: str
    previous_date: date | None = None
    effective_date: date | None = None
    previous_close: float | None = None
    effective_close: float | None = None

    def require_effective_date(self) -> date | None:
        if self.status == "unverifiable":
            raise ValueError(f"Split observation unverifiable (拆分价格依据不足或冲突): {self.reason}")
        return self.effective_date


@dataclass(frozen=True)
class PreparedObservations:
    rows: pd.DataFrame
    legacy: bool


def prepare_observations(market: pd.DataFrame | PreparedObservations) -> PreparedObservations:
    """Validate once per projection; keep missing evidence distinct from known inactivity."""
    if isinstance(market, PreparedObservations):
        return market
    if "trade_date" not in market:
        raise ValueError("Split observations need trade_date")
    days = pd.to_datetime(market["trade_date"], errors="raise")
    if days.isna().any() or days.dt.tz is not None or days.ne(days.dt.normalize()).any() or days.duplicated().any():
        raise ValueError("Invalid or duplicate dates in split observations")
    close = numeric_field(market, PRICE_ALIASES["close"], positive=True)
    opening = numeric_field(market, PRICE_ALIASES["open"], positive=True)
    volume = numeric_field(market, LIQUIDITY_ALIASES["volume"])
    amount = numeric_field(market, LIQUIDITY_ALIASES["amount"])
    flags = (suspension_flags(market["is_suspended"]) if "is_suspended" in market
             else pd.Series(pd.NA, index=market.index, dtype="boolean"))
    suspended = flags.eq(True).fillna(False)
    active = volume.gt(0) | amount.gt(0)
    no_volume = volume.eq(0)
    if ((suspended | no_volume) & active).any() or (volume.gt(0) & amount.eq(0)).any():
        raise ValueError("Conflicting suspension/volume/turnover evidence in split observations")
    legacy = not any(name in market for name in OBSERVATION_EVIDENCE_COLUMNS)
    states = pd.Series("unknown", index=market.index)
    states.loc[(active | legacy) & close.notna()] = "observed"
    states.loc[suspended | no_volume] = "inactive"
    observations = pd.DataFrame({"day": days.dt.date, "close": close, "open": opening,
                                 "state": states}).sort_values("day").reset_index(drop=True)
    return PreparedObservations(observations, legacy)


def _first_row_after(observations: pd.DataFrame, event_day: date):
    """Never skip an unknown row to search forward for a convenient price."""
    candidates = observations[(observations.day > event_day) & observations.state.ne("inactive")]
    return None if candidates.empty else candidates.iloc[0]


def first_traded_observation_after(market: pd.DataFrame | PreparedObservations, after_date: date) -> date | None:
    """A quote plus positive trading evidence; explicit zero-volume rows do not qualify."""
    prepared = prepare_observations(market)
    rows, legacy = prepared.rows, prepared.legacy
    row = _first_row_after(rows, pd.Timestamp(after_date).date())
    if row is None:
        return None
    if legacy or row.state != "observed":
        raise ValueError(f"Unverified traded observation on {row.day}; no split ratio validation supplied")
    return row.day


def first_cash_price_observation_on_or_after(market: pd.DataFrame | PreparedObservations, ex_date: date | str) -> date | None:
    """Close used for a cash-reinvestment reference, not proof of an executable fill."""
    rows = prepare_observations(market).rows
    candidates = rows[(rows.day >= pd.Timestamp(ex_date).date()) & rows.state.ne("inactive")]
    if candidates.empty:
        return None
    row = candidates.iloc[0]
    if row.state != "observed":
        raise ValueError(f"Cash ex-date price observation unverifiable on {row.day}: unknown price/trading evidence")
    return row.day


def resolve_split_observation(
    market: pd.DataFrame | PreparedObservations, split_date: date | str, ratio: float, tolerance: float = .15,
) -> SplitObservation:
    """Return the first defensible observed change of unit, never a guessed effective day.

    Historic price-only files without any liquidity or suspension columns can
    corroborate the first post-reference price by its split ratio. A populated
    liquidity schema with unknown observations is *not* that legacy exception.
    The first real post-date observation is the only candidate; never scan past
    an ambiguous quote to find a plausible later price. Explicit no-trade rows
    stay in the valuation history on the old unit until a real quote resumes.
    """
    ratio, tolerance = float(ratio), float(tolerance)
    if not isfinite(ratio) or ratio <= 0 or not isfinite(tolerance) or not 0 <= tolerance < 1:
        raise ValueError("Invalid split ratio or tolerance")
    event_day = pd.Timestamp(split_date).date()
    if pd.isna(event_day):
        raise ValueError("Invalid split reference date")
    prepared = prepare_observations(market)
    rows, legacy = prepared.rows, prepared.legacy
    if rows.empty or event_day < rows.day.iat[0]:
        return SplitObservation("pending", f"{event_day}: split predates available quote history")
    after = _first_row_after(rows, event_day)
    # Determine the last trustworthy OLD-unit quote, even if the reference day
    # itself exists as an exchange/provider zero-volume carry-forward row.
    prior = rows[(rows.day <= event_day) & rows.state.ne("inactive")]
    if prior.empty:
        return SplitObservation("unverifiable", f"{event_day}: no observed pre-split price")
    before = prior.iloc[-1]
    if before.state != "observed":
        return SplitObservation("unverifiable", f"{before.day}: unknown pre-split price/trading evidence")
    # A changed reported close on a known inactive row may already be a
    # denomination restatement (not a trade). Never pretend it is unchanged or
    # mix that unidentified price basis with the old share count in valuation.
    intervening = rows[(rows.day > before.day) & rows.state.eq("inactive")]
    if after is not None:
        intervening = intervening[intervening.day < after.day]
    closes = intervening.close.dropna()
    if not closes.map(lambda value: isclose(value, before.close, rel_tol=1e-12, abs_tol=1e-12)).all():
        return SplitObservation("unverifiable", f"{event_day}: inactive quote changes the unverified pre-split price basis")
    if after is None:
        return SplitObservation("pending", f"{event_day}: no observed post-split trade yet",
                                previous_date=before.day, previous_close=float(before.close))
    if after.state != "observed":
        return SplitObservation("unverifiable", f"{after.day}: unknown post-split price/trading evidence")
    # A daily opening quote, when provided, is stronger evidence of what unit
    # prevailed at the first trade than the eventual intraday closing quote.
    # A close-only research archive can prove the denomination but not a fill.
    observed = float(after.open if pd.notna(after.open) else after.close)
    old_close = float(before.close)
    expected = old_close / ratio
    deviation = abs(observed / expected - 1.0)
    old_deviation = abs(observed / old_close - 1.0)
    # For price-only files, a near-unchanged price cannot establish that a
    # split occurred merely by falling in the broad cross-check tolerance.
    distinguishes = not legacy or ratio == 1 or deviation < old_deviation
    if deviation > tolerance or not distinguishes:
        return SplitObservation(
            "unverifiable",
            f"{event_day}: ratio 1:{ratio} inconsistent with first post-split price on {after.day}; "
            f"previous {old_close}, observed {observed}, expected approximately {expected:.6g} "
            f"(deviation {deviation:.1%})",
        )
    return SplitObservation(
        "confirmed", f"{event_day}: effective on {after.day}, "
        f"{'legacy price-ratio corroboration' if legacy else 'traded-quote evidence'} (deviation {deviation:.1%})",
        previous_date=before.day, effective_date=after.day,
        previous_close=old_close, effective_close=float(after.close),
    )
