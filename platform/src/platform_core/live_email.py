"""真实账户的手机邮件：只读台账、六图归因和内嵌图片正文。"""
from __future__ import annotations

import html
import io
import json
import logging
from pathlib import Path

import numpy as np
import pandas as pd
from src.platform_core.data import LocalCsvBarData
from src.platform_core.data_store import assets_from_config
from src.platform_core.live_publication import read_view
from src.platform_core.live_ex_prices import ex_mask
from src.platform_core.live_splits import history_quantities
from src.platform_core.live_dividend_audit import audit_book, csv_rows, require_clear, source_path
from src.platform_core.live_units import HALF_CENT, capital_base, check_component_change, wealth_observations
from src.platform_core.metrics import _annualized_growth
from src.platform_core.notify import markdown_to_html
from src.platform_core.price_limits import event_paths
from src.platform_core.runtime_config import market_data_dir
from src.platform_core.valuation_prices import decode_valuation_prices

COLORS = ["#56B4E9", "#009E73", "#E69F00", "#0072B2", "#D55E00", "#CC79A7"]
SHORT_NAMES = {"510300": "沪深300", "563020": "红利低波", "518880": "黄金",
               "511130": "30年国债", "159985": "豆粕", "159980": "有色"}


def load_daily_history(config: dict, portfolio_dir: Path, asof: str, *, fill_missing: bool = False,
                       allow_legacy_gaps: bool = False):
    """核对真实证券、现金及应收，禁止用目标持仓或残差补造归因。"""
    with read_view(portfolio_dir):
        return _daily_history(config, portfolio_dir, asof, fill_missing=fill_missing,
                              allow_legacy_gaps=allow_legacy_gaps)


