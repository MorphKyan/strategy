"""Risk parity with rolling, EWMA and robust covariance estimates."""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.platform_core.models import TargetPortfolio
from src.platform_core.strategy import Strategy, StrategyContext


class RiskParityStrategy(Strategy):
    default_rebalance_frequency = "quarterly"
    name = "risk_parity"
    version = "0.1.0"

    @staticmethod
    def _normalize_risk_budgets(configured: dict[str, float], universe: list[str]) -> np.ndarray:
        if not isinstance(configured, dict) or not universe:
            raise ValueError("risk_budgets must be a mapping for a nonempty universe.")
        budgets = np.asarray([float(configured.get(asset_id, 1 / len(universe))) for asset_id in universe])
        if not np.isfinite(budgets).all() or (budgets <= 0).any():
            raise ValueError("Every risk budget must be finite and strictly positive.")
        budgets /= budgets.max()
        return budgets / budgets.sum()

    def initialize(self, context: StrategyContext) -> None:
        context.runtime["opened"] = context.params.get("init_mode", "calculate") == "manual"
        context.runtime["rebalance_frequency"] = context.params.get("rebalance_frequency", self.default_rebalance_frequency)

    def should_check_rebalance(self, context: StrategyContext) -> bool:
        if not bool(context.runtime.get("opened", False)):
            return True
        return super().should_check_rebalance(context)

    def generate_theoretical_targets(self, context: StrategyContext) -> TargetPortfolio | None:
        universe = context.rebalance_asset_ids()
        if not universe:
            return None

        opening = not context.runtime.get("opened", False)
        if opening and self._calendar_index(context) < int(context.params.get("init_calc_days", 30)):
            return None
        target = self._inverse_vol_target(context, universe)
        if opening and target is not None:
            context.runtime["opened"] = True
        return target

    @staticmethod
    def _historical_returns(
        context: StrategyContext, universe: list[str], default_window: int = 120,
    ) -> pd.DataFrame | None:
        """统一估计频率、回望窗口与最小样本数，保留各策略的求解方式。"""
        window = int(context.params.get("rolling_window", context.params.get("ewma_span", default_window)))
        min_periods = int(context.params.get("min_periods", context.params.get("ewma_min_periods", 20)))
        prices = context.data.get_price_frame(
            universe, context.date, use_nav=bool(context.params.get("use_nav", False)),
        )
        if prices is None or prices.empty:
            return None
        prices.index = pd.to_datetime(prices.index)
        frequency = context.params.get("estimation_freq", "daily")
        if frequency in {"weekly", "monthly"}:
            divisor = 5 if frequency == "weekly" else 20
            prices = prices.resample("W" if frequency == "weekly" else pd.offsets.MonthEnd()).last().dropna()
            window = max(2, int(window / divisor))
            min_periods = max(2, int(min_periods / divisor))
        if len(prices) < min_periods + 1:
            return None
        returns = prices.pct_change().dropna().tail(window)
        return returns if len(returns) >= min_periods else None

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        
        returns = self._historical_returns(context, universe)
        if returns is None:
            return None
        vol_multipliers = context.params.get("vol_multipliers", {})
        if vol_multipliers:
            for col, mult in vol_multipliers.items():
                if col in returns.columns:
                    returns[col] = returns[col] * float(mult)

        X = returns.values
        T, N = X.shape
        if N == 0:
            return None
            
        Sigma = np.cov(X, rowvar=False)
        if N == 1:
            Sigma = np.array([[Sigma]])
            
        try:
            weights = self._solve_risk_parity(Sigma)
        except Exception:
            weights = np.ones(N) / N
            
        return TargetPortfolio({asset_id: float(weights[i]) for i, asset_id in enumerate(universe)})

    def _solve_risk_parity(self, Sigma: np.ndarray) -> np.ndarray:
        N = Sigma.shape[0]
        
        try:
            min_eig = np.min(np.real(np.linalg.eigvals(Sigma)))
            if min_eig < 1e-6:
                Sigma = Sigma + (1e-6 - min_eig) * np.eye(N)
        except Exception:
            Sigma = Sigma + 1e-6 * np.eye(N)
            
        exposures = self._risk_budget_exposures(Sigma, np.ones(N))
        return exposures / np.maximum(exposures.sum(), 1e-8)

    @staticmethod
    def _risk_budget_exposures(covariance: np.ndarray, budgets: np.ndarray) -> np.ndarray:
        """Solve one quadratic per asset in each coordinate-descent sweep."""
        diagonal = np.diag(covariance)
        exposures = 1.0 / np.sqrt(np.maximum(diagonal, 1e-8))
        for _ in range(100):
            previous = exposures.copy()
            for i, budget in enumerate(budgets):
                cross = covariance[i] @ exposures - diagonal[i] * exposures[i]
                variance = max(diagonal[i], 1e-8)
                root = np.sqrt(cross**2 + 4 * variance * budget)
                exposures[i] = (root - cross) / (2 * variance)
            if np.max(np.abs(exposures - previous)) < 1e-6:
                break
        return exposures


