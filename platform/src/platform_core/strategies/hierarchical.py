"""Asset allocation using hierarchical clustering."""

from __future__ import annotations

import numpy as np

from src.platform_core.models import TargetPortfolio
from src.platform_core.strategies.risk_parity import RiskParityLWCovStrategy, RiskParityStrategy
from src.platform_core.strategy import StrategyContext


class HierarchicalRiskParityStrategy(RiskParityStrategy):
    """
    基于层次风险平价 (HRP) 的多资产 ETF 组合优化策略 (HierarchicalRiskParityStrategy)
    
    相比于传统风险平价（RP），HRP 采用层次聚类将相关资产进行分群，然后通过准对角化和
    递归二分法，分配各层级的投资权重。这种方法在不计算逆协方差矩阵的情况下即可进行配置，
    从而有效避免了在资产高相关或协方差矩阵病态时的数学求解不稳定性，显著降低了样本外波动和换手率。
    """
    name = "hrp"
    version = "0.1.0"

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        
        returns = self._historical_returns(context, universe)
        if returns is None:
            return None

        X = returns.values
        T, N = X.shape
        if N <= 1:
            return TargetPortfolio({asset_id: 1.0 / max(1, N) for asset_id in universe})
            
        # 计算样本协方差矩阵和相关系数矩阵
        cov = np.cov(X, rowvar=False).reshape(N, N)
        # 避免单资产或极小方差除以0，添加微小扰动
        diag_var = np.diag(cov)
        std = np.sqrt(np.maximum(diag_var, 1e-8))
        corr = cov / np.outer(std, std)
        # 数值截断确保 corr 在 [-1, 1] 内
        corr_clipped = np.clip(corr, -1.0, 1.0)
        
        # 1. 距离矩阵计算 d_ij = sqrt( (1 - rho_ij) / 2 )
        D = np.sqrt(0.5 * (1.0 - corr_clipped))
        
        # 2. 凝聚层次聚类（Single Linkage 单联动）
        clusters = [[i] for i in range(N)]
        while len(clusters) > 1:
            min_dist = float('inf')
            best_p, best_q = -1, -1
            for p in range(len(clusters)):
                for q in range(p + 1, len(clusters)):
                    # 簇之间叶子节点两两距离的最小值
                    dist = min(D[i, j] for i in clusters[p] for j in clusters[q])
                    if dist < min_dist:
                        min_dist = dist
                        best_p, best_q = p, q
            # 合并簇
            c_p = clusters[best_p]
            c_q = clusters[best_q]
            clusters.pop(max(best_p, best_q))
            clusters.pop(min(best_p, best_q))
            clusters.append(c_p + c_q)
            
        # 凝聚树构建完成，此时 clusters[0] 便是准对角化 (Quasi-Diagonalization) 重新排序后的叶子节点序列
        quasi_order = clusters[0]
        
        # 3. 递归平分权重分配 (Recursive Bisection)
        weights = np.zeros(N)
        
        def recursive_bisection(order: list[int], w_factor: float) -> None:
            if len(order) == 0:
                return
            if len(order) == 1:
                weights[order[0]] = w_factor
                return
                
            # 二分拆分
            k = len(order) // 2
            left_order = order[:k]
            right_order = order[k:]
            
            # 计算左半部分的局部逆方差权重和虚拟投资组合方差
            cov_left = cov[np.ix_(left_order, left_order)]
            diag_left = np.diag(cov_left)
            inv_var_left = 1.0 / np.maximum(diag_left, 1e-8)
            w_left = inv_var_left / np.sum(inv_var_left)
            V_left = float(np.dot(w_left, np.dot(cov_left, w_left)))
            
            # 计算右半部分的局部逆方差权重和虚拟投资组合方差
            cov_right = cov[np.ix_(right_order, right_order)]
            diag_right = np.diag(cov_right)
            inv_var_right = 1.0 / np.maximum(diag_right, 1e-8)
            w_right = inv_var_right / np.sum(inv_var_right)
            V_right = float(np.dot(w_right, np.dot(cov_right, w_right)))
            
            # 计算左右两部分资产的分配比重
            if V_left + V_right <= 0:
                alpha = 0.5
            else:
                alpha = V_right / (V_left + V_right)
                
            recursive_bisection(left_order, w_factor * alpha)
            recursive_bisection(right_order, w_factor * (1.0 - alpha))
            
        # 开始递归分配
        recursive_bisection(quasi_order, 1.0)
        
        # 组合 HRP 目标资产权重
        return TargetPortfolio({asset_id: float(weights[i]) for i, asset_id in enumerate(universe)})


