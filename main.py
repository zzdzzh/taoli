"""Polymarket 单边价值扫描。

读取 forecasts.yaml 里的胜率，对比 Polymarket 卖价。
达到优势门槛才打印模拟注码。不会自动下单。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from src.paper_trade import PaperTradeEngine
from src.scanner import load_config
from src.value_bet import ValueSettings, load_forecasts, run_live

ROOT = Path(__file__).resolve().parent


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def main() -> int:
    load_dotenv(ROOT / ".env")

    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Polymarket 单边价值扫描")
    parser.add_argument("-c", "--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--forecasts", help="胜率文件，默认用 config.value_bet.forecasts")
    parser.add_argument("--bankroll", type=float, default=100000)
    parser.add_argument("--state", default=str(ROOT / "data" / "paper_state.json"))
    parser.add_argument("-o", "--output", default=str(ROOT / "reports"), help="报告目录")
    parser.add_argument("--paper", action="store_true", help="写入模拟盘持仓")
    parser.add_argument("--loop", action="store_true", help="循环扫描")
    parser.add_argument("--interval", type=int, default=180)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    setup_logging(args.verbose)
    config = load_config(args.config)
    settings = ValueSettings.from_config(config, args.forecasts)
    if not Path(settings.forecasts_path).is_absolute():
        settings.forecasts_path = str(ROOT / settings.forecasts_path)

    engine = PaperTradeEngine(
        initial_bankroll=args.bankroll,
        state_path=args.state,
    )

    def once() -> int:
        forecasts = load_forecasts(settings.forecasts_path)
        print(f"已启用预测 {len(forecasts)} 场 | 模拟资金 {engine.portfolio.bankroll:,.2f}")
        if not args.paper:
            # 只估价，不改模拟盘余额。用当前余额计算注码。
            from src.value_bet import fetch_upcoming_polymarket, scan_value_bets
            upcoming = fetch_upcoming_polymarket(config)
            bets = scan_value_bets(upcoming, forecasts, settings, engine.portfolio.bankroll)
            print(f"Polymarket 未开赛 {len(upcoming)} 场 | 达到门槛 {len(bets)} 笔")
            if not forecasts:
                print("forecasts.yaml 里没有 enabled 的预测。写下胜率后再扫描。")
            for bet in bets:
                print("\n" + bet.summary())
            if not bets:
                print("没有达到优势门槛的方向。")
            print("\n这些是模拟注码，不会发到 Polymarket。加 --paper 才会记入本地模拟盘。")
            return 0

        report = run_live(config, settings, forecasts, engine, args.output)
        print(report.to_markdown())
        print(f"报告已写入 {args.output}/latest.md")
        return 0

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


if __name__ == "__main__":
    sys.exit(main())
