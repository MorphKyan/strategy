from __future__ import annotations

from bisect import bisect_left, bisect_right
from copy import copy
from datetime import date
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from src.platform_core.bar_contract import LIQUIDITY_ALIASES, PRICE_ALIASES, check_ohlc, numeric_field, suspension_flags, validate_cached_identity
from src.platform_core.data_store import CLOSE_COLUMNS, DataQualityReport, MarketDataStore, assets_from_config, validate_market_dates
from src.platform_core.hfq_factors import factor_values_for_read
from src.platform_core.exchange_calendar import is_month_end_session
from src.platform_core.models import Asset, Bar, parse_date
from src.platform_core.price_limits import event_paths, load_reference_events, set_price_limits, cash_mark_intervals
from src.platform_core.runtime_config import market_data_dir
from src.platform_core.split_observations import (OBSERVATION_EVIDENCE_COLUMNS, first_traded_observation_after,
                                                      resolve_split_observation)


PRICE_COLUMNS = {**PRICE_ALIASES, **LIQUIDITY_ALIASES}


def _first_column(frame: pd.DataFrame, candidates: list[str]) -> str | None:
    for column in candidates:
        if column in frame.columns:
            return column
    return None


class LocalCsvBarData:
    def __init__(self, data_dir: str | Path, assets: Iterable[Asset], start_date: str | None = None,
                 end_date: str | None = None, *, price_action_paths: dict[str, Path] | None = None):
        self.data_dir = Path(data_dir)
        self.price_action_paths = dict(price_action_paths or {})
        self._event_version = self._event_digests()
        self.assets = {asset.asset_id: asset for asset in assets}
        self.quality = DataQualityReport()
        self.real_bar_dates: dict[str, list[date]] = {}
        self._split_market: dict[str, pd.DataFrame] = {}
        self._unverified_ex_marks: dict[str, tuple[tuple[date, date | None], ...]] = {}
        self._reference_events = load_reference_events(self.data_dir, self.price_action_paths, self.assets.values())
        self._full_frames = self._load_frames()
        self.assert_event_version()
        full_dates = [set(dates) for dates in self.real_bar_dates.values()]
        self.full_common_dates = tuple(sorted(set.intersection(*full_dates))) if full_dates else ()
        self._full_adj_close = pd.DataFrame({
            asset_id: frame["adj_close"] for asset_id, frame in self._full_frames.items()
        }).sort_index()
        self._full_acc_nav = pd.DataFrame({
            asset_id: frame.get("acc_nav", frame["adj_close"]) for asset_id, frame in self._full_frames.items()
        }).sort_index()
        self._set_window(start_date, end_date)

    def _event_digests(self) -> tuple:
        files = (self.price_action_paths.get(k, self.data_dir / f"platform_{k}.csv")
                 for k in ("dividends", "splits"))
        return tuple(sha256(p.read_bytes()).hexdigest() if p.is_file() else None for p in files)

    def assert_event_version(self) -> None:
        if self._event_digests() != self._event_version:
            raise ValueError("Corporate-action inputs changed after this market snapshot; reload before valuation.")

    def with_window(self, start_date: str | None = None, end_date: str | None = None) -> LocalCsvBarData:
        """Reuse validated quotes with a separate calendar for each run."""
        window = copy(self)
        window._set_window(start_date, end_date)
        return window

    def _set_window(self, start_date: str | None, end_date: str | None) -> None:
        self.start_date = parse_date(start_date) if start_date else None
        self.end_date = parse_date(end_date) if end_date else None
        self.frames = {
            asset_id: frame.loc[self.start_date:self.end_date].copy()
            for asset_id, frame in self._full_frames.items()
        }
        self._aligned_adj_close = self._full_adj_close.loc[self.start_date:self.end_date]
        self._aligned_acc_nav = self._full_acc_nav.loc[self.start_date:self.end_date]
        self.calendar = self._aligned_adj_close.index.to_list()

    def common_dates(self) -> tuple[date, ...]:
        low = bisect_left(self.full_common_dates, self.start_date) if self.start_date else 0
        high = bisect_right(self.full_common_dates, self.end_date) if self.end_date else len(self.full_common_dates)
        return self.full_common_dates[low:high]

    def get_price_frame(self, universe: list[str], end_date: date, use_nav: bool = False) -> pd.DataFrame | None:
        if not universe:
            return pd.DataFrame()
        if not all(asset_id in self.frames for asset_id in universe):
            return None
        df = self._aligned_acc_nav if use_nav else self._aligned_adj_close
        return df.loc[df.index <= end_date, universe].dropna()

    def _load_frames(self) -> dict[str, pd.DataFrame]:
        frames: dict[str, pd.DataFrame] = {}
        for asset in self.assets.values():
            path = self.data_dir / f"{asset.code}.csv"
            if not path.exists():
                raise FileNotFoundError(f"Market data file not found for {asset.asset_id}: {path}")
            raw = pd.read_csv(path, dtype={"code": str, "symbol": str, "fs_code": str, "security_code": str})
            unverified = validate_cached_identity(raw, asset)
            if unverified:
                self.quality.notes.append(f"{asset.asset_id}: {unverified} legacy rows with unverified code/exchange.")
            if "trade_date" not in raw.columns:
                raise ValueError(f"`trade_date` column is required in {path}")

            raw["trade_date"] = pd.to_datetime(raw["trade_date"]).dt.date
            raw = raw.sort_values("trade_date").reset_index(drop=True)
            if raw["trade_date"].isna().any():
                raise ValueError(f"Missing trade_date rows in {path}")
            if raw["trade_date"].duplicated().any():
                raise ValueError(f"Duplicate trade_date rows in {path}")
            factor_col = _first_column(raw, ["hfq_factor", "adjust_factor", "qfq_factor"])
            close_col = _first_column(raw, PRICE_COLUMNS["close"])
            if close_col is None:
                raise ValueError(f"No close price column found in {path}")
            # Project locally derived factors from today's event version; frozen external
            # factors (including nontrivial inline history) remain independently sourced.
            close = numeric_field(raw, PRICE_ALIASES["close"], positive=True)
            factor_input = pd.DataFrame({"trade_date": raw["trade_date"], "close": close})
            for name in ("hfq_factor", "adjust_factor", "qfq_factor",
                         *PRICE_ALIASES["open"], *OBSERVATION_EVIDENCE_COLUMNS):
                if name in raw:
                    factor_input[name] = raw[name]
            self._split_market[asset.asset_id] = factor_input
            sidecar_factor = factor_values_for_read(asset.code, self.data_dir, factor_input,
                                                   action_paths=self.price_action_paths)
            if sidecar_factor is not None:
                factor = sidecar_factor
                self.quality.notes.append(f"{asset.asset_id}: using sidecar HFQ factor.")
            elif factor_col:
                factor = raw[factor_col].fillna(1.0)
            else:
                factor = 1.0
                self.quality.notes.append(f"{asset.asset_id}: no adjustment factor column or sidecar; using raw prices.")
            factor = pd.to_numeric(factor, errors="raise")
            factor_values = factor if isinstance(factor, pd.Series) else pd.Series([factor])
            if (factor_values <= 0).any() or not factor_values.map(isfinite).all():
                raise ValueError(f"Invalid adjustment factors in {path}; factors must be finite and positive.")

            normalized = pd.DataFrame({"date": raw["trade_date"]})
            normalized["close"] = close
            for field_name in ("open", "high", "low"):
                prices = numeric_field(raw, PRICE_ALIASES[field_name], positive=True)
                # A close-only published index is a *virtual* research series, never an ETF fill.
                normalized[field_name] = prices.fillna(close) if asset.asset_type == "index" else prices
            check_ohlc(normalized)
            normalized["adj_close"] = close * factor
            if "acc_nav" in raw.columns:
                normalized["acc_nav"] = pd.to_numeric(raw["acc_nav"], errors="raise")
            for field_name, aliases in LIQUIDITY_ALIASES.items():
                normalized[field_name] = numeric_field(raw, aliases)
            status = (suspension_flags(raw["is_suspended"]).fillna(False) if "is_suspended" in raw
                      else pd.Series(False, index=raw.index))
            if (status & normalized["volume"].gt(0)).any():
                raise ValueError(f"Conflicting suspension and volume in {path}")
            normalized["is_suspended"] = status
            reason = pd.Series("", index=raw.index)
            if asset.asset_type != "index":
                reason.loc[normalized[["open", "high", "low"]].isna().any(axis=1)] = "incomplete_ohlc"
                if asset.asset_type != "futures":
                    reason.loc[normalized["volume"].eq(0)] = "zero_volume"
                    reason.loc[normalized["volume"].isna()] = "unknown_volume"
            normalized["valuation_only_reason"] = reason
            if (reason.ne("") & ~status).any():
                self.quality.notes.append(f"{asset.asset_id}: incomplete or zero-volume bars are valuation-only.")

            normalized = normalized.sort_values("date").dropna(subset=["close"])
            self.real_bar_dates[asset.asset_id] = normalized["date"].tolist()

            normalized["valuation_reference_close"] = numeric_field(
                raw, ("pre_close", "prev_close", "previous_close"), positive=True).reindex(normalized.index)
            events = self._reference_events.get(asset.code, ())
            missing_refs = set_price_limits(normalized, raw, asset, events)
            pending, self._unverified_ex_marks[asset.asset_id] = cash_mark_intervals(raw, events)
            for start, stop in pending:
                invalid = normalized["date"].ge(start)
                if stop is not None:
                    invalid &= normalized["date"].lt(stop)
                # Cash has no reinvestment price yet; even a verified inactive
                # ex-mark cannot stand for a traded observation in HFQ signals.
                normalized.loc[invalid, "adj_close"] = float("nan")
            for start, stop in self._unverified_ex_marks[asset.asset_id]:
                invalid = normalized["date"].ge(start)
                if stop is not None:
                    invalid &= normalized["date"].lt(stop)
                normalized.loc[invalid, "valuation_only_reason"] = "unverified_ex_price"
            if missing_refs:
                self.quality.notes.append(f"{asset.asset_id}: {missing_refs} rows without a verified price-limit reference.")
            frames[asset.asset_id] = normalized.set_index("date", drop=False)
        validate_market_dates({asset_id: dates[-1] if dates else None
                               for asset_id, dates in self.real_bar_dates.items()}, date.today())
        return frames

    def is_unverified_ex_mark(self, asset_id: str, current_date: date) -> bool:
        return any(start <= current_date and (stop is None or current_date < stop)
                   for start, stop in self._unverified_ex_marks.get(asset_id, ()))

    def bars_on(self, current_date: date) -> dict[str, Bar]:
        bars: dict[str, Bar] = {}
        for asset_id, frame in self.frames.items():
            if current_date in frame.index:
                row = frame.loc[current_date]
                bars[asset_id] = Bar(
                    date=current_date,
                    asset_id=asset_id,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    amount=float(row["amount"]) if pd.notna(row["amount"]) else None,
                    limit_up=float(row["limit_up"]) if pd.notna(row["limit_up"]) else None,
                    limit_down=float(row["limit_down"]) if pd.notna(row["limit_down"]) else None,
                    is_suspended=bool(row["is_suspended"]),
                    valuation_only_reason=row["valuation_only_reason"] or None,
                    valuation_reference_close=(float(row["valuation_reference_close"])
                                               if pd.notna(row["valuation_reference_close"]) else None),
                )
                continue

            prior_index = frame.index.searchsorted(current_date, side="left") - 1
            if prior_index >= 0:
                last = frame.iloc[prior_index]
                close = float(last["close"])
                bars[asset_id] = Bar(
                    date=current_date,
                    asset_id=asset_id,
                    open=float("nan"),
                    high=float("nan"),
                    low=float("nan"),
                    close=close,
                    valuation_only_reason=("unverified_ex_price" if self.is_unverified_ex_mark(asset_id, current_date)
                                           else "missing_market_bar"),
                    valuation_reference_close=close,
                )
        return bars

    def first_bar_date_after(self, asset_id: str, after_date: date, split_ratio: float | None = None,
                             *, asof: date | str | None = None) -> date | None:
        """First confirmed traded price after the reference day, not a stale or unknown row.

        Resolve against the complete validated snapshot, not a clipped backtest
        window: a pre-window share conversion must not be reapplied on its first day.
        Legacy price-only research needs the stated split ratio to corroborate its unit.
        """
        market = self._split_market.get(asset_id)
        if market is None:
            return None
        if asof is not None:
            market = market.loc[market.trade_date <= parse_date(asof)]
        if split_ratio is None:
            return first_traded_observation_after(market, after_date)
        return resolve_split_observation(market, after_date, split_ratio).require_effective_date()

    def is_month_end(self, current_date: date) -> bool:
        return current_date in self._aligned_adj_close.index and is_month_end_session(current_date)


def load_backtest_market(config: dict[str, Any]) -> LocalCsvBarData:
    assets = assets_from_config(config.get("assets", []))
    if not assets:
        raise ValueError("At least one asset is required.")
    directory = market_data_dir(config)
    sync_report = None
    if (config.get("data") or {}).get("fetch", False):
        # The research end date does not cap the freshness check.
        start = (config.get("backtest") or {}).get("start_date")
        sync_report = MarketDataStore(directory).sync_assets(assets, start=start, end=None, fetch=True)
    market = LocalCsvBarData(directory, assets, price_action_paths=event_paths(config))
    if sync_report is not None:
        market.quality.notes.extend(sync_report.notes)
    return market