def _daily_history(config, portfolio_dir, asof, *, fill_missing, allow_legacy_gaps):
    if fill_missing and allow_legacy_gaps:
        raise ValueError("回补估值必须逐日完整核对")
    # Keep literal "null"/"NaN" price snapshots intact so invalid JSON cannot
    # silently become a missing legacy quote through pandas' default NA list.
    nav = pd.read_csv(portfolio_dir / "real_nav.csv", parse_dates=["date"], keep_default_na=False,
                      na_values={"positions_value": [""]}).set_index("date").sort_index()
    nav = nav.loc[:asof]
    if nav.empty or not nav.index.is_unique or nav.index[-1] != pd.Timestamp(asof):
        raise ValueError("缺少当日净值或日期重复")
    fields = ["total_value", "unit_nav", "cash", "external_flow"]
    nav[fields] = nav[fields].apply(pd.to_numeric, errors="raise")
    if not np.isfinite(nav[fields]).all().all() or (nav.total_value < 0).any() or (nav.unit_nav <= 0).any():
        raise ValueError("净值、现金或资金流无效")
    # Older schema versions omitted fund units entirely. Once the column exists,
    # every already-booked row must have a valid count; never exempt a corrupt
    # count just because that day's old security quotes do not reproduce NAV.
    if "units" in nav:
        try:
            units = pd.to_numeric(nav["units"], errors="raise").astype(float)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("账载基金份额无效") from exc
        if (not np.isfinite(units).all() or (units < 0).any()
                or (nav.total_value.gt(0) & units.le(0)).any()
                or (nav.total_value.eq(0) & units.ne(0)).any()):
            raise ValueError("账载基金份额无效")
        reconstructed = units * nav.unit_nav
        # CSV rounds total_value to cents, units to 6 and unit_nav to 8
        # decimals. The worst product error is half a unit ULP times NAV,
        # plus half a NAV ULP times units, plus their cross term. Also allow
        # half a cent in the stored total and a few floating-point ULPs.
        # The units-dependent term matters for very large accounts.
        tolerance = (.005 + .0000005 * nav.unit_nav + .000000005 * units
                     + 2.5e-15 + 4 * np.finfo(float).eps * nav.total_value.abs())
        if (not np.isfinite(reconstructed).all()
                or ((reconstructed - nav.total_value).abs() > tolerance).any()):
            raise ValueError("账载基金份额与单位净值、总资产不一致")
        nav["units"] = units
    assets = assets_from_config(config["assets"])
    if not assets:
        raise ValueError("账户至少需要一个配置资产")
    codes = [asset.code for asset in assets]
    market = LocalCsvBarData(market_data_dir(config), assets, price_action_paths=event_paths(config, live=True))
    raw, adjusted = {}, {}
    for asset in assets:
        frame = market.frames[asset.asset_id]
        dates = pd.to_datetime(frame.index)
        raw[asset.code] = frame["close"].set_axis(dates)
        adjusted[asset.code] = frame["adj_close"].set_axis(dates)
    prices = pd.DataFrame(raw).loc[nav.index[0]:nav.index[-1]]
    missing = prices.index.difference(nav.index)
    prices = prices.reindex(prices.index.union(nav.index))
    uncertain = ex_mask(market, assets, prices.index)
    ordinary_missing = prices.isna() & ~uncertain
    if ordinary_missing.any().any() or (len(missing) and not fill_missing):
        missing_nav = missing.strftime("%Y-%m-%d").tolist()
        missing_market = prices.index[ordinary_missing.any(axis=1)].strftime("%Y-%m-%d").tolist()
        raise ValueError(f"账户净值日期与成分行情未完整对齐；缺少估值日：{missing_nav}；缺少行情日：{missing_market}")
    if fill_missing:
        nav = nav.reindex(prices.index)
    adjusted = pd.DataFrame(adjusted).reindex(nav.index)
    # A non-held stock needs no mark. A frozen account quote can support the
    # booked account line, but never pretend it is an official total-return bar.
    adjusted = adjusted.mask(uncertain)
    if ((~np.isfinite(prices) & ~uncertain).any().any() or (prices <= 0).any().any()
            or (~np.isfinite(adjusted) & ~uncertain).any().any() or (adjusted <= 0).any().any()):
        raise ValueError("原始或复权行情包含非正数或非有限数")
    ledger = pd.read_csv(portfolio_dir / "execution_ledger.csv", dtype={"code": str}, parse_dates=["date"])
    ledger = ledger[ledger.date <= pd.Timestamp(asof)].sort_values("date", kind="stable")
    costs = pd.DataFrame(0., index=nav.index, columns=codes)
    income = costs.copy()
    flows = pd.DataFrame(0., index=nav.index, columns=["external_flow"])
    cash = pd.Series(0., index=nav.index)
    receivable = pd.Series(0., index=nav.index)
    recognized, paid = set(), set()

    def add_on_day(frame, code, day, amount):
        # 台账可能在休市日登记现金；记入其后首个真实估值日。
        index = nav.index.searchsorted(pd.Timestamp(day))
        if index < len(nav):
            frame.iloc[index, frame.columns.get_loc(code)] += amount

    allowed = {"INITIAL_CAPITAL", "DEPOSIT", "WITHDRAWAL", "BUY", "SELL",
               "INTERNAL_TRANSFER_IN", "DIVIDEND_RECEIVABLE", "DIVIDEND_PAYMENT"}
    for row in ledger.itertuples():
        if row.event not in allowed:
            raise ValueError("成交流水存在不支持的事件")
        numbers = [row.quantity, row.gross_amount, row.fee, row.cash_delta, row.external_flow]
        if not np.isfinite(numbers).all() or min(row.quantity, row.gross_amount, row.fee) < 0:
            raise ValueError("成交流水金额或数量无效")
        mask = nav.index >= row.date
        cash.loc[mask] += row.cash_delta
        add_on_day(flows, "external_flow", row.date, row.external_flow)
        if row.event in {"BUY", "SELL", "INTERNAL_TRANSFER_IN"}:
            if row.code not in codes or row.quantity <= 0:
                raise ValueError("成交流水资产或数量不匹配")
            sign = -1 if row.event == "SELL" else 1
            if row.event in {"BUY", "SELL"} and (abs(row.cash_delta + sign*row.gross_amount + row.fee) > HALF_CENT
                                                  or abs(row.external_flow) > HALF_CENT):
                raise ValueError("证券成交的现金、成交额、费用或资金流不一致")
            add_on_day(costs, row.code, row.date, sign * row.gross_amount + row.fee)
        elif row.event in {"DIVIDEND_RECEIVABLE", "DIVIDEND_PAYMENT"}:
            if row.code not in codes:
                raise ValueError("股息资产不在配置中")
            if row.event == "DIVIDEND_RECEIVABLE":
                add_on_day(income, row.code, row.date, row.gross_amount)
                receivable.loc[mask] += row.gross_amount
                recognized.add((row.code, row.date.strftime("%Y-%m-%d")))
            else:
                receivable.loc[mask] -= row.gross_amount
                paid.add((row.code, row.date.strftime("%Y-%m-%d")))

    # 每日环路自动股息存于状态，而人工确认的旧股息存于流水；按资产与日期去重。
    state = json.loads((portfolio_dir / "portfolio_state.json").read_text(encoding="utf-8"))
    asset_codes = {asset.asset_id: asset.code for asset in assets}
    book = state.get("live_accounting", {})
    code_to_asset = {asset.code: asset.asset_id for asset in assets}
    if book.get("dividends") or ledger.event.isin(["DIVIDEND_PAYMENT", "DIVIDEND_RECEIVABLE"]).any():
        require_clear(audit_book(book, csv_rows(source_path(config, market.data_dir)), ledger.to_dict("records"),
                                 code_to_asset, asof))
    quantity = history_quantities(nav.index, ledger, codes, config, market, code_to_asset, book)
    for event in state.get("live_accounting", {}).get("dividends", {}).values():
        code = asset_codes[event["asset_id"]]
        amount = float(event["amount"])
        if not np.isfinite(amount) or amount < 0:
            raise ValueError("自动股息金额无效")
        ex, payment = event["ex_date"], event["payment_date"]
        if ex <= asof and (code, ex) not in recognized:
            add_on_day(income, code, ex, amount)
            receivable.loc[nav.index >= pd.Timestamp(ex)] += amount
        if payment <= asof and (code, payment) not in paid:
            receivable.loc[nav.index >= pd.Timestamp(payment)] -= amount
            cash.loc[nav.index >= pd.Timestamp(payment)] += amount
    # A booked quote belongs to this NAV row. Later vendor revisions remain useful
    # for market charts, but are not the price at which this account was valued.
    snapshots = nav.get("valuation_prices", pd.Series(index=nav.index, dtype=object)).dropna()
    snapshots = snapshots[snapshots.astype(str).str.strip().ne("")]
    evidence = nav.get("valuation_prices_status", pd.Series("", index=nav.index)).fillna("")
    has_prices = pd.Series(nav.index.isin(snapshots.index), index=nav.index)
    if (not evidence.isin(["", "verified", "unavailable"]).all()
            or (evidence.eq("verified") & ~has_prices).any()
            or (evidence.eq("unavailable") & has_prices).any()):
        raise ValueError("估值价格快照与证据状态不一致")
    for day, encoded in snapshots.items():
        try:
            snapshot = decode_valuation_prices(encoded, codes)
            if snapshot is not None:
                prices.loc[day, codes] = [snapshot[c] for c in codes]
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"{day:%Y-%m-%d} 估值价格快照无效或缺少持仓") from exc
    unfrozen = uncertain.mul(~has_prices, axis=0) & quantity.gt(0)
    if unfrozen.any().any():
        at = next(iter(unfrozen.index[unfrozen.any(axis=1)]))
        affected = ", ".join(unfrozen.columns[unfrozen.loc[at]])
        raise ValueError(f"{at:%Y-%m-%d} {affected} 停牌除息后缺少已核实的估值价格；不可用旧价或未来行情回补")
    value = (quantity * prices).where(quantity.ne(0), 0.)
    if (quantity < -1e-8).any().any() or (receivable < -1e-8).any():
        raise ValueError("历史持仓或应收股息为负")
    if fill_missing and len(missing):
        from src.platform_core.live import LivePortfolio

        known = nav.index.difference(missing)
        flow_days = known[1:] if nav.external_flow.iloc[0] == 0 else known
        if not np.allclose(flows.loc[flow_days, "external_flow"], nav.loc[flow_days, "external_flow"], rtol=0, atol=HALF_CENT):
            raise ValueError("资金流与已确认成交流水不一致，不能回补估值")
        nav.loc[missing, "cash"] = cash.loc[missing].round(2)
        nav.loc[missing, "positions_value"] = (value.sum(axis=1) + receivable).loc[missing].round(2)
        nav.loc[missing, "total_value"] = (value.sum(axis=1) + cash + receivable).loc[missing].round(2)
        nav.loc[missing, "external_flow"] = flows.loc[missing, "external_flow"]
        rows = nav.reset_index().to_dict("records")
        LivePortfolio._recompute_unit_chain(rows)
        recomputed = pd.DataFrame(rows).set_index("date")
        nav.loc[missing, ["units", "unit_nav"]] = recomputed.loc[missing, ["units", "unit_nav"]].astype(float)
        if not np.isfinite(nav[fields]).all().all() or (nav.total_value < 0).any() or (nav.unit_nav <= 0).any():
            raise ValueError("回补估值无效")
    # A stored cent of overdraft is not rounding noise. The reconstructed
    # balance only gets a tiny absolute allowance for float addition noise.
    if (nav.cash < 0).any() or (cash < -1e-8).any():
        raise ValueError("历史现金余额为负，不能生成现金账户归因")
    if not np.allclose(cash, nav.cash, rtol=0, atol=HALF_CENT):
        raise ValueError("现金与已确认成交流水不一致")
    if "positions_value" in nav:
        present = nav.positions_value.notna()  # older files can lack this field
        if not np.allclose((nav.cash + nav.positions_value)[present], nav.total_value[present],
                           rtol=0, atol=.011):
            raise ValueError("账载现金、持仓市值与总资产不一致")
    component_total = value.sum(axis=1) + cash + receivable
    difference = component_total - nav.total_value
    gaps = difference.abs() > HALF_CENT
    if "positions_value" in nav:
        bad_position = nav.positions_value.sub(value.sum(axis=1) + receivable).abs().gt(HALF_CENT)
        if (bad_position & ~gaps).any():
            raise ValueError("账载持仓市值与逐标估值不一致")
    if gaps.any():
        # Report-only exception for an earlier row from before quotes were saved.
        # Today's value, booked quotes, account edits and backfills still fail closed.
        if (not allow_legacy_gaps or gaps.iloc[-1] or (gaps & evidence.ne("")).any()
                or (len(snapshots) and gaps.loc[snapshots.index[0]:].any())):
            raise ValueError("持仓市值与真实净值台账不一致")
        logging.getLogger(__name__).warning("历史分项估值未核实（重算减账载）: %s",
                                            {d.strftime("%Y-%m-%d"): round(v, 2)
                                             for d, v in difference[gaps].items()})
    pnl = value.diff() - costs + income
    pnl.iloc[0] = 0.
    expected = nav.total_value.diff() - nav.external_flow
    comparable = (~gaps & ~gaps.shift(fill_value=True))
    check_component_change(pnl, component_total.diff()-flows.external_flow, comparable, component_total)
    base = capital_base(nav, cash, quantity, receivable, pnl, flows.external_flow)
    returns = (expected / base).fillna(0.)
    chain = (1 + returns).cumprod()
    if not np.allclose(chain, nav.unit_nav / nav.unit_nav.iloc[0], rtol=0, atol=2e-8):
        raise ValueError("资金流与单位净值不一致")
    linked = pnl.div(base, axis=0).mul(chain.shift(), axis=0).fillna(0.)
    # The book rounds the total to cents; actual ETF valuations can be sub-cent.
    # Only after the currency check, divide all weights by the same unrounded sum.
    funded = nav.total_value.gt(0)
    denominator = component_total.where(funded)
    weights = value.div(denominator, axis=0)
    weights["cash"] = cash / denominator
    weights["receivables"] = receivable / denominator
    if not np.allclose(weights.loc[~gaps & funded].sum(axis=1), 1., atol=1e-8, rtol=0):
        raise ValueError("成分权重加总不为100%")
    # Never draw a per-asset value at an unverified day. If units did not change
    # within a gap, linked P&L telescopes exactly between the two verified closes:
    # end value - start value - net purchases + recognized income. The missing
    # day's split is still unknown. If capital flowed on an unknown day, restart
    # attribution rather than pretending to know its pre/post-flow split.
    restarts = []
    if gaps.any():
        weights.loc[gaps] = np.nan
        linked.loc[gaps | gaps.shift(fill_value=False)] = np.nan
        last = None
        for i, unknown in enumerate(gaps):
            if unknown:
                continue
            if i and gaps.iloc[i - 1]:
                if last is not None:
                    interval = slice(last+1, i+1)
                    aggregate = (value.iloc[i] - value.iloc[last] - costs.iloc[interval].sum()
                                 + income.iloc[interval].sum())
                    raw_change = component_total.iloc[i] - component_total.iloc[last] - flows.external_flow.iloc[interval].sum()
                    noise = min(.001, 1e-8 + 32*np.spacing(max(1., component_total.iloc[last], component_total.iloc[i])))
                    if abs(aggregate.sum() - raw_change) > noise:
                        raise ValueError("相邻已核对估值日的区间损益不一致")
                if last is None or nav.total_value.iloc[last] == 0 or nav.external_flow.iloc[last+1:i].ne(0).any():
                    restarts.append(nav.index[i])
                else:
                    linked.iloc[i] = aggregate * chain.iloc[last] / nav.total_value.iloc[last]
            last = i
    linked.attrs["restarts"] = restarts
    return nav, adjusted, weights, linked, chain


