"""
Polymarket 价值模拟盘

用法:
    python simulate.py demo          # 离线演示（有优势、优势不足、押中、押错）
    python simulate.py live          # 拉 Polymarket 行情并按 forecasts.yaml 模拟开仓
    python simulate.py run           # 同 live，扫一次
    python simulate.py settle        # 结算持仓
    python simulate.py report        # 查看盈亏报告
    python simulate.py reset         # 重置模拟盘
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")


def _value_engine(args: argparse.Namespace):
    from src.paper_trade import PaperTradeEngine
    from src.scanner import load_config
    from src.value_bet import ValueSettings, load_forecasts

    config = load_config(args.config)
    settings = ValueSettings.from_config(config)
    if not Path(settings.forecasts_path).is_absolute():
        settings.forecasts_path = str(ROOT / settings.forecasts_path)
    engine = PaperTradeEngine(initial_bankroll=args.bankroll, state_path=args.state)
    return config, settings, load_forecasts(settings.forecasts_path), engine


def cmd_live(args: argparse.Namespace) -> int:
    """拉 Polymarket 行情，按胜率文件模拟开仓并写报告。"""
    import logging

    from src.value_bet import run_live

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    load_dotenv(ROOT / ".env")

    if getattr(args, "reset", False):
        from src.paper_trade import PaperTradeEngine
        PaperTradeEngine(initial_bankroll=args.bankroll, state_path=args.state).reset(args.bankroll)
        print(f"模拟盘已重置，初始资金: {args.bankroll:,.2f}")

    output = getattr(args, "output", None) or str(ROOT / "reports")
    config, settings, forecasts, engine = _value_engine(args)
    print(f"Polymarket 价值模拟盘 | 已启用预测 {len(forecasts)} 场")
    if not forecasts:
        print("提示: forecasts.yaml 里没有 enabled 的预测，本次不会开仓")

    def once() -> None:
        report = run_live(config, settings, forecasts, engine, output)
        print(f"\n[{report.run_at}] 未开赛 {report.matches_scanned} 场 | "
              f"价值注 {len(report.bets)} 笔 | 开仓 {report.opened} 笔 | "
              f"余额 {report.bankroll:,.2f}")
        print(f"报告: {output}/latest.md")

    if args.loop:
        print(f"循环扫描，间隔 {args.interval} 秒，Ctrl+C 停止")
        try:
            while True:
                once()
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\n已停止")
    else:
        once()
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """离线演示：优势够了才下，押中赚钱，押错亏本金。"""
    from demo import main as demo_main
    demo_main()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """扫一次 Polymarket，并记入模拟盘。"""
    return cmd_live(args)


def cmd_settle(args: argparse.Namespace) -> int:
    """结算持仓"""
    from src.paper_trade import PaperTradeEngine
    from src.results import auto_settle_open_positions

    engine = PaperTradeEngine(state_path=args.state)

    if args.home and args.away and args.result:
        settled = engine.settle_by_match(args.home, args.away, args.result, args.date)
        print(f"手动结算 {len(settled)} 笔")
    else:
        n = auto_settle_open_positions(engine)
        print(f"自动结算 {n} 笔")

    print(engine.report())
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from src.paper_trade import PaperTradeEngine

    engine = PaperTradeEngine(state_path=args.state)
    print(engine.report())
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    from src.paper_trade import PaperTradeEngine

    engine = PaperTradeEngine(state_path=args.state)
    engine.reset(args.bankroll)
    print(f"模拟盘已重置，初始资金: {engine.portfolio.bankroll:,.2f}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Polymarket 价值模拟盘")
    sub = parser.add_subparsers(dest="command")

    # live - 实时模拟盘
    p_live = sub.add_parser("live", help="实时数据模拟盘并生成报告")
    p_live.add_argument("-c", "--config", default=str(ROOT / "config.yaml"))
    p_live.add_argument("--bankroll", type=float, default=100000)
    p_live.add_argument("--stake", type=float, default=10000)
    p_live.add_argument("--max-arb-index", type=float, default=0.98)
    p_live.add_argument("--slippage", type=float, default=0.5)
    p_live.add_argument("--fx-loss", type=float, default=0.3)
    p_live.add_argument("--state", default=str(ROOT / "data" / "paper_state.json"))
    p_live.add_argument("--output", default=str(ROOT / "reports"))
    p_live.add_argument("--no-sportsbooks", action="store_true")
    p_live.add_argument("--reset", action="store_true", help="运行前重置模拟盘")
    p_live.add_argument("--loop", action="store_true", help="循环扫描")
    p_live.add_argument("--interval", type=int, default=60, help="循环间隔秒数")

    # demo
    p_demo = sub.add_parser("demo", help="场景回测")
    p_demo.add_argument("--stake", type=float, default=10000)
    p_demo.add_argument("--max-arb-index", type=float, default=0.98)
    p_demo.add_argument("--slippage", type=float, default=0.5)
    p_demo.add_argument("--fx-loss", type=float, default=0.3)

    # run
    p_run = sub.add_parser("run", help="扫描并模拟开仓")
    p_run.add_argument("-c", "--config", default=str(ROOT / "config.yaml"))
    p_run.add_argument("--bankroll", type=float, default=100000)
    p_run.add_argument("--stake", type=float, default=10000)
    p_run.add_argument("--max-arb-index", type=float, default=0.98)
    p_run.add_argument("--slippage", type=float, default=0.5)
    p_run.add_argument("--fx-loss", type=float, default=0.3)
    p_run.add_argument("--state", default=str(ROOT / "data" / "paper_state.json"))
    p_run.add_argument("--no-sportsbooks", action="store_true")
    p_run.add_argument("--loop", action="store_true")
    p_run.add_argument("--interval", type=int, default=120)

    # settle
    p_settle = sub.add_parser("settle", help="结算持仓")
    p_settle.add_argument("--state", default=str(ROOT / "data" / "paper_state.json"))
    p_settle.add_argument("--home", help="手动结算主队")
    p_settle.add_argument("--away", help="手动结算客队")
    p_settle.add_argument("--result", choices=["home", "draw", "away"])
    p_settle.add_argument("--date", help="比赛日期 YYYY-MM-DD")

    # report
    p_report = sub.add_parser("report", help="查看报告")
    p_report.add_argument("--state", default=str(ROOT / "data" / "paper_state.json"))

    # reset
    p_reset = sub.add_parser("reset", help="重置模拟盘")
    p_reset.add_argument("--bankroll", type=float, default=100000)
    p_reset.add_argument("--state", default=str(ROOT / "data" / "paper_state.json"))

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 0

    cmds = {
        "live": cmd_live,
        "demo": cmd_demo,
        "run": cmd_run,
        "settle": cmd_settle,
        "report": cmd_report,
        "reset": cmd_reset,
    }
    return cmds[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