class ClusterRepresentativeDampedRiskParityStrategy(RiskParityLWCovStrategy):
    """
    基于聚类代表性与切换阻尼的渐进式 ETF 筛选与轮动风险平价策略 (ClusterRepresentativeDampedRiskParityStrategy)
    
    本策略在 Ledoit-Wolf 协方差收缩风险平价的基础上，引入了两大核心创新设计以解决资产重合与过度换手痛点：
    1. 聚类代表性渐进式筛选 (Clustering Representativeness-based Screening)：
       - 根据传入的 sleeve_mapping 类别映射，或在策略内部基于相关性系数（阈值默认 0.70）进行在线动态聚类，将资产分为不同的风险类别。
       - 在每个聚类内部，计算各资产与其他资产的平均相关性绝对值作为代表性得分 (Representativeness Score)。
       - 渐进式筛选：每个聚类内仅保留得分排名前 top_k_per_sleeve (默认 1) 的代表性资产，其余资产予以剔除（权重设为 0.0），规避同质化资产的过度暴露。
    2. 双重切换阻尼控制 (Dual Switching Damping Control)：
       - 资产切换阻尼 (Switching Damping)：在更新入选资产池时，引入 switching_threshold (默认 0.05) 优惠。只有新资产得分显著高于已持有的旧资产时，才执行替换，防止临界点的频繁鞭梢切换。
       - 权重平滑阻尼 (Weight Smoothing Damping)：如果触发调仓，最终调仓权重按 damping_factor (lambda，默认 1.0) 进行渐进式过渡：
         w_actual = (1 - lambda) * w_current + lambda * w_target，从而极大地平滑调仓过程中的交易磨损。
    """
    name = "cluster_representative_damped_risk_parity"
    version = "0.1.0"

    default_rebalance_frequency = "daily"

    def initialize(self, context: StrategyContext) -> None:
        super().initialize(context)
        context.runtime["selected_assets"] = []  # 记录上一期入选的资产列表

    def _inverse_vol_target(self, context: StrategyContext, universe: list[str]) -> TargetPortfolio | None:
        
        returns = self._historical_returns(context, universe)
        if returns is None:
            return None
        shrinkage_target = context.params.get("shrinkage_target", "constant_correlation")
        top_k = int(context.params.get("top_k_per_sleeve", 1))
        switching_threshold = float(context.params.get("switching_threshold", 0.05))
        sleeve_mapping = context.params.get("sleeve_mapping", None)

        X = returns.values
        T, N = X.shape
        if N == 0:
            return None
            
        # 1. 估算全量协方差矩阵与相关系数矩阵
        Sigma_full = self._estimate_covariance(X, shrinkage_target)
        
        # 提取标准差和相关系数矩阵
        std_full = np.sqrt(np.maximum(np.diag(Sigma_full), 1e-8))
        corr_full = Sigma_full / np.outer(std_full, std_full)
        corr_full = np.clip(corr_full, -1.0, 1.0)
        
        # 2. 确定资产所属的聚类（sleeve）
        if sleeve_mapping:
            # 建立类别到资产索引的映射
            categories = {}
            for i, asset_id in enumerate(universe):
                cat = sleeve_mapping.get(asset_id, "default_sleeve")
                categories.setdefault(cat, []).append(i)
        else:
            # 在线贪心聚类：如果两资产相关系数绝对值 >= 0.70，则归入同一聚类
            categories = {}
            visited = set()
            cat_count = 0
            for i in range(N):
                if i in visited:
                    continue
                cat_name = f"cluster_{cat_count}"
                categories[cat_name] = [i]
                visited.add(i)
                for j in range(i + 1, N):
                    if j not in visited and abs(corr_full[i, j]) >= 0.70:
                        categories[cat_name].append(j)
                        visited.add(j)
                cat_count += 1
                
        # 3. 计算每个资产在所属类别中的代表性得分 (同类资产平均相关性绝对值)
        rep_scores = np.zeros(N)
        for cat_name, idx_list in categories.items():
            if len(idx_list) <= 1:
                for idx in idx_list:
                    rep_scores[idx] = 1.0
            else:
                for idx in idx_list:
                    # 计算与本聚类内其他资产的平均绝对相关系数
                    others = [j for j in idx_list if j != idx]
                    rep_scores[idx] = np.mean(np.abs(corr_full[idx, others]))
                    
        # 4. 资产切换阻尼控制以决定入选的子资产池
        last_selected = context.runtime.setdefault("selected_assets", [])
        # 映射上一期入选资产的索引
        last_selected_indices = {universe.index(asset_id) for asset_id in last_selected if asset_id in universe}
        
        selected_indices = []
        for cat_name, idx_list in categories.items():
            # 计算本聚类内所有候选资产的调整得分
            adjusted_scores = []
            for idx in idx_list:
                score = rep_scores[idx]
                # 如果是上一期已入选的资产，增加切换优惠偏置
                if idx in last_selected_indices:
                    score += switching_threshold
                adjusted_scores.append((score, idx))
            
            # 按调整得分降序排列，选择前 top_k
            adjusted_scores.sort(key=lambda x: x[0], reverse=True)
            chosen = [idx for _, idx in adjusted_scores[:min(top_k, len(adjusted_scores))]]
            selected_indices.extend(chosen)
            
        # 记录本次入选的资产
        new_selected = [universe[idx] for idx in selected_indices]
        context.runtime["selected_assets"] = new_selected
        
        # 5. 对入选资产求解风险平价权重
        if not selected_indices:
            return None
            
        Sigma_sub = Sigma_full[np.ix_(selected_indices, selected_indices)]
        try:
            sub_weights = self._solve_risk_parity(Sigma_sub)
        except Exception:
            sub_weights = np.ones(len(selected_indices)) / len(selected_indices)
            
        # 将权重映射回全量资产
        weights_full = np.zeros(N)
        for i, idx in enumerate(selected_indices):
            weights_full[idx] = sub_weights[i]
            
        return TargetPortfolio({asset_id: float(weights_full[i]) for i, asset_id in enumerate(universe)})

    def should_rebalance(self, context: StrategyContext, target: TargetPortfolio) -> bool:
        prices = {asset_id: bar.close for asset_id, bar in context.bars.items()}
        current_weights = context.state.weights(prices)
        
        universe = context.rebalance_asset_ids()

        # 判断是否有资产发生了进出变化（轮动）
        last_selected = context.runtime.get("selected_assets", [])
        current_selected = [asset_id for asset_id in universe if current_weights.get(asset_id, 0.0) > 1e-4]
        
        # 如果当前持仓的资产组合与筛选出来的资产组合不同，则必须触发调仓
        portfolio_changed = set(last_selected) != set(current_selected)
        deviation_triggered = super().should_rebalance(context, target)
        
        return portfolio_changed or deviation_triggered

    def post_process_target(self, context: StrategyContext, target: TargetPortfolio) -> TargetPortfolio:
        damping_factor = float(context.params.get("damping_factor", 1.0))
        if damping_factor < 1.0:
            prices = {asset_id: bar.close for asset_id, bar in context.bars.items()}
            current_weights = context.state.weights(prices)
            if current_weights:
                universe = context.rebalance_asset_ids()
                damped_weights = {}
                for asset_id in universe:
                    w_curr = current_weights.get(asset_id, 0.0)
                    w_targ = target.weights.get(asset_id, 0.0)
                    damped_weights[asset_id] = (1.0 - damping_factor) * w_curr + damping_factor * w_targ

                total_w = sum(damped_weights.values())
                if total_w > 1.0 + 1e-9:
                    damped_weights = {asset_id: w / total_w for asset_id, w in damped_weights.items()}
                return TargetPortfolio(damped_weights)
        return target
