"""真实成交的确定性预演与记账，不调用出票、通知或券商接口。"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from src.platform_core.live import LivePortfolio
from src.platform_core.live_ex_prices import require_ex_prices
from src.platform_core.live_splits import advance_splits, booked_splits, closing_quantities
from src.platform_core.live_email import load_daily_history
from src.platform_core.valuation_prices import close_snapshot, decode_valuation_prices
from src.platform_core.live_publication import AccountConflict, FILES, digest, image, publish, read_view, revision

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Trade:
    day: str
    event: str
    code: str
    quantity: str
    price: str
    fee: str
    edit_id: str | None = None


def _number(value, digits, zero=False):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,9}" + (rf"(?:\.[0-9]{{1,{digits}}})?" if digits else ""), value):
        raise ValueError("数值或精度超出范围")
    n = Decimal(value)
    if not zero and not n:
        raise ValueError("数量和单价必须为正数")
    return n


def _has_ticket_artifact(portfolio, day):
    # Even a partial pair is evidence. No need to open or trust its contents.
    for suffix in (".txt", ".csv"):
        try:
            (portfolio.tickets_dir / f"ticket_{day}{suffix}").lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def stage_trade(portfolio, trade, base):
    """Use a private copy, never a real account; revision binds all three originals.

    Only a confirmed buy/sell on an aligned, valued market day, with no later account events, is eligible. Never rebuild or invalidate an issued ticket.
    """
    day = date.fromisoformat(trade.day)
    if day.isoformat() != trade.day or day > datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("需要明确的非未来成交日期")
    allowed = ("BUY", "SELL", "INTERNAL_TRANSFER_IN") if trade.edit_id else ("BUY", "SELL")
    if trade.event not in allowed or trade.code not in portfolio.code_to_asset_id:
        raise ValueError("不支持的成交类型或资产")
    qty, price, fee = _number(trade.quantity, 0), _number(trade.price, 6), _number(trade.fee, 2, True)
    gross = (qty * price).quantize(CENT, rounding=ROUND_HALF_UP)
    if not 0 < gross < 10**12:
        raise ValueError("成交总额超出范围")
    delta = (gross if trade.event == "SELL" else -gross) - fee
    if trade.event == "SELL" and delta < 0:
        raise ValueError("卖出费用大于成交总额")

    if trade.edit_id is not None:
        from .live_trade_edit import stage_edit
        return stage_edit(portfolio, trade, base, (gross,delta))

    with TemporaryDirectory() as tmp:
        stage = LivePortfolio("staged-account", portfolio.config, output_root=Path(tmp))
        stage.portfolio_dir.mkdir()
        if set(base) != set(FILES):
            raise ValueError("需要完整的账本快照")
        for name in FILES:
            (stage.portfolio_dir / name).write_bytes(base[name])
        state = stage._load_state()
        rows = stage._read_real_nav_rows()
        if not state or not rows:
            raise AccountConflict("缺少策略期初余额或净值")
        last = max(row["date"] for row in rows)
        if (trade.day < last or trade.day <= min(row["date"] for row in rows)
                or stage._latest_account_date(state, rows) != last
                or max(state.live_accounting.get("holdings", {}), default="") > trade.day
                or state.live_accounting.get("cash_asof", "") > trade.day):
            raise AccountConflict("不支持回填历史、未对齐估值或重算期初")
        if (state.strategy_state.get("_live_strategy_runtime", {}).get("plan_date") == trade.day
                or _has_ticket_artifact(portfolio, trade.day)):
            state.live_accounting["manual_frozen_plan"] = trade.day
        if any(event.get("record_date") == trade.day
               for event in state.live_accounting.get("dividends", {}).values()):
            raise AccountConflict("当日分红权益已确认，不能回改登记日持仓")
        # Verify the existing accounting evidence before deriving a new generation.
        load_daily_history(stage.config, stage.portfolio_dir, last)
        last_nav = next(row for row in rows if row["date"] == last)
        if abs(Decimal(str(state.cash)) - Decimal(last_nav["cash"])) >= CENT:
            raise AccountConflict("现金状态与净值不一致")
        reader = csv.DictReader(io.StringIO(base["execution_ledger.csv"].decode("utf-8-sig")))
        columns = reader.fieldnames or []
        required = {"date","event","code","quantity","price","gross_amount","fee","cash_delta","external_flow"}
        if not required.issubset(columns) or len(columns) != len(set(columns)):
            raise AccountConflict("缺少标准成交流水列或列名重复")
        ledger = list(reader)
        if any(row["date"] > last or None in row or None in row.values() for row in ledger):
            raise AccountConflict("存在未对齐或无效的流水")
        held = closing_quantities(ledger, booked_splits(state.live_accounting), through=last)
        if any(held.get(code, 0) != Decimal(str(state.positions[a].quantity if a in state.positions else 0))
               for code, a in stage.code_to_asset_id.items()):
            raise AccountConflict("持仓状态与成交流水不一致")
        market = stage._load_data(day)
        advance_splits(stage.config, market, stage.code_to_asset_id, state, day, rows,
                       stage.portfolio_dir / "execution_ledger.csv")
        booked = decode_valuation_prices(last_nav.get("valuation_prices"), stage.code_to_asset_id) if trade.day == last else None
        if booked is not None:
            valuation_prices = booked
            prices = {stage.code_to_asset_id[code]: price for code, price in booked.items()}
        else:
            bars = market.bars_on(day)
            if set(bars) != set(stage.assets):
                raise AccountConflict("缺少成交日完整收盘行情，不允许用成交价代替")
            prices = {a: bar.close for a, bar in bars.items()}
            valuation_prices = close_snapshot(market, day, prices, stage.code_to_asset_id)
        asset_id = stage.code_to_asset_id[trade.code]
        pos = state.position(asset_id)
        old_qty = Decimal(str(pos.quantity))
        new_qty = old_qty + (qty if trade.event == "BUY" else -qty)
        if new_qty < 0:
            raise AccountConflict("可用持仓不足")
        # Same-day record-date entitlements require the post-trade closing position.
        pos.quantity = float(new_qty)
        if trade.event == "BUY":
            pos.cost_basis = float((old_qty * Decimal(str(pos.cost_basis)) + gross + fee) / new_qty)
        if not new_qty:
            del state.positions[asset_id]
        if booked is None:
            require_ex_prices(state.positions, bars, day)
        state.live_accounting.setdefault("holdings", {})[trade.day] = {
            a: p.quantity for a, p in state.positions.items()}
        stage._apply_dividends(state, day)
        cash = Decimal(str(state.cash)) + delta
        if cash < 0:
            raise AccountConflict("可用现金不足")
        state.cash = float(cash)
        state.last_date = day
        path = stage.portfolio_dir / "execution_ledger.csv"
        # Preserve source rows, including BOM, unknown columns and original notes.
        line = io.StringIO(newline="")
        csv.DictWriter(line, fieldnames=columns).writerow(dict(date=trade.day, event=trade.event,
            code=trade.code, quantity=qty, price=price, gross_amount=gross, fee=fee,
            cash_delta=delta, external_flow=0))
        with path.open("ab") as handle:
            if not base[path.name].endswith((b"\n", b"\r")):
                handle.write(b"\n")
            handle.write(line.getvalue().encode("utf-8"))
        total = state.total_value(prices)
        stage._save_valuation(state, day, total, rows, valuation_prices=valuation_prices)
        load_daily_history(stage.config, stage.portfolio_dir, trade.day)
        return image(stage.portfolio_dir), {"revision": revision(base), "gross": str(gross),
            "fee": format(fee, ".2f"), "cash_delta": str(delta), "cash": format(cash, ".2f"),
            "quantity": format(new_qty, "f")}


def preview(portfolio, trade):
    with read_view(portfolio.portfolio_dir):
        files, summary = stage_trade(portfolio, trade, image(portfolio.portfolio_dir))
    return dict(**summary, result_revision=revision(files))


def record_confirmed(portfolio, uid, trade, expected, result_revision):
    """Worker only; replays use the original durable receipt."""
    if not re.fullmatch(r"[0-9a-f]{32}", uid):
        raise ValueError("请求编号无效")
    fingerprint = digest(json.dumps([portfolio.portfolio_id, {k:v for k,v in asdict(trade).items() if v is not None}, expected, result_revision],
                                    sort_keys=True, separators=(",", ":")).encode())

    def build(base):
        # Only this private rebuild is before a durable intent. Never convert
        # errors opening, committing or recovering the journal into rejections.
        try:
            files, _ = stage_trade(portfolio, trade, base)
        except (FileNotFoundError, RuntimeError) as exc:
            raise AccountConflict(f"预演未能完成，未入账：{exc}") from exc
        if revision(files) != result_revision:
            raise AccountConflict("行情、配置或核算结果与预览不符")
        return files

    return publish(portfolio.portfolio_dir, uid, fingerprint, expected, build)
