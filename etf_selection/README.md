# ETF Selection

This directory owns ETF screening and basket construction. It is intentionally separate from `platform/`; it only generates platform configs and optionally calls platform CLI commands.

## Workflow

1. Define ETF candidates by sleeve in `configs/etf_universe.yaml`.
2. Run sleeve screening:
Use `.\env\Scripts\python.exe` for venv/uv layouts, or substitute `.\env\python.exe` when the local environment exposes Python there.

```powershell
.\env\Scripts\python.exe etf_selection\scripts\screen_etf_sleeves.py --config etf_selection\configs\etf_universe.yaml
```

3. 自动摘要和明细写入 `etf_selection/results/screening/<运行ID>/`；最终报告见 [报告索引](reports/README.md)，按课题、发布日期直接归档。
4. 生成的平台运行配置写入 `etf_selection/results/configs/<课题键>/<运行ID>/`，默认课题为 `etf_sleeves`。正式配置、临时配置和历史保全输入的规则见 [配置说明](configs/README.md)。
5. Optional: run generated configs through the platform:

```powershell
.\env\Scripts\python.exe etf_selection\scripts\screen_etf_sleeves.py --config etf_selection\configs\etf_universe.yaml --run-experiments
```

筛选前会检查每个启用候选的行情是否可读、最新日期是否在最近 7 个自然日内，以及所有候选的末日是否一致。命令行遇到缺失、过期或不对齐时，会调用平台工具同步全部启用候选并复查。同步或复查失败时停止，且不写出筛选结果。

QDII 决策数据通过 `platform/scripts/read_etf_premium.py` 取得，统一剔除最近两个交易日尚未公布的净值观测。需先将净值同步至 `platform/data/etf_nav/<code>.csv`，并在候选中明确填写年费率 `ter`。缺数据时拒绝候选，不填入默认溢价或成本。报告分别列出同一可观测区间的复权市场价年化、累计净值年化及端点溢价；`expense_ratio` 仅表示披露年费率，不代表实际持有成本，评分权重使用同名字段。

## Design

- Sleeve screening is independent of platform internals.
- Backtests are delegated to `platform/scripts/run_platform_experiment.py`.
- `--run-experiments` 会读取 `paths.platform_base_config` 作为基线，运行同窗口对比及候选和基线的起点敏感性分析，默认 `default + stress`。多个候选使用同一窗口时共用一次基线敏感性分析。命令、阶段及输出写入 `platform_validation_runs.json`，任一步失败即停止并返回非零状态。
- 商品优先选择宽基，缺少合格宽基时可组合多个单商品 ETF。单资产与篮子共有历史门槛分别由 `selection.min_history_years`、`selection.min_common_history_years` 决定。

## Outputs

- `sleeve_rankings.csv`
- `basket_scores.csv`
- `report.md`
- `summary.json`
- `correlations/<sleeve>.csv`
- `correlations/basket_<id>.csv`
- generated platform configs