class RiskParityEWMAStrategy(RiskParityStrategy):
    name = "risk_parity_ewma"
    version = "0.1.0"

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        sample = self._volatility_sample(context, universe)
        if sample is None:
            return None
        _, volatility = sample
        inv_vol = 1.0 / volatility
        weights = inv_vol / inv_vol.sum()
        return TargetPortfolio({asset_id: float(weights[asset_id]) for asset_id in universe})

    @staticmethod
    def _volatility_sample(
        context: StrategyContext, universe: list[str],
    ) -> tuple[pd.DataFrame, pd.Series] | None:
        ewma_span = int(context.params.get("ewma_span", 60))
        ewma_min_periods = int(context.params.get("ewma_min_periods", 20))
        use_nav = bool(context.params.get("use_nav", False))
        estimation_freq = context.params.get("estimation_freq", "daily")
        
        price_frame = context.data.get_price_frame(universe, context.date, use_nav=use_nav)
        if price_frame is None or price_frame.empty:
            return None
            
        # Convert index to DatetimeIndex for resampling
        price_frame.index = pd.to_datetime(price_frame.index)
        
        if estimation_freq == "weekly":
            price_frame = price_frame.resample("W").last().dropna()
            span = max(2, int(ewma_span / 5))
            min_p = max(2, int(ewma_min_periods / 5))
        elif estimation_freq == "monthly":
            price_frame = price_frame.resample(pd.offsets.MonthEnd()).last().dropna()
            span = max(2, int(ewma_span / 20))
            min_p = max(2, int(ewma_min_periods / 20))
        else:
            span = ewma_span
            min_p = ewma_min_periods

        if len(price_frame) < min_p + 1:
            return None
        returns = price_frame.pct_change()
        vol_multipliers = context.params.get("vol_multipliers", {})
        if vol_multipliers:
            for col, mult in vol_multipliers.items():
                if col in returns.columns:
                    returns[col] = returns[col] * float(mult)
        volatility = returns.ewm(span=span, min_periods=min_p, adjust=False).std().iloc[-1]
        volatility = volatility[volatility > 0]
        if len(volatility) != len(universe):
            return None
        return price_frame, volatility


