"""Account-level units use end-of-day external flows. A zero-capital interval is not a return."""
from decimal import Decimal, InvalidOperation


def recompute_unit_chain(rows):
    units, price = Decimal(0), Decimal(1)
    for i, row in enumerate(rows):
        day = row["date"]
        try:
            total = Decimal(str(row["total_value"]))
            flow = Decimal(str(row.get("external_flow") or 0))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"{day} 估值或申赎金额无效") from exc
        if not total.is_finite() or not flow.is_finite() or total < 0:
            raise ValueError(f"{day} 估值总额必须非负有限，申赎金额必须有限")
        if i == 0:
            if total == 0 and flow:
                raise ValueError(f"{day} 零资产期初与外部资金流矛盾")
            # A genuine opening broker snapshot may include securities rather than a cash subscription.
            units = total
        elif units == 0:
            if total != flow:
                raise ValueError(f"{day} 零份额期间须保持空仓，重新入金须等于新增资产；无法推断跨期收益")
            units = total / price
        else:
            before_flow = total - flow
            if before_flow <= 0 or (total == 0 and flow >= 0):
                raise ValueError(f"{day} 非正申赎前估值或缺少全额赎回证据，无法核算单位净值")
            # Direct division makes a full redemption EXACTLY zero; no subtractive float dust.
            price = before_flow / units
            units = total / price
        row.update(external_flow=f"{flow:.2f}", units=f"{units:.6f}", unit_nav=f"{price:.8f}")


def require_cash_segments(nav, cash, quantity, receivable):
    """Zero NAV needs zero shares, no securities/receivables and an explicit withdrawal/restart."""
    from numpy import isfinite
    zero = nav.total_value.eq(0.)
    if not zero.any():
        return
    if ("units" not in nav or not isfinite(nav.loc[zero, "units"]).all() or nav.loc[zero, "units"].ne(0.).any()
            or quantity.loc[zero].ne(0.).any().any() or cash.loc[zero].abs().gt(1e-8).any()
            or receivable.loc[zero].abs().gt(1e-8).any()):
        raise ValueError("零资产行无零份额/空仓/零现金及应收的完整证据")
    was_zero = zero.shift(fill_value=False)
    closing = zero & ~was_zero
    closing.iloc[0] = False
    if (nav.loc[closing, "external_flow"] >= 0).any():
        raise ValueError("缺少全额赎回资金流，不能把资产归零当作空窗")
    if ((nav.total_value - nav.external_flow).loc[was_zero].abs() > 1e-8).any():
        raise ValueError("零份额期间存在不能归因的损益，或重入资金与新资产不符")


# A monetary field is an independently rounded *endpoint*. Two rounded endpoints may
# differ by up to a cent in their day-to-day change; a single endpoint does not get 1 cent.
HALF_CENT = .00500001


def capital_base(nav, cash, quantity, receivable, pnl, recorded_flows):
    """Validate end-of-day funding and get invested capital; no artificial denominator at zero."""
    require_cash_segments(nav, cash, quantity, receivable)
    compare = nav.external_flow.copy()
    if compare.iloc[0] == 0:
        # A broker opening balance may be labeled zero in the NAV but INITIAL_CAPITAL in the ledger.
        compare.iloc[0] = recorded_flows.iloc[0]
    if (compare.sub(recorded_flows).abs() > HALF_CENT).any():
        raise ValueError("外部资金流与已确认成交流水不一致")
    prior = nav.total_value.shift()
    restarted = prior.eq(0)
    if (pnl.loc[restarted].abs() > 1e-8).any().any():
        raise ValueError("零份额期间出现不能按资产归因的损益")
    return prior.where(prior.gt(0))


def wealth_observations(nav):
    """Carried unit prices across unfunded days do not create invested-period return samples."""
    import pandas as pd
    invested = nav.total_value.shift().gt(0)
    return pd.concat([nav.unit_nav.iloc[:1], nav.unit_nav.loc[invested]])


def check_component_change(pnl, economic_change, comparable, gross):
    """Check the unrounded accounting identity, not two cent-rounded NAV changes.

    Use a small floating-point accumulation allowance, capped below a cent (never 1%/relative to AUM).
    """
    import numpy as np
    uncertainty = np.minimum(.001, 1e-8 + 32 * np.spacing(np.maximum(1., gross.abs())))
    if (abs(pnl.sum(axis=1) - economic_change).loc[comparable] > uncertainty.loc[comparable]).any():
        raise ValueError("资产损益无法还原组合损益")


def preserve_closed_unit_rows(originals, rows):
    """An ordinary new valuation is not permission to correct a prior NAV/share/flow.

    Missing legacy fields may be filled by the existing replay contract. Equivalent
    previously recorded values keep their original text; a disagreement needs review.
    """
    for row in rows:
        original = originals.get(row["date"], {})
        for field in ("external_flow", "units", "unit_nav"):
            prior = original.get(field)
            if prior in (None, ""):
                continue
            try:
                equal = Decimal(str(prior)) == Decimal(str(row[field]))
            except InvalidOperation as exc:
                raise ValueError(f"{row['date']} 已入账的历史字段 {field} 无效") from exc
            if not equal:
                raise ValueError(f"{row['date']} 份额链与已入账的 {field} 不符，不能用新估值改写历史")
            row[field] = prior