def _chart(curves, total, kind, colors):
    # Agg + 独立 Figure 不依赖桌面或 pyplot 全局后端，兼容定时任务的WSL环境。
    from matplotlib import dates as mdates
    from matplotlib import font_manager
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator, PercentFormatter

    family = next((f.name for f in font_manager.fontManager.ttflist
                   if f.name in {"Microsoft YaHei", "Noto Sans CJK SC", "WenQuanYi Zen Hei"}), None)
    if family is None:
        for path in [Path("C:/Windows/Fonts/msyh.ttc"), Path("/mnt/c/Windows/Fonts/msyh.ttc")]:
            if path.exists():
                font_manager.fontManager.addfont(str(path))
                family = font_manager.FontProperties(fname=str(path)).get_name()
                break
    font = font_manager.FontProperties(family=family or "sans-serif", size=11.5)
    fig = Figure(figsize=(3.5, 3.8), dpi=200, facecolor="white")
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_subplot()
    fig.subplots_adjust(left=.19, right=.975, top=.965, bottom=.14)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#E8EDF3", linewidth=.8)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(axis="both", length=0, pad=7, colors="#64748B")
    ax.yaxis.set_major_locator(MaxNLocator(4))
    index = curves.index
    if kind == "weights":
        if len(curves.columns):
            ax.stackplot(index, *[curves[c] for c in curves], colors=[colors[c] for c in curves],
                         edgecolor="white", linewidth=.4)
        else:
            ax.text(.5, .5, "无在投资金", transform=ax.transAxes, ha="center", fontproperties=font)
        ax.set_ylim(0, 1)
        ax.set_yticks([0, .25, .5, .75, 1])
        ax.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    else:
        styles, markers = ["--", "-", "-.", "-", "--", ":"], ["o", "s", "^", "D", "v", "P"]
        for i, code in enumerate(curves):
            ax.plot(index, curves[code], color=colors[code], linewidth=1.7, linestyle=styles[i],
                    marker=markers[i], markersize=2.8, markevery=max(1, len(index)//5), markeredgewidth=.3)
        ax.plot(index, total, color="black", linewidth=2.4, zorder=10)
        ax.axhline(1 if kind == "nav" else 0, color="#CBD5E1", linestyle="--", linewidth=.7, zorder=0)
        ax.yaxis.set_major_formatter(FuncFormatter(
            lambda v, _: f"{v:.2f}" if kind == "nav" else f"{v:+.1f}"))
    if len(index) > 1:
        first, last = index[0], index[-1]
        mid = index[np.argmin(abs(index - (first + (last-first)/2)))]
        ax.set_xlim(first, last)
        ax.set_xticks(sorted({first, mid, last}))
    else:
        ax.set_xlim(index[0] - pd.Timedelta(days=1), index[0] + pd.Timedelta(days=1))
        ax.set_xticks(index)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d"))
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(font)
    if len(index) > 1:
        ax.get_xticklabels()[0].set_ha("left")
        ax.get_xticklabels()[-1].set_ha("right")
    buffer = io.BytesIO()
    canvas.print_png(buffer)
    fig.clear()
    return buffer.getvalue()


def build_daily_email(config: dict, portfolio_dir: Path, asof: str, digest: str):
    nav, adjusted, weights, linked, chain = load_daily_history(
        config, portfolio_dir, asof, allow_legacy_gaps=True)
    codes = list(adjusted)
    if len(codes) > len(COLORS):
        raise ValueError("六图邮件需要1至6只不同的配置资产")
    colors = dict(zip(codes, COLORS))
    colors.update(cash="#D9D9D9", receivables="#595959")
    names = {str(a["code"]): SHORT_NAMES.get(str(a["code"]), a.get("name", str(a["code"])))
             for a in config["assets"]}
    names.update(cash="现金", receivables="应收股息")
    cards, images = [], {}
    for key, start, period in [("recent30", nav.index[-1]-pd.Timedelta(days=29), "近30日"),
                               ("full", nav.index[0], "全周期")]:
        window = nav.index[nav.index >= start]
        idle = nav.loc[window, "total_value"].eq(0)
        missing = weights.loc[window].isna().all(axis=1) & ~idle
        dates = "、".join(window[missing].strftime("%Y-%m-%d"))
        evidence = nav.get("valuation_prices_status", pd.Series("", index=nav.index))
        reconstructed = "、".join(window[evidence.loc[window].eq("unavailable")].strftime("%Y-%m-%d"))
        for kind, title in [("nav", "净值走势"), ("contribution", "收益贡献"), ("weights", "持仓占比")]:
            index = window
            label = period
            if kind == "nav":
                curves = adjusted.loc[index] / adjusted.loc[index[0]]
                total = nav.loc[index, "unit_nav"] / nav.loc[index[0], "unit_nav"]
                values = {c: f"{curves[c].iloc[-1]-1:+.2%}" if pd.notna(curves[c].iloc[-1]) else "—" for c in codes}
                metric = f"组合 {total.iloc[-1]-1:+.2%}"
                note = "首日 = 1 · 黑线为组合 · 成分为后复权走势"
                if adjusted.loc[index].isna().any().any():
                    note += "。停牌且没有可核实除息价格的成分走势留空，不以未来复牌价回填"
            elif kind == "contribution":
                # Start on a verified basis, including when the requested window
                # happens to open in a gap. Never label a shortened period as full.
                first = max([window[~missing][0],
                             *(d for d in linked.attrs["restarts"] if d in window)])
                index = window[window >= first]
                increments = linked.loc[index].copy()
                increments.iloc[0] = 0.
                curves = increments.cumsum() / chain.loc[index[0]] * 100
                total = (chain.loc[index] / chain.loc[index[0]] - 1) * 100
                totals = curves.sum(axis=1, min_count=len(codes)).dropna()
                # Both endpoints may differ by a cent from the unrounded sum
                # of positions. With unchanged units the intermediate rounding
                # cancels; only changes in the linking scale add uncertainty.
                aum = nav.loc[index, "total_value"]
                scale = (chain.loc[index] / aum.where(aum.gt(0)) / chain.loc[first] * 100).fillna(0.)
                multiplier = scale.shift().fillna(scale.iloc[0])
                rounding = HALF_CENT * (multiplier.iloc[0] + multiplier + multiplier.diff().abs().fillna(0).cumsum())
                if ((totals - total.loc[totals.index]).abs() > rounding.loc[totals.index] + 1e-8).any():
                    raise ValueError("累计贡献加总失败")
                values = {c: f"{curves[c].iloc[-1]:+.3f} pp" for c in codes}
                metric = f"合计 {total.iloc[-1]:+.3f} pp"
                note = "单位：百分点（pp）· 黑线为账载组合收益；分项合计可能有分位舍入差"
                if first != window[0]:
                    label = period + "内可核实区间"
                    note += f"。逐项贡献仅列可核实区间，自{first:%Y-%m-%d}重新起算"
                    if len(index) == 1:
                        note += "；仅有一个可核实基准日，尚无区间收益"
            else:
                curves = weights.loc[index, weights.loc[index].max() > 1e-10]
                total = None
                values = {c: f"{curves[c].iloc[-1]:.1%}" if pd.notna(curves[c].iloc[-1]) else "—" for c in curves}
                metric = (f"现金 {weights.loc[index[-1], 'cash']:.1%}" if not idle.iloc[-1]
                          else "无在投资金，无持仓占比")
                note = "图例为期末比例 · 未持有资产省略"
            if idle.any():
                note += "。零份额空窗无持仓占比；全赎结算当期损益，重入不作收益，按有效持资段链接"
            if dates and kind != "nav":
                note += f"。{dates} 缺少估值时的逐项价格，按现存行情无法对账；该日分项留空，组合净值以账本为准"
                if kind == "contribution" and linked.loc[index].isna().any().any():
                    note += "。缺口内无申赎时，下一核实点计入两端之间的区间贡献，不是单日贡献"
            if reconstructed and kind != "nav":
                note += f"。{reconstructed} 未留存完整当日行情；分项按现存行情与流水复核，并非原始报价快照"
            cid = f"{key}_{kind}"
            images[cid] = _chart(curves, total, kind, colors)
            cells = [f'<td style="width:33.33%;padding:5px 3px;font-size:13px;line-height:1.45;vertical-align:top;">'
                     f'<span style="color:{colors[c]};">■</span> {html.escape(names[c])}<br>'
                     f'<span style="color:#475569;">{v}</span></td>' for c, v in values.items()]
            while len(cells) % 3:
                cells.append("<td></td>")
            legend = '<table role="presentation" style="width:100%;table-layout:fixed;border-collapse:collapse;">' + ''.join(
                '<tr>' + ''.join(cells[i:i+3]) + '</tr>' for i in range(0, len(cells), 3)) + '</table>'
            cards.append(f'<tr><td style="padding:18px 14px 16px;background:white;border-bottom:8px solid #F1F4F8;">'
                         f'<div style="font-size:19px;font-weight:700;">{len(cards)+1:02d}　{label} · {title}</div>'
                         f'<div style="font-size:13px;color:#64748B;margin:3px 0 6px;">{index[0]:%m.%d}—{index[-1]:%m.%d}　'
                         f'<strong style="color:#172033;">{metric}</strong></div>'
                         f'<img width="320" src="cid:{cid}" alt="{label}{title}" style="display:block;width:100%;max-width:320px;height:auto;margin:0 auto;border:0;">'
                         f'{legend}<div style="font-size:12px;color:#64748B;margin-top:9px;">{note}</div></td></tr>')
    current = nav.iloc[-1]
    observations = wealth_observations(nav)
    annual = _annualized_growth(observations)
    annual_text = f"{annual:+.2%}" if annual is not None else "—"
    day = "暂无前日估值"
    if len(nav) > 1:
        previous = nav.iloc[-2]
        day = (f"当日 {current.total_value-previous.total_value-current.external_flow:+,.2f} 元"
               f"（{current.unit_nav/previous.unit_nav-1:+.2%}）")
        if previous.total_value == 0:
            day = "重新投入，尚无本段收益观测" if current.total_value else "零份额空窗，无收益观测"
    # 原日报的盈亏核对、持仓涨跌及完整目标监控保留为可复制文字。
    details = markdown_to_html(digest).split("<body", 1)[1].split(">", 1)[1].rsplit("</body>", 1)[0]
    body = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;background:#F1F4F8;color:#172033;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei','Noto Sans CJK SC',sans-serif;line-height:1.6;-webkit-text-size-adjust:100%;">
<table role="presentation" style="width:100%;table-layout:fixed;border-collapse:collapse;"><tr><td align="center">
<table role="presentation" style="width:100%;max-width:400px;table-layout:fixed;border-collapse:collapse;text-align:left;">
<tr><td style="padding:24px 18px 20px;background:white;border-bottom:8px solid #F1F4F8;">
<div style="font-size:12px;color:#64748B;">{asof} 收盘</div><h1 style="font-size:25px;margin:10px 0 16px;">组合日报</h1>
<div style="font-size:13px;color:#64748B;">成立以来年化收益</div><div style="font-size:32px;font-weight:700;">{annual_text}</div>
<div style="font-size:12px;color:#64748B;margin:3px 0 16px;">252个交易日复利折算 · {len(observations)-1}期收益观测{' · 短期样本' if len(observations) <= 252 else ''}{' · 零份额空窗不计' if (nav.total_value == 0).any() else ''}</div>
<div style="font-size:13px;color:#64748B;">总资产（元）</div><div style="font-size:30px;font-weight:700;">{current.total_value:,.2f}</div>
<div style="font-size:15px;">{day}</div><div style="font-size:15px;margin-top:14px;">成立以来 <strong>{current.unit_nav/nav.unit_nav.iloc[0]-1:+.2%}</strong><br>现金 <strong>{current.cash:,.2f}</strong> 元</div>
</td></tr>{''.join(cards)}
<tr><td style="padding:16px 14px;background:white;overflow-wrap:anywhere;word-break:break-word;font-size:15px;">{details}</td></tr>
<tr><td style="padding:16px 18px 28px;font-size:12px;color:#64748B;">真实账户 · 净值与贡献剔除外部资金流，贡献含真实费用与股息。<br>全周期 {nav.index[0]:%Y-%m-%d}—{nav.index[-1]:%Y-%m-%d}</td></tr>
</table></td></tr></table></body></html>'''
    return body, images, annual_text