class RiskParityEWMADrawdownRecoveryStrategy(RiskParityEWMAStrategy):
    name = "risk_parity_ewma_dd_recovery"
    version = "0.1.0"

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        sample = self._volatility_sample(context, universe)
        if sample is None:
            return None
        price_frame, volatility = sample
        alpha = float(context.params.get("dd_penalty_alpha", 1.0))
        beta = float(context.params.get("dd_recovery_beta", 2.0))
        dd_window = int(context.params.get("dd_window", 30))
        
        # Nonlinear Threshold parameter
        penalty_threshold = float(context.params.get("dd_penalty_threshold", 0.025))

        # Calculate adjustments for each asset
        adjusted_vol = {}
        for asset_id in universe:
            hist = price_frame[asset_id]
            if len(hist) < 2:
                adjusted_vol[asset_id] = volatility[asset_id]
                continue
                
            curr_price = hist.iloc[-1]
            cum_max = hist.cummax().iloc[-1]
            current_dd = curr_price / cum_max - 1.0 if cum_max > 0 else 0.0
            
            hist_slice = hist.tail(dd_window)
            if len(hist_slice) > 0:
                cum_max_slice = hist_slice.cummax()
                dd_series = hist_slice / cum_max_slice - 1.0
                min_dd = dd_series.min()
            else:
                min_dd = current_dd
                
            # Apply nonlinear threshold on penalty
            # Only apply penalty if the absolute drawdown exceeds penalty_threshold
            dd_abs = abs(current_dd)
            if penalty_threshold > 0:
                # Step function activation
                penalty_term = alpha * dd_abs if dd_abs >= penalty_threshold else 0.0
            else:
                penalty_term = alpha * dd_abs
                
            # Calculate recovery term directly without trend filtering
            recovery = max(0.0, current_dd - min_dd)
            recovery_term = beta * recovery
                
            factor = 1.0 + penalty_term - recovery_term
            factor = max(0.1, factor)
            
            adjusted_vol[asset_id] = volatility[asset_id] * factor

        # Recalculate weights based on adjusted volatility
        inv_vol = {}
        for asset_id in universe:
            v = adjusted_vol[asset_id]
            inv_vol[asset_id] = 1.0 / v if v > 0 else 0.0
            
        sum_inv = sum(inv_vol.values())
        if sum_inv == 0:
            return None
            
        weights = {asset_id: val / sum_inv for asset_id, val in inv_vol.items()}
        return TargetPortfolio({asset_id: float(weights[asset_id]) for asset_id in universe})


class RiskParityLWCovStrategy(RiskParityStrategy):
    """
    基于 Ledoit-Wolf 协方差收缩的风险平价策略 (RiskParityLWCovStrategy)
    
    相比于仅基于逆波动率的传统风险平价，本策略引入了资产之间的相关性。
    使用 Ledoit-Wolf 收缩估计协方差矩阵，结合了样本协方差矩阵与常数相关系数目标矩阵，
    从而在保证协方差矩阵正定性的同时平滑了历史噪声。
    使用 Cyclical Coordinate Descent (CCD) 算法对风险平价权重进行精确求解。
    """
    name = "risk_parity_lw_cov"
    version = "0.1.0"

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        returns = self._historical_returns(context, universe)
        if returns is None:
            return None
        shrinkage_target = context.params.get("shrinkage_target", "constant_correlation")

        X = returns.values
        T, N = X.shape
        if N == 0:
            return None
            
        # 估算协方差矩阵 (Ledoit-Wolf 收缩)
        Sigma = self._estimate_covariance(X, shrinkage_target)
        
        # 求解风险平价权重
        try:
            weights = self._solve_risk_parity(Sigma)
        except Exception:
            # 如果求解失败，降级为等权重
            weights = np.ones(N) / N
            
        # 返回目标资产组合
        return TargetPortfolio({asset_id: float(weights[i]) for i, asset_id in enumerate(universe)})

    def _estimate_covariance(self, X: np.ndarray, target: str) -> np.ndarray:
        T, N = X.shape
        if N <= 1:
            return np.cov(X, rowvar=False).reshape(N, N)
            
        # 去均值
        X_demeaned = X - X.mean(axis=0)
        
        # 计算样本协方差
        S = np.dot(X_demeaned.T, X_demeaned) / T
        
        if target == "constant_correlation":
            # 提取对角方差和标准差
            var = np.diag(S)
            std = np.sqrt(np.maximum(var, 1e-8))
            
            # 计算相关系数矩阵
            R = S / np.outer(std, std)
            
            # 平均相关系数 (排除对角线)
            mean_corr = (R.sum() - N) / (N * (N - 1)) if N > 1 else 0.0
            
            # 目标矩阵 F (常数相关系数)
            F = mean_corr * np.outer(std, std)
            np.fill_diagonal(F, var)
            
            # 计算渐近方差和 pi
            try:
                Z = X_demeaned[:, :, None] * X_demeaned[:, None, :] - S[None, :, :]
                pi_mat = np.mean(Z**2, axis=0)
                pi = pi_mat.sum()
            except MemoryError:
                pi = 0.0
                pi_mat = np.zeros((N, N))
                for i in range(N):
                    for j in range(N):
                        val = np.mean((X_demeaned[:, i] * X_demeaned[:, j] - S[i, j])**2)
                        pi_mat[i, j] = val
                        pi += val
            
            # 计算渐近协方差和 rho
            rho = 0.0
            for i in range(N):
                rho += pi_mat[i, i]
                for j in range(N):
                    if i == j:
                        continue
                    asy_cov_ii_ij = np.mean((X_demeaned[:, i]**2 - var[i]) * (X_demeaned[:, i] * X_demeaned[:, j] - S[i, j]))
                    asy_cov_jj_ij = np.mean((X_demeaned[:, j]**2 - var[j]) * (X_demeaned[:, i] * X_demeaned[:, j] - S[i, j]))
                    term = mean_corr * (std[j] / std[i] * asy_cov_ii_ij + std[i] / std[j] * asy_cov_jj_ij) / 2.0
                    rho += term
                    
            # 样本协方差与目标矩阵的平方距离 gamma
            gamma = np.sum((S - F)**2)
            
            if gamma == 0:
                delta = 0.0
            else:
                delta = (pi - rho) / T / gamma
                delta = max(0.0, min(1.0, delta))
                
            Sigma = delta * F + (1.0 - delta) * S
            return Sigma
        else:
            # 默认：如果不匹配常数相关系数，则采用简单的对角线收缩
            var = np.diag(S)
            F = np.diag(var)
            delta = 0.1
            Sigma = delta * F + (1.0 - delta) * S
            return Sigma


