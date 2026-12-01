"""Dashboard calculations over loaded portfolio and market data."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd


def nav_analytics(nav: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """从 nav.csv 派生多尺度收益视图所需的全部数据框。

    返回键：daily（日收益）、monthly（月收益长表）、monthly_pivot（年×月透视）、
    yearly（年度收益）、rolling（滚动年化波动/滚动 Sharpe）。数据不足时对应值为空表。
    """
    empty = pd.DataFrame()
    out = {"daily": empty, "monthly": empty, "monthly_pivot": empty, "yearly": empty, "rolling": empty}
    if nav.empty or "net_value" not in nav.columns or "date" not in nav.columns:
        return out
    frame = nav[["date", "net_value"]].dropna().sort_values("date")
    series = pd.Series(
        pd.to_numeric(frame["net_value"], errors="coerce").values,
        index=pd.DatetimeIndex(frame["date"]),
    ).dropna()
    if len(series) < 2 or series.iloc[0] == 0:
        return out

    daily = series.pct_change().dropna()
    out["daily"] = daily.rename("ret").rename_axis("date").reset_index()

    monthly_nav = series.resample("ME").last().dropna()
    if not monthly_nav.empty:
        monthly_ret = monthly_nav.pct_change()
        monthly_ret.iloc[0] = monthly_nav.iloc[0] / series.iloc[0] - 1
        monthly = monthly_ret.rename("ret").rename_axis("date").reset_index()
        monthly["year"] = monthly["date"].dt.year
        monthly["month"] = monthly["date"].dt.month
        out["monthly"] = monthly
        out["monthly_pivot"] = (
            monthly.pivot(index="year", columns="month", values="ret").reindex(columns=range(1, 13))
        )

    yearly_nav = series.resample("YE").last().dropna()
    if not yearly_nav.empty:
        yearly_ret = yearly_nav.pct_change()
        yearly_ret.iloc[0] = yearly_nav.iloc[0] / series.iloc[0] - 1
        out["yearly"] = pd.DataFrame({"year": yearly_nav.index.year.astype(str), "ret": yearly_ret.values})

    rolling = pd.DataFrame(index=daily.index)
    if len(daily) >= 60:
        rolling["vol_60d"] = daily.rolling(60).std() * math.sqrt(252)
    if len(daily) >= 252:
        rolling_std = daily.rolling(252).std() * math.sqrt(252)
        rolling["sharpe_252d"] = (daily.rolling(252).mean() * 252) / rolling_std.replace(0, pd.NA)
    if not rolling.empty:
        out["rolling"] = rolling.dropna(how="all").rename_axis("date").reset_index()
    return out


TRAILING_MONTHS = {"近1月": 1, "近3月": 3, "近6月": 6, "近1年": 12, "近2年": 24, "近3年": 36}


def window_start_date(last_date: Any, period: str) -> pd.Timestamp | None:
    """把区间标签换算成起始日期；"全部"或未知标签返回 None（不裁剪）。

    "今年"取 last_date 当年 1 月 1 日；"近N周/月/年"按日历偏移回看。
    组合列表页（蓝图 B4）的近 N 期收益也复用本函数保证口径一致。
    """
    if period == "近1周":
        return pd.Timestamp(last_date) - pd.DateOffset(weeks=1)
    if period in TRAILING_MONTHS:
        return pd.Timestamp(last_date) - pd.DateOffset(months=TRAILING_MONTHS[period])
    if period == "今年":
        return pd.Timestamp(year=pd.Timestamp(last_date).year, month=1, day=1)
    return None


def rebase_benchmark(candidate: pd.DataFrame, benchmark: pd.DataFrame) -> pd.DataFrame:
    """把基准净值缩放到候选曲线的坐标系：首个共同交易日两线相交。

    返回列 date, net_value（缩放后基准），无重叠区间时返回空表。
    """
    if candidate.empty or benchmark.empty:
        return pd.DataFrame()
    left = candidate[["date", "net_value"]].dropna()
    right = benchmark[["date", "net_value"]].dropna()
    start = max(left["date"].min(), right["date"].min())
    end = min(left["date"].max(), right["date"].max())
    if start >= end:
        return pd.DataFrame()
    left = left[(left["date"] >= start) & (left["date"] <= end)]
    right = right[(right["date"] >= start) & (right["date"] <= end)].copy()
    if left.empty or right.empty or right["net_value"].iloc[0] == 0:
        return pd.DataFrame()
    scale = float(left["net_value"].iloc[0]) / float(right["net_value"].iloc[0])
    right["net_value"] = right["net_value"] * scale
    return right


def align_navs(
    nav_map: dict[str, pd.DataFrame],
    overlap_only: bool = True,
    start_date: Any = None,
) -> pd.DataFrame:
    """多回测净值对齐：可选裁剪到共同重叠区间，各自归一到区间首日 = 1.0。

    start_date 非空时先把各序列裁剪到该日期之后再归一（用于"近N月"区间对比）。
    返回长表：run_id, date, net_value, drawdown。
    """
    cleaned: dict[str, pd.DataFrame] = {}
    for run_id, nav in nav_map.items():
        if nav.empty or "net_value" not in nav.columns or "date" not in nav.columns:
            continue
        frame = nav[["date", "net_value"]].dropna().sort_values("date")
        if len(frame) >= 2:
            cleaned[run_id] = frame
    if not cleaned:
        return pd.DataFrame()

    if overlap_only:
        start = max(frame["date"].min() for frame in cleaned.values())
        end = min(frame["date"].max() for frame in cleaned.values())
        if start >= end:
            return pd.DataFrame()
        cleaned = {
            run_id: frame[(frame["date"] >= start) & (frame["date"] <= end)]
            for run_id, frame in cleaned.items()
        }
        cleaned = {run_id: frame for run_id, frame in cleaned.items() if len(frame) >= 2}

    if start_date is not None:
        cleaned = {run_id: frame[frame["date"] >= pd.Timestamp(start_date)] for run_id, frame in cleaned.items()}
        cleaned = {run_id: frame for run_id, frame in cleaned.items() if len(frame) >= 2}
    if not cleaned:
        return pd.DataFrame()

    parts: list[pd.DataFrame] = []
    for run_id, frame in cleaned.items():
        base = float(frame["net_value"].iloc[0])
        if base == 0:
            continue
        rebased = frame.copy()
        rebased["net_value"] = rebased["net_value"] / base
        rebased["drawdown"] = rebased["net_value"] / rebased["net_value"].cummax() - 1.0
        rebased["run_id"] = run_id
        parts.append(rebased)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def build_weighted_portfolio(histories: dict[str, pd.DataFrame], weights: dict[str, float]) -> pd.DataFrame:
    """Build a buy-and-hold normalized basket on the common trading-date window."""
    series = []
    valid_weights = {key: float(value) for key, value in weights.items() if value > 0 and key in histories}
    total = sum(valid_weights.values())
    if total <= 0:
        return pd.DataFrame()
    for symbol, weight in valid_weights.items():
        frame = histories[symbol]
        if frame.empty:
            continue
        item = frame[["trade_date", "close"]].dropna().drop_duplicates("trade_date").set_index("trade_date")
        item = item.rename(columns={"close": symbol})
        series.append(item)
    if not series:
        return pd.DataFrame()
    aligned = pd.concat(series, axis=1, join="inner").dropna()
    if aligned.empty or (aligned.iloc[0] == 0).any():
        return pd.DataFrame()
    normalized = aligned / aligned.iloc[0]
    used = [column for column in normalized if column in valid_weights]
    denominator = sum(valid_weights[column] for column in used)
    normalized["portfolio"] = sum(normalized[column] * valid_weights[column] / denominator for column in used)
    normalized["drawdown"] = normalized["portfolio"] / normalized["portfolio"].cummax() - 1.0
    return normalized.rename_axis("date").reset_index()


def rebalance_events(filled: pd.DataFrame) -> pd.DataFrame:
    """Aggregate filled orders into signal/execution-date rebalance events."""
    if filled.empty or "date" not in filled:
        return pd.DataFrame()
    frame = filled.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    if "signal_date" in frame:
        frame["signal_date"] = pd.to_datetime(frame["signal_date"], errors="coerce")
    else:
        frame["signal_date"] = frame["date"]
    frame["trade_value"] = pd.to_numeric(
        frame.get("trade_value", pd.Series(0.0, index=frame.index)), errors="coerce"
    ).fillna(0).abs()
    grouped = frame.dropna(subset=["date"]).groupby(["signal_date", "date"], dropna=False)
    return grouped.agg(order_count=("date", "size"), trade_value=("trade_value", "sum")).reset_index()


def downsample_timeseries(frame: pd.DataFrame, max_points: int = 2000) -> pd.DataFrame:
    """Reduce rendering payload while retaining first and last observations."""
    if frame.empty or len(frame) <= max_points or max_points < 3:
        return frame
    step = max(1, math.ceil((len(frame) - 2) / (max_points - 2)))
    indexes = [0, *range(1, len(frame) - 1, step)][:max_points - 1] + [len(frame) - 1]
    return frame.iloc[indexes].copy()


def portfolio_risk_analysis(
    histories: dict[str, pd.DataFrame], weights: dict[str, float], window: int | None = None
) -> dict[str, pd.DataFrame]:
    """Calculate return correlation and Euler volatility contributions."""
    closes = []
    for symbol, frame in histories.items():
        if frame.empty or "close" not in frame or float(weights.get(symbol, 0)) <= 0:
            continue
        closes.append(frame[["trade_date", "close"]].dropna().drop_duplicates("trade_date").set_index("trade_date").rename(columns={"close": symbol}))
    if not closes:
        return {"correlation": pd.DataFrame(), "contribution": pd.DataFrame()}
    returns = pd.concat(closes, axis=1, join="inner").pct_change().dropna()
    if window and window > 1:
        returns = returns.tail(window)
    if len(returns) < 2:
        return {"correlation": pd.DataFrame(), "contribution": pd.DataFrame()}
    correlation = returns.corr()
    covariance = returns.cov() * 252
    symbols = list(covariance.columns)
    weight_series = pd.Series({symbol: max(0.0, float(weights.get(symbol, 0))) for symbol in symbols})
    weight_series /= weight_series.sum()
    marginal_variance = covariance.dot(weight_series)
    portfolio_variance = float(weight_series.dot(marginal_variance))
    if portfolio_variance <= 0:
        contribution = pd.DataFrame()
    else:
        component = weight_series * marginal_variance / math.sqrt(portfolio_variance)
        contribution = pd.DataFrame({
            "symbol": symbols,
            "weight": weight_series.values,
            "risk_contribution": component.values,
            "risk_contribution_pct": (component / component.sum()).values,
        }).sort_values("risk_contribution_pct", ascending=False)
    return {"correlation": correlation, "contribution": contribution}


def asset_code(asset_id: str) -> str:
    """CN_ETF:510300.SH -> 510300，与行情 CSV 文件名对应。"""
    return asset_id.split(":")[-1].split(".")[0]


def position_weights(state: dict[str, Any], prices: dict[str, float]) -> pd.DataFrame:
    """由状态持仓 × 最新收盘估算当前权重，含现金行；缺价资产权重为 NaN 但保留行。

    prices 以 asset_id 为键。返回列：asset_id, code, quantity, price, market_value, weight。
    """
    rows: list[dict[str, Any]] = []
    for asset_id, position in (state.get("positions") or {}).items():
        quantity = float(position.get("quantity") or 0)
        price = prices.get(asset_id)
        rows.append(
            {
                "asset_id": asset_id,
                "code": asset_code(asset_id),
                "quantity": quantity,
                "price": price,
                "market_value": quantity * price if price is not None else None,
            }
        )
    cash = float(state.get("cash") or 0)
    rows.append({"asset_id": "现金", "code": "现金", "quantity": None, "price": None, "market_value": cash})
    frame = pd.DataFrame(rows)
    known_total = frame["market_value"].dropna().sum()
    frame["weight"] = frame["market_value"] / known_total if known_total > 0 else pd.NA
    return frame


TRAILING_RETURN_PERIODS = ["近1周", "近1月", "近3月", "近6月", "今年"]


def trailing_returns(nav: pd.DataFrame, periods: list[str] | None = None) -> dict[str, float | None]:
    """近 N 期收益：nav 两点回看，区间口径复用 window_start_date（蓝图 B4）。

    组合历史短于区间时返回 None（显示为 —），避免把"成立以来"冒充"近3月"。
    额外附带 key "成立以来" = 全样本收益。
    """
    periods = periods or TRAILING_RETURN_PERIODS
    out: dict[str, float | None] = {period: None for period in periods}
    out["成立以来"] = None
    if nav.empty or "net_value" not in nav or len(nav) < 2:
        return out
    frame = nav[["date", "net_value"]].dropna().sort_values("date")
    if len(frame) < 2:
        return out
    first_date = frame["date"].iloc[0]
    last_value = float(frame["net_value"].iloc[-1])
    first_value = float(frame["net_value"].iloc[0])
    if first_value > 0:
        out["成立以来"] = last_value / first_value - 1.0
    for period in periods:
        start = window_start_date(frame["date"].iloc[-1], period)
        if start is None or start < first_date:
            continue
        window = frame[frame["date"] >= start]
        if len(window) < 2:
            continue
        base = float(window["net_value"].iloc[0])
        if base > 0:
            out[period] = last_value / base - 1.0
    return out


def nav_summary_metrics(nav: pd.DataFrame, min_annualize_obs: int = 20) -> dict[str, Any]:
    """组合详情页指标行：从 nav 现算年化收益/波动/Sharpe/最大及当前回撤。

    观测少于 min_annualize_obs 天时年化类指标返回 None（几天样本年化出来
    是噪声，宁可显示 —），回撤类不受限。与 A5 归因"观测<5 判样本不足"同思路。
    """
    out: dict[str, Any] = {
        "observations": 0,
        "annualized_return": None,
        "annualized_volatility": None,
        "sharpe_ratio": None,
        "max_drawdown": None,
        "current_drawdown": None,
    }
    if nav.empty or "net_value" not in nav or "date" not in nav:
        return out
    frame = nav[["date", "net_value"]].dropna().sort_values("date")
    series = pd.to_numeric(frame["net_value"], errors="coerce").dropna()
    if len(series) < 2 or (series <= 0).any():
        return out
    out["observations"] = int(len(series))
    drawdown = series / series.cummax() - 1.0
    out["max_drawdown"] = float(drawdown.min())
    out["current_drawdown"] = float(drawdown.iloc[-1])
    if len(series) >= min_annualize_obs:
        daily = series.pct_change().dropna()
        years = len(daily) / 252
        if years > 0:
            out["annualized_return"] = float((series.iloc[-1] / series.iloc[0]) ** (1 / years) - 1)
        volatility = float(daily.std() * math.sqrt(252))
        out["annualized_volatility"] = volatility
        if volatility > 0:
            out["sharpe_ratio"] = float(daily.mean() * 252 / volatility)
    return out


def max_drawdown(nav: pd.DataFrame) -> float | None:
    if nav.empty or "net_value" not in nav or len(nav) < 2:
        return None
    series = pd.to_numeric(nav["net_value"], errors="coerce").dropna()
    if len(series) < 2 or series.cummax().le(0).any():
        return None
    return float((series / series.cummax() - 1.0).min())


def business_days_behind(last_date: Any, today: Any = None) -> int:
    """净值末日距今的工作日滞后数（近似交易日：未剔除 A 股节假日）。

    组合列表页以 >=3 判"疑似定时任务挂了"标黄——长假会有误报，可接受，
    这是发现环路中断的最廉价手段（蓝图 B4）。
    """
    last = pd.Timestamp(last_date).normalize()
    now = (pd.Timestamp(today) if today is not None else pd.Timestamp.today()).normalize()
    if last >= now:
        return 0
    return max(0, len(pd.bdate_range(last, now)) - 1)
