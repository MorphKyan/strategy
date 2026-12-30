"""实盘镜像组合入口：reconcile（导入真实持仓）、plan（出明日下单票）、cycle（一键环路）。

用法（从仓库根运行，相对路径按 platform/ 解析）：

  # ① 收盘后导入真实持仓（券商 App 抄下来存成两列 CSV：code,quantity[,cost_basis]）
  .\\env\\Scripts\\python.exe platform\\scripts\\run_live_cycle.py reconcile ^
      --config configs\\domestic_rolling_bond_10y.yaml --holdings my_holdings.csv --cash 12345.67

  # ①b 当日有本金出入时必须申报 --external-flow（申购为正、赎回为负）：
  #    份额化核算按当日单位净值增发/注销份额，单位净值曲线连续，收益率不被资金出入污染。
  #    cost_basis 建议抄券商真实成本价，已实现/浮动盈亏拆分才准确。
  .\\env\\Scripts\\python.exe platform\\scripts\\run_live_cycle.py reconcile ^
      --config ... --holdings my_holdings.csv --cash 62345.67 --external-flow 50000

  # ①c 忘记申报的补救：amend-flow 只改该日的申赎标注（估值行冻结不动），
  #    份额链从首行重放，补报与当时申报的结果精确等价。
  .\\env\\Scripts\\python.exe platform\\scripts\\run_live_cycle.py amend-flow ^
      --config ... --date 2026-07-20 --external-flow 50000

  # ② 生成明日下单票（打印到终端，同时落盘 tickets/ticket_<date>.csv/.txt）
  .\\env\\Scripts\\python.exe platform\\scripts\\run_live_cycle.py plan ^
      --config configs\\domestic_rolling_bond_10y.yaml [--notify]

  # ③ 一键环路（适合 Windows 任务计划每个工作日收盘后调用）：
  #    sync 分红表与行情 → （提供 --holdings 时）reconcile → plan → （--notify 时）推送
  #    非交易日/数据未更新到当日时自动跳过，不会重复出票
  .\\env\\Scripts\\python.exe platform\\scripts\\run_live_cycle.py cycle ^
      --config configs\\domestic_rolling_bond_10y.yaml --sync --notify

推送渠道零配置：设环境变量 RQ_SERVERCHAN_KEY（Server酱/微信）或
RQ_SMTP_HOST/RQ_SMTP_USERNAME/RQ_SMTP_PASSWORD/RQ_SMTP_TO（邮件）即自动启用，
详见 src/platform_core/notify.py 模块注释。

任务计划注册【必须用 PowerShell，勿用 schtasks】——schtasks /TR 有 261 字符
上限且超长时**静默截断**（2026-07-15 实测：--shadow sim_r8_permanent_shadow
被截成 sim_r8_permanent_s，影子组合连续数晚推进失败无人察觉）：

  $action = New-ScheduledTaskAction -Execute "D:\\qcy_project\\strategy\\env\\Scripts\\python.exe" `
      -Argument "D:\\qcy_project\\strategy\\platform\\scripts\\run_live_cycle.py cycle --config configs\\r8_permanent_real_fixed_weight_threshold.yaml --portfolio live_r8_permanent_100k --sync --notify --shadow sim_r8_permanent_shadow"
  $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At 19:00
  Register-ScheduledTask -TaskName "RetailQuant Live Cycle" -Action $action -Trigger $trigger

注册后务必回读校验参数完整（截断不报错）：
  (Get-ScheduledTask "RetailQuant Live Cycle").Actions.Arguments

推送分两条：组合日报（总值/日变动/权重，markdown）每个交易日必发；
触发调仓时下单票作为独立第二条发送。每日估值同时追加进 real_nav.csv。

reconcile/plan 单独使用时，跑之前先同步行情（sync_all_market_data.py），
否则会被 7 天数据新鲜度闸门拦下。环路设计见 platform/docs/next_phase_blueprint.md §5。
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# 票据含中文，Windows 默认 GBK 控制台会乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from src.platform_core.live import LivePortfolio
from src.platform_core.notify import send_notification


DIVIDEND_SYNC_TIMEOUT_SECONDS = 60


def sync_dividends(config_path: Path, data_dir: Path) -> str | None:
    """行情更新后检查分红和拆分；普通网络故障给出警告，明确的金额冲突阻止出票。

    用子进程是因为 AKShare 的请求没有超时，上游挂起时只能靠杀进程保住日报。
    """
    command = [sys.executable, str(ROOT / "scripts" / "fetch_etf_dividends.py"),
               "--config", str(config_path), "--data-dir", str(data_dir)]
    try:
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                              timeout=DIVIDEND_SYNC_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"分红表更新失败（{type(exc).__name__}: {exc}），沿用本地分红表继续。")
    else:
        print(done.stdout)
        if done.returncode == 0:
            return None
        if done.returncode == 2:
            raise ValueError(f"公司行为有未解决的数据冲突，不估值或出票：{done.stderr}")
        print(f"分红表更新失败，沿用本地分红表继续：\n{done.stderr}")
    return "⚠️ 今日分红及拆分检查未成功；沿用已核实事件。若有新公告，本期净值和份额请与券商核对。"


def notify_and_report(title: str, text: str, config: dict, portfolio: LivePortfolio | None = None) -> bool:
    mail = {}
    if portfolio is not None and (config.get("notify") or {}).get("daily_charts") and title.startswith("组合日报 "):
        day = title.split()[1]
        title = f"组合日报 {day}"
        try:
            from src.platform_core.live_email import build_daily_email
            body, images, annual = build_daily_email(config, portfolio.portfolio_dir, day, text)
            mail = {"html_body": body, "inline_images": images}
            text = f"成立以来年化收益 {annual}（252个交易日复利折算）\n\n{text}"
        except Exception as exc:  # noqa: BLE001 - 绘图故障不能阻断文字日报与订单提醒。
            # 缺少真实历史时保留正文，不能把未知归因画成零或阻断订单提醒。
            print(f"日报图表生成失败（{type(exc).__name__}: {exc}），回退文字日报。")
            text += "\n\n图表暂不可用：历史数据核对或绘图失败，请检查运行日志与账户台账。"
    ok = send_notification(title, text, config.get("notify"), **mail)
    print("推送成功" if ok else "推送失败或未配置渠道（票已落盘，见上方路径）")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="LivePortfolio: reconcile real holdings and plan next-day orders.")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", required=True, help="Platform YAML config path.")
    common.add_argument("--portfolio", help="Live portfolio id. Defaults to live_<config stem>.")
    common.add_argument("--asof-date", default=date.today().isoformat(), help="As-of date, YYYY-MM-DD. Defaults to today.")
    common.add_argument("--output-root", help="Override results/live_portfolios root (mainly for tests).")

    p_reconcile = sub.add_parser("reconcile", parents=[common], help="Overwrite state from real holdings CSV.")
    p_reconcile.add_argument("--holdings", type=Path, required=True, help="CSV with header code,quantity[,cost_basis].")
    p_reconcile.add_argument("--cash", required=True, type=float, help="Real account cash balance.")
    p_reconcile.add_argument(
        "--external-flow",
        type=float,
        default=0.0,
        help="当日外部申赎金额（申购为正、赎回为负）。份额按当日单位净值增发/注销，收益率不受资金出入污染。",
    )

    sub.add_parser("audit-dividends", parents=[common], help="只读逐笔对比冻结股息、当前公布口径和登记日份额。")
    p_plan = sub.add_parser("plan", parents=[common], help="Generate next-day order ticket from current state.")
    p_plan.add_argument("--notify", action="store_true", help="Push the ticket via configured channels.")

    p_amend = sub.add_parser(
        "amend-flow",
        parents=[common],
        help="补报/修正历史某日的申赎金额（估值行不动，份额链从头重放，与当时申报等价）。",
    )
    p_amend.add_argument("--date", required=True, help="要修正的估值日, YYYY-MM-DD（须已存在于 real_nav）。")
    p_amend.add_argument("--external-flow", required=True, type=float, help="该日正确的申赎金额（申购为正、赎回为负）。")

    p_cycle = sub.add_parser("cycle", parents=[common], help="sync -> [reconcile] -> plan -> [notify]; skips non-trading days.")
    p_cycle.add_argument("--holdings", type=Path, help="Optional holdings CSV; omit to plan from the last reconciled state.")
    p_cycle.add_argument("--cash", type=float, help="Real cash balance, required together with --holdings.")
    p_cycle.add_argument(
        "--external-flow",
        type=float,
        default=0.0,
        help="当日外部申赎金额（须与 --holdings/--cash 同时提供）。",
    )
    p_cycle.add_argument("--sync", action="store_true", help="Force market data sync even if config data.fetch is false.")
    p_cycle.add_argument("--notify", action="store_true", help="Push the ticket via configured channels.")
    p_cycle.add_argument("--force", action="store_true", help="Plan from the latest bar even if asof is not a trading day.")
    p_cycle.add_argument("--shadow", help="Shadow sim portfolio id to advance to the plan date (for monthly attribution).")

    args = parser.parse_args()
    config_path = (ROOT / args.config).resolve()
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    portfolio_id = args.portfolio or f"live_{config_path.stem}"
    portfolio = LivePortfolio(portfolio_id, config, output_root=args.output_root)

    if args.command == "audit-dividends":
        checks = portfolio.audit_dividends(args.asof_date)
        print(json.dumps(checks, ensure_ascii=False, indent=2))
        return 2 if any(r["status"] != "matched" for r in checks) else 0

    if args.command == "reconcile":
        result = portfolio.reconcile(
            ROOT / args.holdings,
            cash=args.cash,
            asof_date=args.asof_date,
            external_flow=args.external_flow,
        )
        if args.external_flow:
            print(f"已申报{'申购' if args.external_flow > 0 else '赎回'} {args.external_flow:+,.2f} 元（份额按当日单位净值调整）")
        print(f"已对齐真实持仓: {result.portfolio_id} @ {result.asof_date}")
        print(f"现金 {result.cash:,.2f} + 持仓市值 {result.positions_value:,.2f} = 总值 {result.total_value:,.2f}")
        print(f"状态: {result.state_path}")
        return 0

    if args.command == "amend-flow":
        result = portfolio.amend_flow(args.date, args.external_flow)
        print(f"已修正 {result['date']} 申赎: {result['old_flow']:+,.2f} → {result['new_flow']:+,.2f} 元")
        if result["changed"]:
            print("受影响的单位净值（重放后）:")
            for item in result["changed"]:
                print(f"  {item['date']}: {item['unit_nav_before'] or '—'} → {item['unit_nav_after']}")
        else:
            print("单位净值链无变化（金额与原申报一致）。")
        return 0

    if args.command == "plan":
        result = portfolio.plan(asof_date=args.asof_date)
        print(result.text)
        print()
        print(f"票据: {result.ticket_txt}")
        if result.ticket_csv:
            print(f"明细: {result.ticket_csv}")
        if args.notify:
            title = f"调仓提醒 {result.plan_date}" if result.has_target else f"组合无操作 {result.plan_date}"
            notify_and_report(title, result.text, config)
        return 0

    # cycle
    holdings = ROOT / args.holdings if args.holdings else None
    dividend_warning = None

    def refresh_actions():
        nonlocal dividend_warning
        dividend_warning = sync_dividends(config_path, portfolio.market_dir)

    def notifier(title: str, text: str) -> bool:
        if dividend_warning and title.startswith("组合日报 "):
            text = f"{dividend_warning}\n\n{text}"  # 置顶，手机推送预览才看得到
        return notify_and_report(title, text, config, portfolio)

    result = portfolio.cycle(
        asof_date=args.asof_date,
        holdings_csv=holdings,
        cash=args.cash,
        do_sync=True if args.sync else None,
        after_market_sync=refresh_actions if args.sync else None,
        notifier=notifier if args.notify else None,
        force=args.force,
        external_flow=args.external_flow,
    )
    if result.preserved_plan:
        print("补录前的当日建议已冻结；不重算、不重发。")
        return 0
    if result.skipped_non_trading:
        print(f"{args.asof_date} 不是交易日（或行情尚未更新到当日），本次跳过。--force 可强制按最近交易日出票。")
        return 0
    if result.reconciled:
        print("已按 --holdings 对齐真实持仓。")
    assert result.plan is not None
    print(result.plan.text)
    print()
    print(f"票据: {result.plan.ticket_txt}")
    if result.plan.ticket_csv:
        print(f"明细: {result.plan.ticket_csv}")

    if args.shadow:
        # 影子模拟组合每日跟跑（月度归因的模型侧，蓝图 A5）；失败不阻断日报环路
        from src.platform_core.sim import SimPortfolio
        from src.platform_core.storage import InMemoryStore

        store = InMemoryStore()
        try:
            shadow = SimPortfolio.load(args.shadow, config, store)
            shadow_result = shadow.advance(str(result.plan.plan_date))
            print(f"影子组合 {args.shadow} 已推进至 {result.plan.plan_date}（新增 {shadow_result.metrics.get('processed_days', 0)} 天）")
        except Exception as exc:  # noqa: BLE001
            print(f"影子组合推进失败（不影响主流程）: {exc}")
        finally:
            store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