class RiskParityGerberStrategy(RiskParityLWCovStrategy):
    """
    基于 Gerber 稳健统计量相关性过滤的风险平价策略 (RiskParityGerberStrategy)
    
    相比于传统的风险平价策略，本策略引入了 Gerber 稳健相关系数来过滤历史收益率中的噪声与异常值。
    当收益率绝对值超过设定的阈值时才被视为有显著运动，从而通过同向/异向显著运动天数占有效天数的比例
    计算相关性。对于可能不满足半正定（PSD）的 Gerber 相关系数矩阵，使用高稳定性谱裁剪与重构
    （Spectral Truncation and Renormalization）算法强制正定化，最终利用 CCD 算法精确求解风险平价权重。
    """
    name = "risk_parity_gerber"
    version = "0.1.0"

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        
        returns = self._historical_returns(context, universe)
        if returns is None:
            return None
        gerber_c = float(context.params.get("gerber_c", 0.5))  # 阈值比例因子，默认 0.5

        X = returns.values
        T, N = X.shape
        if N == 0:
            return None
            
        # 1. 计算资产收益率样本标准差
        std = np.std(X, axis=0, ddof=1)
        std = np.maximum(std, 1e-8)  # 避免标准差为零
        
        # 2. 计算 Gerber 状态矩阵 U
        # 对每个资产，如果 R_t >= c * std_i，记为 1.0；如果 R_t <= -c * std_i，记为 -1.0；否则为 0.0
        U = np.zeros_like(X)
        for i in range(N):
            threshold = gerber_c * std[i]
            U[X[:, i] >= threshold, i] = 1.0
            U[X[:, i] <= -threshold, i] = -1.0
            
        # 3. 计算 Gerber 相关系数矩阵 G
        G = np.zeros((N, N))
        for i in range(N):
            for j in range(N):
                if i == j:
                    G[i, j] = 1.0
                    continue
                u_i = U[:, i]
                u_j = U[:, j]
                
                # 同号且不为0的时刻数
                n_plus = np.sum((u_i == u_j) & (u_i != 0.0))
                # 异号且不为0的时刻数
                n_minus = np.sum((u_i == -u_j) & (u_i != 0.0) & (u_j != 0.0))
                # 双方均落于中性区间的时刻数
                n_zero = np.sum((u_i == 0.0) & (u_j == 0.0))
                
                denom = n_plus + n_minus + n_zero
                if denom > 0:
                    G[i, j] = (n_plus - n_minus) / denom
                else:
                    G[i, j] = 0.0
                    
        # 4. 正定化相关系数矩阵 (Spectral Truncation and Renormalization)
        try:
            eigenvals, eigenvecs = np.linalg.eigh(G)
            eigenvals = np.maximum(eigenvals, 1e-8)
            G_clipped = eigenvecs @ np.diag(eigenvals) @ eigenvecs.T
            d_clipped = np.sqrt(np.diag(G_clipped))
            G_psd = G_clipped / np.outer(d_clipped, d_clipped)
            G_psd = (G_psd + G_psd.T) / 2.0
        except Exception:
            G_psd = np.eye(N)
            
        # 5. 构建协方差矩阵 Sigma = D * G_psd * D
        Sigma = np.diag(std) @ G_psd @ np.diag(std)
        
        # 6. 用 CCD 算法求解风险平价权重
        try:
            weights = self._solve_risk_parity(Sigma)
        except Exception:
            weights = np.ones(N) / N
            
        return TargetPortfolio({asset_id: float(weights[idx]) for idx, asset_id in enumerate(universe)})


