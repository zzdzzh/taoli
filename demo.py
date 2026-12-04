"""
Polymarket 单边价值演示。不访问网络，也不下单。

    python demo.py
"""

from __future__ import annotations

import sys

from src.value_bet import ValueSettings, build_demo_board, select_value_bet, settle_pnl

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")


def main() -> None:
    match, cases = build_demo_board()
    settings = ValueSettings(min_edge=0.03, kelly_fraction=0.25, max_stake_pct=0.05,
                             fee_pct=2.0, slippage_pct=0.5)
    bankroll = 100000.0

    print("=" * 60)
    print("Polymarket 单边价值演示（离线）")
    print("=" * 60)
    print(f"盘口: {match.home_team} vs {match.away_team}")
    for quote in match.quotes:
        print(f"  {quote.outcome_name:8s} 卖价 {quote.raw_price:.2f}  赔率 {quote.odds:.2f}")
    print("优势门槛 3%，四分之一凯利，单笔不超过资金的 5%。")
    print("押错会亏掉本金和手续费。")

    taken = None
    for forecast, label in cases:
        print("\n" + "-" * 60)
        print(f"{label}: {forecast.note}")
        bet = select_value_bet(match, forecast, settings, bankroll)
        if bet is None:
            print("  → 不开仓：没有方向达到优势门槛")
            continue
        print(f"  → {bet.outcome_name} 胜率 {bet.model_prob:.1%} 卖价 {bet.ask:.2f}")
        print(f"    扣费后优势 {bet.edge:.2%} | 模拟投入 {bet.stake:.2f} | 手续费 {bet.fee:.2f}")
        if taken is None:
            taken = bet

    if taken is None:
        raise SystemExit("示例里应至少有一笔达到门槛")

    print("\n" + "=" * 60)
    print(f"同一笔 {taken.outcome_name}，两种赛果")
    print("=" * 60)
    win = settle_pnl(taken, taken.outcome)
    lose = settle_pnl(taken, "away" if taken.outcome != "away" else "home")
    print(f"  押中净利: {win:+.2f}")
    print(f"  押错净利: {lose:+.2f}")
    if win <= 0 or lose >= 0:
        raise SystemExit("结算方向不对")

    from pathlib import Path
    import tempfile

    from src.paper_trade import PaperTradeEngine
    from src.value_bet import load_forecasts

    state = Path(tempfile.mkdtemp()) / "paper.json"
    engine = PaperTradeEngine(initial_bankroll=bankroll, state_path=state)
    pos = engine.try_open_value(taken)
    if pos is None:
        raise SystemExit("模拟盘没有开仓")
    lost = engine.settle(pos.id, "away" if taken.outcome != "away" else "home")
    if lost.net_profit >= 0:
        raise SystemExit("押错后净利应小于 0")
    print(f"\n模拟盘押错结算: {lost.net_profit:+.2f}，余额 {engine.portfolio.bankroll:,.2f}")

    bad = Path(tempfile.mkdtemp()) / "forecasts.yaml"
    bad.write_text(
        "forecasts:\n  - home_team: A\n    away_team: B\n    home: 0.9\n    away: 0.9\n",
        encoding="utf-8",
    )
    if load_forecasts(bad):
        raise SystemExit("胜率之和不为 1 时不应启用")

    print("\n演示结束。把你的胜率写进 forecasts.yaml 后运行 python main.py")


if __name__ == "__main__":
    main()
