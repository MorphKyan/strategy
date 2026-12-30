"""Unadjusted close -> forward-in-time total-return multiplier.

Provider/legacy rows are an immutable prefix. Only the locally derived suffix
is recalculated. Never use a future factor to value a previous trading day.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isclose, isfinite
from pathlib import Path

import numpy as np
import pandas as pd

from src.platform_core import action_quarantine
from src.platform_core.bar_contract import PRICE_ALIASES, numeric_field, validate_cached_identity
from src.platform_core.data_store import write_csv_stable
from src.platform_core.models import Asset
from src.platform_core.storage import archive_bytes, write_json

GENERATED_FACTOR_SOURCE = "corporate_actions"
LEGACY_FACTOR_SOURCE = "legacy_research"
FACTOR_METHOD = "raw-close-reinvested-cash-forward/v2"
_COLUMNS = ["trade_date", "hfq_factor", "source", "updated_at"]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_existing(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=_COLUMNS)
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    if not {"trade_date", "hfq_factor"} <= set(raw) or raw.empty:
        raise ValueError(f"Invalid existing HFQ factor file; original preserved: {path}")
    dates = pd.to_datetime(raw["trade_date"], format="%Y-%m-%d", errors="raise")
    prices = pd.to_numeric(raw["hfq_factor"], errors="raise")
    if (dates.isna().any() or dates.duplicated().any() or not np.isfinite(prices).all() or (prices <= 0).any()):
        raise ValueError(f"Invalid existing HFQ factor observations: {path}")
    raw["trade_date"] = dates.dt.strftime("%Y-%m-%d")
    raw["source"] = raw["source"].replace("", LEGACY_FACTOR_SOURCE) if "source" in raw else LEGACY_FACTOR_SOURCE
    if "updated_at" not in raw:
        raw["updated_at"] = ""
    raw = raw.sort_values("trade_date").reset_index(drop=True)
    derived = raw["source"].eq(GENERATED_FACTOR_SOURCE)
    if (derived.cummax() & ~derived).any():
        raise ValueError(f"Non-contiguous provider factor prefix; manual provenance check needed: {path}")
    return raw


@dataclass
class Projection:
    rows: pd.DataFrame
    applied: int
    revised_from: str | None
    events: dict
    provider_until: str | None


def _source_paths(root: Path, overrides: dict[str, Path] | None = None) -> dict[str, Path]:
    overrides = overrides or {}
    paths = {k: Path(overrides.get(k, root / f"platform_{k}.csv")) for k in ("dividends", "splits")}
    for k, path in paths.items():
        if k in overrides and not path.is_file():
            raise FileNotFoundError(f"Explicit {k} ledger not found: {path}")
    return paths


def _manifest(root: Path, code: str) -> dict | None:
    path = root / f"{code}_hfq_factor.meta.json"
    if not path.is_file():
        return None
    prior = json.loads(path.read_text(encoding="utf-8"))
    side = root / f"{code}_hfq_factor.csv"
    if not isinstance(prior, dict) or not side.is_file() or _sha(side.read_bytes()) != prior.get("factor_sha256"):
        raise ValueError(f"{code}: factor/manifest mismatch; verify archived sources before use")
    if (prior.get("code") != str(code) or prior.get("method") != FACTOR_METHOD
            or not isinstance(prior.get("events"), dict)
            or any(not isinstance(prior["events"].get(k), dict) for k in ("dividends", "splits"))):
        raise ValueError(f"{code}: unsupported or mismatched factor-manifest identity or event history")
    return prior


def _events(paths: dict[str, Path], code: str) -> dict[str, dict[str, float]]:
    result = {}
    for kind, day, value in (("dividends", "ex_date", "dividend_per_share"), ("splits", "split_date", "split_ratio")):
        path = paths[kind]
        result[kind] = {}
        if not path.is_file():
            continue
        table = pd.read_csv(path, dtype={"code": str})
        if not {"code", day, value} <= set(table):
            raise ValueError(f"Invalid corporate-action columns: {path}")
        table = table[table.code.str.strip().str.zfill(6).eq(str(code).zfill(6))]
        dates = pd.to_datetime(table[day], format="%Y-%m-%d", errors="raise")
        vals = pd.to_numeric(table[value], errors="raise")
        if (dates.isna().any() or dates.duplicated().any() or not np.isfinite(vals).all()
                or (vals < 0).any() or (kind == "splits" and (vals == 0).any())):
            raise ValueError(f"Invalid or duplicate corporate actions: {path}")
        result[kind] = dict(sorted(zip(dates.dt.strftime("%Y-%m-%d"), vals.map(float), strict=True)))
    return result


def _effective_day(kind: str, day: str, value: float, market: pd.DataFrame) -> str | None:
    from src.platform_core.split_observations import (
        first_cash_price_observation_on_or_after, resolve_split_observation,
    )
    effective = (first_cash_price_observation_on_or_after(market, day) if kind == "dividends"
                 else resolve_split_observation(market, day, value).require_effective_date())
    return effective.isoformat() if effective is not None else None


def _action_steps(market, prices, events, cutoff, has_anchor):
    """Group by the first executable price, not by count of missed ex-dates.

    Two cash payments earned on the same held units add, not multiply: there
    is no trade/reinvestment between consecutive ex-dates at one reopening.
    """
    from src.platform_core.split_observations import prepare_observations
    prepared = None
    by_index, applied = {}, 0
    for kind, entries in events.items():
        for day, value in entries.items():
            if (value == (1 if kind == "splits" else 0) or day < cutoff
                    or (has_anchor and kind == "dividends" and day == cutoff)):
                continue
            if prepared is None:
                prepared = prepare_observations(market)
            effective = _effective_day(kind, day, value, prepared)
            if effective is None:
                continue
            i = int(prices.index.searchsorted(effective, side="left"))
            if i < len(prices):
                by_index.setdefault(i, {}).setdefault(kind, []).append(value)
                applied += 1
    factors = {}
    for i, terms in by_index.items():
        if "splits" in terms:
            if "dividends" in terms or len(terms["splits"]) > 1:
                raise ValueError(f"Compound actions at {prices.index[i]} need a verified per-share basis")
            factors[i] = terms["splits"][0]
        else:
            raw = prices.iat[i]
            factors[i] = (raw + sum(terms["dividends"])) / raw
    return factors, applied


def _check_previous_events(code, events, paths, previous, anchor):
    for kind in events:
        old = previous.get(kind, {})
        if old and not paths[kind].is_file():
            raise ValueError(f"Missing previously used {kind} ledger; refusing to restate {code}")
        if anchor is not None:
            for day in sorted(set(old) | set(events[kind])):
                in_prefix = day <= anchor if kind == "dividends" else day < anchor
                if in_prefix and old.get(day) != events[kind].get(day):
                    raise ValueError(f"{code}: {kind} on {day} changed in frozen provider factors; "
                                     "reconcile a versioned provider series before use")


def project_factors(code: str, root: Path, market: pd.DataFrame, existing: pd.DataFrame, *,
                    action_paths: dict[str, Path] | None = None) -> Projection:
    """Build the economically restated view in memory, never mutate the input ledgers."""
    paths = _source_paths(root, action_paths)
    events = _events(paths, code)
    generated = existing[existing.source.eq(GENERATED_FACTOR_SOURCE)]
    prefix = existing[existing.source.ne(GENERATED_FACTOR_SOURCE)].copy()
    anchor = None if prefix.empty else str(prefix.trade_date.iat[-1])
    anchor_value = 1.0 if prefix.empty else float(prefix.hfq_factor.iat[-1])
    dates = pd.to_datetime(market["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
    values = pd.to_numeric(market["close"], errors="raise")
    if (dates.isna().any() or dates.duplicated().any() or not np.isfinite(values).all() or (values <= 0).any()):
        raise ValueError(f"Invalid market dates or raw closes; original HFQ preserved: {code}")
    series = pd.Series(values.to_numpy(dtype=float), index=dates).sort_index()
    if not generated.empty and not generated.trade_date.isin(series.index).all():
        raise ValueError(f"Cannot rebuild derived HFQ from partial price history: {code}")
    if not generated.empty and not any(p.is_file() for p in paths.values()):
        raise ValueError(f"Corporate-action ledgers missing; refusing to erase derived HFQ history: {code}")
    # The persisted sidecar/manifest always belongs to the default ledgers. Config
    # overrides are independent read-only projections, never published to that namespace.
    prior = _manifest(root, code)
    if prior is not None:
        _check_previous_events(code, events, paths, prior["events"], anchor)
    elif action_paths and anchor is not None:
        _check_previous_events(code, events, paths, _events(_source_paths(root), code), anchor)
    seg = series if anchor is None else series[series.index > anchor]
    applied = 0
    steps = np.ones(len(seg), dtype=float)
    if not seg.empty:
        computed, applied = _action_steps(market, seg, events, anchor or seg.index[0], anchor is not None)
        for i, step in computed.items():
            steps[i] = step
    if existing.empty and not applied:
        return Projection(existing.copy(), 0, None, events, anchor)
    factors = anchor_value * np.cumprod(steps)
    if not np.isfinite(factors).all() or (factors <= 0).any():
        raise ValueError(f"Invalid or overflowing HFQ series; original preserved: {code}")
    now = _stamp()
    old = generated.set_index("trade_date").to_dict("index")
    records, changed = [], []
    last = None if generated.empty else generated.trade_date.max()
    for day, value in zip(seg.index, factors, strict=True):
        prev = old.get(day)
        if prev is not None and isclose(float(prev["hfq_factor"]), float(value), abs_tol=0, rel_tol=5e-15):
            records.append({"trade_date": day, **prev})
        else:
            if last is not None and day <= last:
                changed.append(day)
            records.append({"trade_date": day, "hfq_factor": repr(float(value)),
                            "source": GENERATED_FACTOR_SOURCE, "updated_at": now})
    # First upgrade of an unversioned local sidecar: a missing ledger is not
    # proof that a historic split or dividend that contributed to it vanished.
    if (changed and prior is None and any(not path.is_file() for path in paths.values())
            and any(not isclose(float(v), anchor_value, rel_tol=5e-15, abs_tol=0)
                    for v in generated["hfq_factor"])):
        raise ValueError(f"{code}: missing source ledger for unversioned non-neutral HFQ history; "
                         "refusing to rewrite prior adjustments")
    parts = ([prefix] if not prefix.empty else []) + ([pd.DataFrame(records)] if records else [])
    rows = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=_COLUMNS)
    return Projection(rows, applied, min(changed) if changed else None, events, anchor)


def _checked_inline_factors(code: str, root: Path, market: pd.DataFrame, *,
                            action_paths: dict[str, Path] | None = None) -> pd.Series | None:
    """Nontrivial inline provider history is authoritative, never overwritten by a series starting at 1."""
    candidates = []
    for column in ("hfq_factor", "adjust_factor", "qfq_factor"):
        if column not in market:
            continue
        value = pd.to_numeric(market[column], errors="raise")
        if not value.dropna().ne(1).any():
            continue  # the neutral factor in standardized unadjusted bars is not an independent source
        if not np.isfinite(value).all() or (value <= 0).any():
            raise ValueError(f"{code}: incomplete or invalid inline provider factors; source verification needed")
        candidates.append(value.astype(float))
    if not candidates:
        return None
    chosen = candidates[0]
    if any(not np.allclose(chosen, other, rtol=1e-10, atol=0) for other in candidates[1:]):
        raise ValueError(f"{code}: conflicting inline factor series")
    days = pd.to_datetime(market["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
    if days.isna().any() or days.duplicated().any():
        raise ValueError(f"{code}: invalid dates for inline factors")
    lookup = pd.DataFrame({"raw": pd.to_numeric(market["close"], errors="raise"), "factor": chosen})
    lookup.index = days
    lookup = lookup.sort_index()
    paths = _source_paths(root, action_paths)
    known = _events(paths, code)
    prior = _manifest(root, code)
    if prior is not None:
        _check_previous_events(code, known, paths, prior["events"], prior.get("immutable_provider_until"))
    if not np.isfinite(lookup.raw).all() or (lookup.raw <= 0).any():
        raise ValueError(f"{code}: invalid raw closes for inline factor reconciliation")
    expected, _ = _action_steps(market, lookup.raw, known, lookup.index[0], False)
    for i, step in expected.items():
        if not i:
            continue  # the origin has no preceding observation against which to verify the ratio
        actual = lookup.factor.iat[i] / lookup.factor.iat[i-1]
        if not isclose(actual, step, rel_tol=1e-6):
            raise ValueError(f"{code}: inline provider factor conflicts with local action on {lookup.index[i]}; "
                             "verify both sources before use")
    side = root / f"{code}_hfq_factor.csv"
    if side.exists():
        older = _read_existing(side).set_index("trade_date")
        old = pd.to_numeric(older.hfq_factor).sort_index().reindex(lookup.index, method="ffill")
        if old.isna().any() or not np.allclose(old, lookup.factor, rtol=1e-8, atol=0):
            raise ValueError(f"{code}: competing inline/sidecar factors disagree; verify both source series")
    return chosen.reset_index(drop=True)


def factor_values_for_read(code: str, root: Path, market: pd.DataFrame, *,
                           action_paths: dict[str, Path] | None = None) -> pd.Series | None:
    """Read-only projection: consumers also see a ledger correction before the next sync."""
    path = root / f"{code}_hfq_factor.csv"
    action_quarantine.check(root, code, action_paths)
    paths = _source_paths(root, action_paths)
    inline = _checked_inline_factors(code, root, market, action_paths=action_paths)
    if inline is not None:
        return inline
    if not path.exists() and not (root / f"{code}_hfq_factor.meta.json").exists() and not any(
            p.is_file() for p in paths.values()):
        return None
    old = _read_existing(path)
    rows = project_factors(code, root, market, old, action_paths=action_paths).rows
    if rows.empty:
        return None
    days = pd.to_datetime(market["trade_date"]).dt.strftime("%Y-%m-%d")
    by_day = pd.to_numeric(rows.set_index("trade_date")["hfq_factor"], errors="raise")
    # Dates before the first trusted sample use the inception factor, never backfill from future dates.
    return by_day.sort_index().reindex(days, method="ffill").fillna(1.0).reset_index(drop=True)


def sync_corporate_action_hfq_factor(code: str, data_dir: str | Path, *, asset: Asset | None = None) -> str:
    root = Path(data_dir)
    market_path = root / f"{code}.csv"
    action_quarantine.check(root, code)
    path = root / f"{code}_hfq_factor.csv"
    if not market_path.exists():
        return f"{code}: market data missing; HFQ factor skipped"
    raw = pd.read_csv(market_path, dtype={k: str for k in ("code", "symbol", "fs_code", "security_code")})
    identity = asset or Asset(asset_id=code, code=code, name=code)
    if str(identity.code) != str(code):
        raise ValueError(f"{code}: factor request does not match the configured security {identity.code}")
    validate_cached_identity(raw, identity)
    if not any(c in raw for c in PRICE_ALIASES["close"]):
        raise ValueError(f"Raw market close missing, refusing adjusted/NAV substitution: {market_path}")
    market = raw.copy()
    market["close"] = numeric_field(raw, PRICE_ALIASES["close"], positive=True, required=True)
    if market.empty:
        return f"{code}: no valid market rows; HFQ factor skipped"
    if _checked_inline_factors(code, root, market) is not None:
        return f"{code}: reconciled non-neutral inline provider factor preserved; no alternate sidecar published"
    old = _read_existing(path)
    view = project_factors(code, root, market, old)
    if view.rows.empty:
        return f"{code}: no applicable local corporate actions; HFQ factor skipped"
    meta = root / f"{code}_hfq_factor.meta.json"
    archive = root / "factor_versions" / str(code)
    original = path.read_bytes() if path.exists() else b""
    prior = json.loads(meta.read_text(encoding="utf-8")) if meta.is_file() else {}
    revision = prior.get("last_restatement")
    if prior and prior.get("factor_sha256") != _sha(original):
        raise ValueError(f"{code}: published factor and manifest digests differ; verify/restore an archived version")
    if view.revised_from:
        fingerprint = _sha(original)
        archive_bytes(archive / f"{fingerprint}.csv", original)
        if meta.is_file():
            original_meta = meta.read_bytes()
            archive_bytes(archive / f"{_sha(original_meta)}.json", original_meta)
        revision = {"from": view.revised_from, "previous_sha256": fingerprint, "restated_at": _stamp()}
    if not old.empty and not view.rows.source.eq(GENERATED_FACTOR_SOURCE).any():
        changed = False  # do not rewrite/retag an authoritative, unmarked, provider-only series
    else:
        changed = write_csv_stable(path, view.rows, key_column="trade_date")
    manifest = {"method": FACTOR_METHOD, "code": str(code), "factor_sha256": _sha(path.read_bytes()),
                "events": view.events, "immutable_provider_until": view.provider_until, "last_restatement": revision}
    if prior != manifest:
        write_json(meta, manifest)
    if view.revised_from:
        return f"{code}: HFQ restated from {view.revised_from}; previous version archived"
    if not changed:
        return f"{code}: existing provider/research HFQ factor preserved (unchanged)"
    verb = "updated" if old.empty else "extended"
    return f"{code}: {verb} corporate-action HFQ ({view.applied} new events in derived segment)"