class RiskParityEWMACovStrategy(RiskParityLWCovStrategy):
    """
    基于 EWMA 指数加权全协方差矩阵的风险平价策略 (RiskParityEWMACovStrategy)

    传统风险平价（risk_parity / risk_parity_lw_cov）在滚动窗口内对所有历史观测等权
    估计协方差，对近期的市场状态切换反应迟钝；而 risk_parity_ewma 虽对波动率做了
    EWMA 指数衰减加权，却仅用逆波动率（inverse-vol）配权，完全丢弃了资产间相关性信息。

    本策略采用经典 RiskMetrics 思路，对滚动窗口内的收益率施加指数时间衰减权重，
    同时估计**方差与相关性**构成的全协方差矩阵 Σ（近端观测权重更高），再叠加少量对角
    收缩以保证数值正定性，最后用 Cyclical Coordinate Descent (CCD) 求解等风险贡献权重。
    相比 Ledoit-Wolf，它对近期相关性结构变化更敏感；相比纯 EWMA 逆波动率，它保留了
    分散化所依赖的相关性结构。
    """
    name = "risk_parity_ewma_cov"
    version = "0.1.0"

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:

        returns = self._historical_returns(context, universe, default_window=250)
        if returns is None:
            return None
        ewma_cov_span = int(context.params.get("ewma_cov_span", context.params.get("ewma_span", 90)))
        shrinkage = float(context.params.get("ewma_cov_shrinkage", 0.1))
        frequency = context.params.get("estimation_freq", "daily")
        divisor = {"weekly": 5, "monthly": 20}.get(frequency)
        span = max(2, int(ewma_cov_span / divisor)) if divisor else ewma_cov_span

        X = returns.values
        T, N = X.shape
        if N == 0:
            return None

        # 1. 构造指数时间衰减权重（最近的观测权重最高）。span -> lambda 的标准换算。
        lam = 1.0 - 2.0 / (span + 1.0)
        lam = min(max(lam, 0.0), 0.9999)
        ages = np.arange(T - 1, -1, -1)  # 最旧观测 age 最大，权重最小
        w = lam ** ages
        w_sum = w.sum()
        if w_sum <= 0:
            w = np.ones(T) / T
        else:
            w = w / w_sum

        # 2. 加权去均值并估计 EWMA 全协方差矩阵 Σ = (X-μ)' diag(w) (X-μ)
        mu = np.average(X, axis=0, weights=w)
        Xd = X - mu
        Sigma = (Xd * w[:, None]).T @ Xd
        Sigma = (Sigma + Sigma.T) / 2.0  # 数值对称化

        # 3. 对角收缩（向各资产自身方差收缩），平滑相关性噪声并保证正定性
        if shrinkage > 0:
            D = np.diag(np.diag(Sigma))
            Sigma = (1.0 - shrinkage) * Sigma + shrinkage * D

        # 4. 用基类 CCD 求解器求解等风险贡献权重（含特征值正定化兜底）
        try:
            weights = self._solve_risk_parity(Sigma)
        except Exception:
            weights = np.ones(N) / N

        return TargetPortfolio({asset_id: float(weights[idx]) for idx, asset_id in enumerate(universe)})
