"""Read-only comparison of booked entitlements to the latest locally verified terms.

Neither a restated provider event nor the portfolio's aggregate cash proves a
broker correction. This module cannot change a receivable, cash or a NAV row.
"""
import csv
from decimal import Decimal
from math import isfinite
from pathlib import Path

from .live_splits import TRADES, booked_splits, closing_quantities
from .models import date_str


def source_path(config, market_dir):
    override = ((config.get("live") or {}).get("dividends_path")
                or (config.get("data") or {}).get("dividends_csv"))
    path = Path(override) if override else Path(market_dir) / "platform_dividends.csv"
    if override and not path.is_file():
        raise FileNotFoundError(f"Configured dividend file missing: {path}")
    return path


def csv_rows(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def registered_shares(book, ledger, code, asset_id, record):
    snapshots = book.get("holdings", {})
    snapshot = max((stamp for stamp in snapshots if stamp <= record), default=None)
    trades = [r for r in ledger if r["code"] == code and r["event"] in TRADES
              and (snapshot is None or date_str(r["date"]) > snapshot) and date_str(r["date"]) <= record]
    if snapshot is None and not trades:
        return None
    initial = Decimal(str(snapshots[snapshot].get(asset_id, 0))) if snapshot else Decimal(0)
    shares = closing_quantities(trades, [s for s in booked_splits(book) if s.code == code],
                                after=snapshot or "", through=record, initial={code: initial})[code]
    if not shares.is_finite() or shares < 0:
        raise ValueError(f"{record} {code} 登记日持仓无效")
    return shares


def parsed_source(raw):
    code = raw["code"].strip()
    record, ex, pay = (date_str(raw[c].strip()) for c in ("record_date", "ex_date", "payment_date"))
    rate = Decimal(str(raw["dividend_per_share"]))
    if not record <= ex <= pay or not rate.is_finite() or rate < 0 or not isfinite(float(rate)):
        raise ValueError(f"{code} 分红日期顺序错误或每份股息无效")
    return {"code": code, "record_date": record, "ex_date": ex, "payment_date": pay, "rate": rate,
            "key": f"{code}:{record}:{ex}"}


def audit_book(book, src, ledger, code_to_asset, through):
    events = {k: e for k, e in book.get("dividends", {}).items() if e["ex_date"] <= through}
    manual = [r for r in ledger if r["event"] in {"DIVIDEND_RECEIVABLE", "DIVIDEND_PAYMENT"}
              and date_str(r["date"]) <= through]
    if not events and not manual:
        return []
    feed = [parsed_source(r) for r in src if r["code"].strip() in code_to_asset]
    if len({r["key"] for r in feed}) != len(feed):
        raise ValueError("股息源存在重复的代码、登记日和除息日；无法核对单笔权益")
    result = []
    for key, event in sorted(events.items()):
        code, rec_key, ex_key = key.split(":")
        record = event.get("record_date", rec_key)
        ex, pay = event["ex_date"], event["payment_date"]
        old = Decimal(str(event["amount"]))
        held = Decimal(str(event["quantity"])) if "quantity" in event else None
        old_rate = book.get("dividend_basis", {}).get(key)
        if not old.is_finite() or old < 0 or (held is not None and (not held.is_finite() or held < 0)):
            raise ValueError(f"{key} 已入账股息或数量无效")
        out = {"event": key, "booked_dates": [record, ex, pay], "booked_quantity": str(held) if held is not None else None,
               "booked_amount": f"{old:.2f}", "booked_rate": old_rate, "paid": bool(event.get("paid")),
               "source_dates": None, "source_rate": None, "checked_quantity": None, "quantity_evidence": None,
               "manual_comparisons": [],
               "expected_amount": None, "difference": None, "rate_changed": None, "issues": []}
        same_code = [r for r in feed if r["code"] == code]
        exact = [r for r in same_code if r["key"] == key]
        other = [r for r in same_code if r["key"] not in events and
                 (r["record_date"] == record or r["ex_date"] == ex or r["payment_date"] == pay
                  or (not exact and r["record_date"] <= pay and record <= r["payment_date"]))]
        if not exact and not other:
            # Under the existing frozen-source contract absence is not a reversal.
            out["status"] = "source_unavailable"
        elif len(exact) > 1 or len(other) > 1 or (exact and other):
            out["status"] = "review"
            out["issues"].append("存在多个可能对应的公告，不能当作新增股息重复记账")
        else:
            source = (exact or other)[0]
            dates = [source[c] for c in ("record_date", "ex_date", "payment_date")]
            out.update(source_dates=dates, source_rate=str(source["rate"]))
            if dates != out["booked_dates"] or record != rec_key or ex != ex_key:
                out["issues"].append("登记日、除息日或付款日与冻结记录不一致")
            if old_rate is not None:
                out["rate_changed"] = Decimal(str(old_rate)) != source["rate"]
                # Zero holding (or identical cent-rounded entitlement) needs no correction.
                # Report the term change without inventing an account discrepancy.
            checked = registered_shares(book, ledger, code, code_to_asset[code], dates[0])
            if checked is not None:
                out["quantity_evidence"] = "登记日持仓快照或真实流水"
            if checked is None and dates[0] == record:
                out["quantity_evidence"] = "已冻结登记份额" if held is not None else None
                checked = held  # The frozen entitlement itself establishes these shares, not shares on a revised date.
            if checked is None:
                out["issues"].append("缺少登记日份额依据")
            else:
                out["checked_quantity"] = str(checked)
                if held is not None and checked != held:
                    out["issues"].append("登记日份额与已确认权益不一致")
                expected = Decimal(str(round(float(checked) * float(source["rate"]), 2)))  # booking convention
                out.update(expected_amount=f"{expected:.2f}", difference=f"{expected-old:+.2f}")
                if expected != old:
                    out["issues"].append("应付金额与冻结金额不一致")
            out["status"] = "review" if out["issues"] else "matched"
        result.append(out)
    # Older manually confirmed rights may only exist in execution_ledger.csv.
    # Audit the booked rows independently; never convert a source restatement into a cash entry.
    for row in manual:
        code, day = row["code"], date_str(row["date"])
        is_payment = row["event"] == "DIVIDEND_PAYMENT"
        column, idx = ("payment_date", 2) if is_payment else ("ex_date", 1)
        old = Decimal(str(row["gross_amount"]))
        if not old.is_finite() or old < 0:
            raise ValueError(f"{code} 人工分红流水金额无效")
        linked = [r for r in result if r["event"].startswith(code + ":") and r["booked_dates"][idx] == day]
        # Aggregate same-day independent rights only when every amount is known;
        # never assign a single ambiguous broker receipt to several rights.
        if len(linked) == 1:
            prior = linked[0]
            source_amount = prior["expected_amount"]
            manual_difference = f"{Decimal(source_amount)-old:+.2f}" if source_amount is not None else None
            prior["manual_comparisons"].append({"event": row["event"], "date": day, "amount": f"{old:.2f}",
                                                "difference": manual_difference})
            if Decimal(prior["booked_amount"]) != old:
                prior["issues"].append(f"人工{column}流水 {old:.2f} 与冻结记录不符，复核减人工流水 {manual_difference or '未知'}")
                prior["status"] = "review"
            if not is_payment and row.get("quantity") not in (None, ""):
                q = Decimal(str(row["quantity"]))
                if q.is_finite() and q > 0 and prior["booked_quantity"] is not None and q != Decimal(prior["booked_quantity"]):
                    prior["issues"].append("人工应收的登记份额与冻结记录不一致")
                    prior["status"] = "review"
            continue
        booked_dates = [None, None, None]
        booked_dates[idx] = day
        item = dict(event=f"manual/{code}/{row['event']}/{day}", booked_dates=booked_dates,
                    booked_amount=f"{old:.2f}", booked_quantity=None, booked_rate=None,
                    paid=is_payment, source_dates=None, source_rate=None, checked_quantity=None,
                    expected_amount=None, difference=None, rate_changed=None, issues=[])
        candidates = [r for r in feed if r["code"] == code and r[column] == day]
        if len(linked) > 1 or len(candidates) > 1:
            item["status"] = "review"
            item["issues"].append("人工股息流水与多条权益对应，不能自动分摊金额")
        elif not candidates:
            item["status"] = "source_unavailable"
        else:
            source = candidates[0]
            item["source_dates"] = [source[c] for c in ("record_date", "ex_date", "payment_date")]
            item["source_rate"] = str(source["rate"])
            quantity = registered_shares(book, ledger, code, code_to_asset[code], source["record_date"])
            if quantity is None:
                item["issues"].append("人工流水缺少可核对的登记日持仓")
            else:
                exp = Decimal(str(round(float(quantity)*float(source["rate"]),2)))
                item.update(checked_quantity=str(quantity), expected_amount=f"{exp:.2f}", difference=f"{exp-old:+.2f}")
                if exp != old:
                    item["issues"].append("人工分红流水金额与现有来源不符")
                if not is_payment and row.get("quantity") not in (None, ""):
                    q = Decimal(str(row["quantity"]))
                    if q.is_finite() and q > 0:
                        item["booked_quantity"] = str(q)
                        if q != quantity:
                            item["issues"].append("人工应收的登记份额与已核实持仓不符")
            item["status"] = "review" if item["issues"] else "matched"
        result.append(item)
    return result


def require_clear(audit):
    problems = []
    for r in audit:
        if r["status"] == "review":
            problems.append(f"{r['event']} {'已到账' if r['paid'] else '待付'}；冻结{r['booked_amount']}元，"
                            f"复核{r['expected_amount'] or '未知'}，差额{r['difference'] or '未知'}；"
                            f"份额{r['booked_quantity']}→{r['checked_quantity']}；"
                            f"日期{r['booked_dates']}→{r['source_dates']}；" + "、".join(r["issues"]))
    if problems:
        raise ValueError("冻结股息需逐笔人工对账：不能凭总现金推断股息，未更改原始权益、现金和历史净值。"
                         + "；".join(problems))
