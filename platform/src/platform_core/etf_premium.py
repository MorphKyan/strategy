"""将同日未复权收盘价和单位净值配对，供 QDII 筛选和研究使用。

决策统一使用 observable_history，剔除最近至少两个交易日的未披露净值。
净值由 scripts/fetch_etf_nav.py 写入 data/etf_nav/<code>.csv。
"""

from __future__ import annotations

from datetime import date
from math import isfinite
from pathlib import Path

import pandas as pd

NAV_DIRNAME = "etf_nav"
DEFAULT_PUBLICATION_LAG_DAYS = 2


class EtfPremiumStore:
    """按需加载并在本次运行实例内缓存的 ETF 溢价仓库。

    一个回测会对同一标的反复取溢价（每月一次 × 数年），故按代码缓存整条配对好的
    序列，切片在内存里做。数据量很小（单只 ~3200 行）。
    """

    def __init__(self, data_dir: str | Path, nav_dirname: str = NAV_DIRNAME):
        self.data_dir = Path(data_dir)
        self.nav_dir = self.data_dir / nav_dirname
        self._series_cache: dict[str, pd.DataFrame] = {}

    @staticmethod
    def asset_code(asset_id: str) -> str:
        """CN_ETF:513100.SH -> 513100，与行情 CSV / 净值 CSV 的文件名对应。"""
        return asset_id.split(":")[-1].split(".")[0]

    def load_premium_series(self, asset_code: str) -> pd.DataFrame:
        """返回按日期升序、索引为 trade_date 的 DataFrame（close/unit_nav/premium）。

        价格与净值按**同一交易日** inner join；任一侧缺失的日期直接丢弃，不做
        前值填充——填充会把停牌/净值缺口伪装成有效观测。
        """
        if asset_code in self._series_cache:
            return self._series_cache[asset_code]

        nav_path = self.nav_dir / f"{asset_code}.csv"
        if not nav_path.exists():
            raise FileNotFoundError(
                f"ETF 净值数据不存在: {nav_path}（先跑 scripts/fetch_etf_nav.py --codes {asset_code}）"
            )
        price_path = self.data_dir / f"{asset_code}.csv"
        if not price_path.exists():
            raise FileNotFoundError(f"ETF 行情数据不存在: {price_path}")

        nav = pd.read_csv(nav_path)
        nav = nav[["trade_date", "unit_nav", *(["cum_nav"] if "cum_nav" in nav else [])]]
        nav["trade_date"] = pd.to_datetime(nav["trade_date"]).dt.date
        for column in nav.columns.drop("trade_date"):
            nav[column] = pd.to_numeric(nav[column], errors="raise")
        nav = nav.drop_duplicates("trade_date", keep="last")

        price = pd.read_csv(price_path)
        close_column = "close" if "close" in price.columns else "close_price"
        price = price[["trade_date", close_column]].rename(columns={close_column: "close"})
        price["trade_date"] = pd.to_datetime(price["trade_date"]).dt.date
        price["close"] = pd.to_numeric(price["close"], errors="raise")
        price = price.drop_duplicates("trade_date", keep="last")

        for frame in (nav, price):
            if frame["trade_date"].isna().any():
                raise ValueError(f"ETF 数据日期缺失: {asset_code}")
            for column in frame.columns.drop("trade_date"):
                if not frame[column].map(lambda value: isfinite(value) and value > 0).all():
                    raise ValueError(f"ETF 数据必须为有限正数: {asset_code}.{column}")

        merged = price.merge(nav, on="trade_date", how="inner").sort_values("trade_date")
        merged["premium"] = merged["close"] / merged["unit_nav"] - 1.0
        merged = merged.set_index("trade_date")
        self._series_cache[asset_code] = merged
        return merged

    def observable_history(
        self,
        asset_id: str,
        asof: date,
        publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
    ) -> pd.DataFrame:
        """asof 日已可观测的溢价历史，统一扣除净值发布滞后。

        取满足 `trade_date <= asof` 的观测后，再向前丢弃 `publication_lag_days` 条
        （按观测序列的交易日计数，不按自然日——自然日会在长假后放松滞后）。
        历史不足时返回空表；滞后不得低于保守的两个交易日。
        """
        code = self.asset_code(asset_id)
        series = self.load_premium_series(code)
        history = series[series.index <= asof]
        lag = int(publication_lag_days)
        if lag < DEFAULT_PUBLICATION_LAG_DAYS:
            raise ValueError(f"QDII 净值发布滞后不得小于 {DEFAULT_PUBLICATION_LAG_DAYS} 个交易日。")
        return history.iloc[:-lag]
