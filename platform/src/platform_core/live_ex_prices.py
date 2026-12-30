"""A cum-dividend carry-forward is not a price for ex-dividend shares plus a receivable."""
from .valuation_prices import decode_valuation_prices


def blocked_assets(positions, bars):
    return [a for a,p in positions.items() if p.quantity > 0
            and getattr(bars.get(a), "valuation_only_reason", None) == "unverified_ex_price"]


def require_ex_prices(positions, bars, day):
    blocked = blocked_assets(positions,bars)
    if blocked:
        raise ValueError(f"{day} {', '.join(blocked)} 停牌除息后缺少已核实的除权价格，"
                         "不能用旧收盘价加应收/已付股息；本次不估值或出票")


def verified_same_day(state, row, code_to_asset):
    if not row or row.get("valuation_prices_status", "") not in ("", "verified"):
        return False
    booked = decode_valuation_prices(row.get("valuation_prices"), code_to_asset)
    if booked is None:
        return False
    prices = {code_to_asset[c]:v for c,v in booked.items()}
    value = state.total_value(prices)
    return (abs(state.cash-float(row["cash"])) <= .00500001
            and abs((value-state.cash)-float(row["positions_value"])) <= .00500001
            and abs(value-float(row["total_value"])) <= .00500001)


def ex_mask(market, assets, index):
    import pandas as pd
    probe = getattr(market, "is_unverified_ex_mark", None)
    if probe is not None:
        return pd.DataFrame({a.code: [probe(a.asset_id,stamp.date()) for stamp in index] for a in assets}, index=index)
    rows = []
    for stamp in index:
        bars = market.bars_on(stamp.date())
        rows.append([getattr(bars.get(a.asset_id), "valuation_only_reason", None) == "unverified_ex_price"
                     for a in assets])
    return pd.DataFrame(rows, index=index, columns=[a.code for a in assets])
