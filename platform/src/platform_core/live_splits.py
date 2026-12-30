"""Frozen live share conversions. A split is an opening share change, never a fill or cash flow."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from decimal import Decimal
from itertools import groupby
from math import isfinite

from .corporate_actions import load_corporate_actions, resolve_split_effective_dates, validate_split_against_prices
from .models import date_str, parse_date

TRADES = {"BUY", "SELL", "INTERNAL_TRANSFER_IN"}


@dataclass(frozen=True)
class Split:
    code: str
    asset_id: str
    split_date: str
    effective_date: str
    ratio: str

    @property
    def key(self):
        return f"{self.code}:{self.split_date}"

    @property
    def factor(self):
        return Decimal(self.ratio)


def _ordered(events):
    result = sorted(events, key=lambda e: (e.effective_date, e.code))
    if len({(e.code, e.effective_date) for e in result}) != len(result):
        raise ValueError("同一标的同一生效日有多条拆分，需先核对企业行为")
    return result


def booked_splits(book):
    events = []
    for key, raw in book.get("splits", {}).items():
        event = Split(**raw)
        if (event.key != key or not event.factor.is_finite() or event.factor <= 0
                or date_str(event.split_date) != event.split_date
                or date_str(event.effective_date) != event.effective_date
                or event.effective_date <= event.split_date):
            raise ValueError(f"已冻结的拆分记录无效：{key}")
        events.append(event)
    return _ordered(events)


def _observations(config, market, code_to_asset, first, last, frozen):
    override = (config.get("live") or {}).get("splits_path")
    if override:
        config = {**config, "data": {**(config.get("data") or {}), "splits_csv": override}}
    unbooked = []
    for row in load_corporate_actions(config, "splits"):
        ref = date_str(row["split_date"])
        if row["code"] not in code_to_asset or ref >= last:
            continue
        key = f"{row['code']}:{ref}"
        if key in frozen:
            if Decimal(str(row["split_ratio"])) != frozen[key].factor:
                raise ValueError(f"{key} 拆分比例与已冻结记录冲突，拒绝重记")
            # Do not infer a different historical effective day from a later market-file revision.
            continue
        unbooked.append(row)
    resolve_split_effective_dates(unbooked, code_to_asset, market, asof=parse_date(last))
    return _ordered(
        Split(row["code"], code_to_asset[row["code"]], date_str(row["split_date"]),
              date_str(row["effective_date"]), str(Decimal(str(row["split_ratio"])).normalize()))
        for row in unbooked if row["effective_date"] and first < date_str(row["effective_date"]) <= last
    )


def _merged(config, market, codes, book, first, last, *, allow_new_after=None):
    """Frozen events survive a missing feed row. A contradictory or late event cannot change closed history."""
    frozen = {event.key: event for event in booked_splits(book) if first < event.effective_date <= last}
    if any(codes.get(event.code) != event.asset_id for event in frozen.values()):
        raise ValueError("已冻结拆分的标的与配置不符")
    new = []
    for event in _observations(config, market, codes, first, last, frozen):
        if allow_new_after is None or event.effective_date <= allow_new_after:
            raise ValueError(f"{event.key} 拆分已跨过账户检查点但没有入账证据，请核对历史；不改写或猜测")
        ok, note = validate_split_against_prices(event.code, event.split_date, float(event.factor), market.data_dir)
        if not ok:
            raise ValueError(f"拆分缺少可核验的前后行情：{note}")
        new.append(event)
    return _ordered([*frozen.values(), *new]), new


def history_splits(config, market, codes, book, first, last):
    return _merged(config, market, codes, book, first, last)[0]


def convert_position(state, event):
    pos = state.positions.get(event.asset_id)
    if pos and pos.quantity:
        quantity = Decimal(str(pos.quantity)) * event.factor
        if quantity != quantity.to_integral_value():
            raise ValueError(f"{event.key} 拆分产生零碎份额，缺少券商折现/舍入证据")
        cost = Decimal(str(pos.cost_basis)) / event.factor
        if not isfinite(float(quantity)) or not isfinite(float(cost)):
            raise ValueError(f"{event.key} 拆分结果超出范围")
        pos.quantity, pos.cost_basis = float(quantity), float(cost)


def advance_splits(config, market, codes, state, asof, nav_rows, ledger_path, *, broker_snapshot=False):
    """Only roll forward from known pre-action state; a broker reconciliation later replaces the result."""
    book = state.live_accounting
    day = date_str(asof)
    anchors = [r["date"] for r in nav_rows] + list(book.get("holdings", {}))
    if state.last_date:
        anchors.append(date_str(state.last_date))
    first = book.setdefault("split_baseline", min(anchors, default=day))
    prior = max([first, *anchors, book.get("splits_through", ""), book.get("processed_through", ""),
                 state.strategy_state.get("_live_strategy_runtime", {}).get("plan_date", "")])
    if day < prior:
        raise ValueError(f"{day} 早于拆分检查点 {prior}，不能回写历史持仓")
    _, new = _merged(config, market, codes, book, first, day, allow_new_after=prior)
    if new:
        affected = {e.code for e in new}
        rows = []
        if ledger_path.exists():
            with ledger_path.open(encoding="utf-8-sig", newline="") as handle:
                rows = [r for r in csv.DictReader(handle) if r["code"] in affected and r["event"] in TRADES]
        if not broker_snapshot and any(prior < r["date"] <= day for r in rows):
            raise ValueError("拆分期间已有未核对的真实成交，请先按券商持仓对账")
        snapshots = book.get("holdings", {})
        anchor = max((stamp for stamp in snapshots if stamp <= prior), default=None)
        if anchor is None:
            raise ValueError("没有可复核的拆分前持仓检查点，请核对券商份额")
        observed = {code: Decimal(str(snapshots[anchor].get(codes[code], 0))) for code in affected}
        history = [s for s in booked_splits(book) if s.code in affected]
        expected = closing_quantities(rows, history, after=anchor, through=prior, initial=observed)
        for code in affected:
            position = state.positions.get(codes[code])
            if expected[code] != Decimal(str(position.quantity if position else 0)):
                raise ValueError(f"{code} 拆分前份额与持仓检查点/真实流水不符，拒绝自动调整")
    for event in _ordered(new):
        convert_position(state, event)
        book.setdefault("splits", {})[event.key] = asdict(event)
    book["splits_through"] = day
    return new


def share_timeline(rows, splits, *, after="", through="9999-12-31", initial=None):
    """Yield closing quantities for change dates. A trade on the ex-date already uses new shares."""
    quantities = dict(initial or {})
    # Sort order is stable for several fills on the same date. Splits precede all fills.
    actions = [(e.effective_date, 0, e.code, e.factor) for e in splits if after < e.effective_date <= through]
    for r in rows:
        if r["event"] not in TRADES:
            continue
        day = date_str(r["date"])
        if after < day <= through:
            q = Decimal(str(r["quantity"]))
            if not q.is_finite() or q <= 0:
                raise ValueError(f"{day} 成交流水数量无效")
            actions.append((day, 1, r["code"], -q if r["event"] == "SELL" else q))
    actions.sort(key=lambda a: (a[0], a[1]))
    for day, changes in groupby(actions, key=lambda a: a[0]):
        for _, is_trade, code, amount in changes:
            prior = quantities.get(code, Decimal(0))
            quantity = prior + amount if is_trade else prior * amount
            if quantity < 0 or (not is_trade and quantity != quantity.to_integral_value()):
                raise ValueError(f"{day} {code} 持仓不足或有无法核对的零碎份额")
            quantities[code] = quantity
        yield day, dict(quantities)


def closing_quantities(rows, splits, **window):
    result = window.get("initial") or {}
    for _, result in share_timeline(rows, splits, **window):
        pass
    return result


def history_quantities(index, ledger, codes, config, market, code_to_asset, book):
    import pandas as pd

    rows = ledger.to_dict("records")
    start = min([date_str(index[0]), *(date_str(r["date"]) for r in rows)])
    stop = date_str(index[-1])
    splits = history_splits(config, market, code_to_asset, book, start, stop)
    changes = iter(share_timeline(rows, splits, through=stop))
    next_row = next(changes, None)
    held = {}
    snapshots = book.get("holdings", {})
    values = []
    for stamp in index:
        day = date_str(stamp)
        while next_row and next_row[0] <= day:
            _, held = next_row
            next_row = next(changes, None)
        if day in snapshots and any(Decimal(str(snapshots[day].get(asset, 0))) != held.get(code, 0)
                                    for code, asset in code_to_asset.items()):
            raise ValueError(f"{day} 拆分及真实流水无法还原已对账持仓")
        values.append([float(held.get(code, 0)) for code in codes])
    return pd.DataFrame(values, index=index, columns=codes)
