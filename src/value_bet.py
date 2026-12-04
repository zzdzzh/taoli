"""Polymarket 单边价值下注。

用你自己的胜率对比 Polymarket 可成交卖价。期望优势够了才给出模拟注码。
不会向 Polymarket 下单。判断错了，这笔本金和手续费都会亏掉。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .converters import polymarket_price_to_odds, utc_to_china_str
from .models import MatchOdds, OddsQuote
from .team_matcher import normalize_team

logger = logging.getLogger(__name__)

DRAW_NAMES = {"draw", "tie", "x", "平", "平局"}


@dataclass
class Forecast:
    """一场比赛的主观胜率。probs 的键是 home / draw / away，相对 home_team、away_team。"""

    home_team: str
    away_team: str
    probs: dict[str, float]
    note: str = ""
    enabled: bool = True


@dataclass
class ValueBet:
    """一笔单边模拟注。"""

    match: MatchOdds
    outcome: str
    outcome_name: str
    model_prob: float
    ask: float
    odds: float
    exec_odds: float
    edge: float
    kelly: float
    stake: float
    fee: float

    def summary(self) -> str:
        return "\n".join([
            f"【价值】{self.match.home_team} vs {self.match.away_team}",
            f"  联赛: {self.match.league} | 开赛: {utc_to_china_str(self.match.commence_time)}",
            f"  方向: {self.outcome_name} ({self.outcome})",
            f"  你的胜率: {self.model_prob:.1%} | 卖价: {self.ask:.3f} | 赔率: {self.odds:.2f}",
            f"  扣费后优势: {self.edge:.2%} | 凯利: {self.kelly:.2%}",
            f"  模拟投入: {self.stake:.2f} | 手续费: {self.fee:.2f}",
            "  ※ 单边预测。结果不对时，本金和手续费都会亏掉。不会自动下单。",
        ])


@dataclass
class ValueSettings:
    min_edge: float = 0.03
    kelly_fraction: float = 0.25
    max_stake_pct: float = 0.05
    fee_pct: float = 2.0
    slippage_pct: float = 0.5
    forecasts_path: str = "forecasts.yaml"

    @classmethod
    def from_config(cls, config: dict[str, Any], forecasts_path: str | None = None) -> "ValueSettings":
        raw = config.get("value_bet") or {}
        path = forecasts_path or raw.get("forecasts") or "forecasts.yaml"
        return cls(
            min_edge=float(raw.get("min_edge", 0.03)),
            kelly_fraction=float(raw.get("kelly_fraction", 0.25)),
            max_stake_pct=float(raw.get("max_stake_pct", 0.05)),
            fee_pct=float(raw.get("fee_pct", 2.0)),
            slippage_pct=float(raw.get("slippage_pct", 0.5)),
            forecasts_path=str(path),
        )


def load_forecasts(path: str | Path) -> list[Forecast]:
    """读取胜率文件。enabled: false 的条目跳过。"""
    file = Path(path)
    if not file.exists():
        logger.warning("胜率文件不存在: %s", file)
        return []
    with file.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    items = data.get("forecasts") or []
    forecasts: list[Forecast] = []
    for item in items:
        if not item or item.get("enabled", True) is False:
            continue
        try:
            forecasts.append(_parse_forecast(item))
        except ValueError as e:
            logger.warning("跳过无效预测 %s vs %s: %s",
                           item.get("home_team"), item.get("away_team"), e)
    return forecasts


def _parse_forecast(item: dict[str, Any]) -> Forecast:
    home = str(item.get("home_team") or "").strip()
    away = str(item.get("away_team") or "").strip()
    if not home or not away:
        raise ValueError("缺少 home_team 或 away_team")

    probs: dict[str, float] = {}
    if any(k in item for k in ("home", "draw", "away")):
        for key in ("home", "draw", "away"):
            if key in item and item[key] is not None:
                probs[key] = float(item[key])
    else:
        for name, value in (item.get("outcomes") or {}).items():
            slot = _outcome_slot(str(name), home, away)
            if slot is None:
                raise ValueError(f"无法识别结果 {name}")
            probs[slot] = float(value)

    if not probs:
        raise ValueError("没有胜率")
    for key, prob in probs.items():
        if prob <= 0 or prob >= 1:
            raise ValueError(f"{key} 胜率须在 0 和 1 之间")
    total = sum(probs.values())
    if abs(total - 1.0) > 0.02:
        raise ValueError(f"胜率之和为 {total:.3f}，须接近 1")
    return Forecast(
        home_team=home,
        away_team=away,
        probs=probs,
        note=str(item.get("note") or ""),
        enabled=True,
    )


def _outcome_slot(name: str, home: str, away: str) -> str | None:
    if name.strip().lower() in DRAW_NAMES or name.strip() in DRAW_NAMES:
        return "draw"
    norm = normalize_team(name)
    if norm == normalize_team(home):
        return "home"
    if norm == normalize_team(away):
        return "away"
    return None


def align_probs(match: MatchOdds, forecast: Forecast) -> dict[str, float] | None:
    """把预测对齐到这场比赛的主客方向。主客对调时交换胜率。"""
    fh = normalize_team(forecast.home_team, match.sport, match.league)
    fa = normalize_team(forecast.away_team, match.sport, match.league)
    mh = normalize_team(match.home_team, match.sport, match.league)
    ma = normalize_team(match.away_team, match.sport, match.league)
    if fh == mh and fa == ma:
        return dict(forecast.probs)
    if fh == ma and fa == mh:
        swapped = {}
        if "home" in forecast.probs:
            swapped["away"] = forecast.probs["home"]
        if "away" in forecast.probs:
            swapped["home"] = forecast.probs["away"]
        if "draw" in forecast.probs:
            swapped["draw"] = forecast.probs["draw"]
        return swapped
    return None


def best_polymarket_quote(match: MatchOdds, outcome: str) -> OddsQuote | None:
    quotes = [
        q for q in match.quotes
        if q.outcome == outcome and q.bookmaker == "polymarket" and q.odds > 1.0
    ]
    if not quotes:
        return None
    return max(quotes, key=lambda q: q.odds)


def quote_edge(
    prob: float,
    odds: float,
    fee_pct: float,
    slippage_pct: float,
) -> tuple[float, float] | None:
    """返回 (扣费后优势, 执行赔率)。优势 = 胜率 × 执行赔率 / (1+手续费) - 1。"""
    exec_odds = odds * (1.0 - slippage_pct / 100.0)
    if exec_odds <= 1.0:
        return None
    fee_frac = fee_pct / 100.0
    edge = prob * exec_odds / (1.0 + fee_frac) - 1.0
    return edge, exec_odds


def select_value_bet(
    match: MatchOdds,
    forecast: Forecast,
    settings: ValueSettings,
    bankroll: float,
) -> ValueBet | None:
    """同一场只保留优势最大、且达到门槛的一个方向。"""
    probs = align_probs(match, forecast)
    if not probs or bankroll <= 0:
        return None

    best: ValueBet | None = None
    fee_frac = settings.fee_pct / 100.0
    for outcome, prob in probs.items():
        quote = best_polymarket_quote(match, outcome)
        if quote is None:
            continue
        priced = quote_edge(prob, quote.odds, settings.fee_pct, settings.slippage_pct)
        if priced is None:
            continue
        edge, exec_odds = priced
        if edge < settings.min_edge:
            continue
        decimal_edge = exec_odds / (1.0 + fee_frac) - 1.0
        if decimal_edge <= 0:
            continue
        kelly = edge / decimal_edge
        outlay = bankroll * settings.kelly_fraction * kelly
        cap = min(bankroll * settings.max_stake_pct, bankroll)
        outlay = min(outlay, cap)
        if outlay <= 0:
            continue
        stake = outlay / (1.0 + fee_frac)
        fee = stake * fee_frac
        candidate = ValueBet(
            match=match,
            outcome=outcome,
            outcome_name=quote.outcome_name or outcome,
            model_prob=prob,
            ask=quote.raw_price or (1.0 / quote.odds),
            odds=quote.odds,
            exec_odds=exec_odds,
            edge=edge,
            kelly=kelly,
            stake=stake,
            fee=fee,
        )
        if best is None or candidate.edge > best.edge:
            best = candidate
    return best


def scan_value_bets(
    matches: list[MatchOdds],
    forecasts: list[Forecast],
    settings: ValueSettings,
    bankroll: float,
) -> list[ValueBet]:
    """按优势从高到低分配注码，后一笔用剩余资金。"""
    found: list[tuple[float, ValueBet, MatchOdds, Forecast]] = []
    for match in matches:
        for forecast in forecasts:
            if align_probs(match, forecast) is None:
                continue
            bet = select_value_bet(match, forecast, settings, bankroll)
            if bet is not None:
                found.append((bet.edge, bet, match, forecast))
    found.sort(key=lambda item: item[0], reverse=True)

    bets: list[ValueBet] = []
    cash = bankroll
    for _, _, match, forecast in found:
        bet = select_value_bet(match, forecast, settings, cash)
        if bet is None:
            continue
        bets.append(bet)
        cash -= bet.stake + bet.fee
        if cash <= 0:
            break
    return bets


def settle_pnl(bet: ValueBet, result_outcome: str) -> float:
    """单边结算净利。押中拿到执行赔率，押错亏掉本金和手续费。"""
    if result_outcome == bet.outcome:
        return bet.stake * bet.exec_odds - bet.stake - bet.fee
    return -(bet.stake + bet.fee)


def fetch_upcoming_polymarket(config: dict[str, Any]) -> list[MatchOdds]:
    """只拉 Polymarket 未开赛比赛。"""
    from .polymarket import PolymarketClient

    leagues = (config.get("sources") or {}).get("polymarket_leagues")
    matches = PolymarketClient().fetch_soccer_matches(leagues)
    now = datetime.now(timezone.utc)
    return [m for m in matches if m.commence_time > now]


def run_live(
    config: dict[str, Any],
    settings: ValueSettings,
    forecasts: list[Forecast],
    engine: Any,
    output_dir: str | Path = "reports",
) -> ValueRunReport:
    """拉 Polymarket 行情，按胜率模拟开仓，并写 Markdown 报告。"""
    from .converters import utc_to_china_str as to_cn

    upcoming = fetch_upcoming_polymarket(config)
    bets = scan_value_bets(upcoming, forecasts, settings, engine.portfolio.bankroll)
    opened = 0
    for bet in bets:
        pos = engine.try_open_value(bet)
        if pos is not None:
            opened += 1
    report = ValueRunReport(
        run_at=to_cn(datetime.now(timezone.utc)),
        matches_scanned=len(upcoming),
        forecasts_loaded=len(forecasts),
        bets=bets,
        opened=opened,
        bankroll=engine.portfolio.bankroll,
        note="模拟盘只记录在本地。Polymarket 账户里的单需要你自己在网页上下。",
    )
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    text = report.to_markdown()
    (out / "latest.md").write_text(text, encoding="utf-8")
    if bets:
        ts = to_cn(datetime.now(timezone.utc), "%Y%m%d_%H%M%S")
        (out / f"value_{ts}.md").write_text(text, encoding="utf-8")
    return report


def build_demo_board() -> tuple[MatchOdds, list[tuple[Forecast, str]]]:
    """离线示例：同一场 Polymarket 卖价，配三种主观胜率。"""
    commence = datetime(2026, 7, 15, 20, 0, tzinfo=timezone.utc)
    match = MatchOdds(
        sport="demo",
        league="世界杯半决赛",
        home_team="France",
        away_team="Spain",
        commence_time=commence,
        quotes=[
            OddsQuote("polymarket", "home", polymarket_price_to_odds(0.40), "France",
                      platform="prediction", raw_price=0.40),
            OddsQuote("polymarket", "draw", polymarket_price_to_odds(0.28), "Draw",
                      platform="prediction", raw_price=0.28),
            OddsQuote("polymarket", "away", polymarket_price_to_odds(0.34), "Spain",
                      platform="prediction", raw_price=0.34),
        ],
    )
    cases = [
        (Forecast("France", "Spain", {"home": 0.50, "draw": 0.26, "away": 0.24},
                  note="主胜胜率明显高于卖价"), "有优势"),
        (Forecast("France", "Spain", {"home": 0.41, "draw": 0.28, "away": 0.31},
                  note="胜率贴近卖价"), "优势不足"),
        (Forecast("Spain", "France", {"home": 0.24, "draw": 0.26, "away": 0.50},
                  note="主客写反，应对齐到 France"), "主客对调"),
    ]
    return match, cases


@dataclass
class ValueRunReport:
    run_at: str
    matches_scanned: int
    forecasts_loaded: int
    bets: list[ValueBet] = field(default_factory=list)
    opened: int = 0
    bankroll: float = 0.0
    note: str = ""

    def to_markdown(self) -> str:
        lines = [
            "# Polymarket 价值预测",
            "",
            f"**运行时间:** {self.run_at}",
            f"**已启用预测:** {self.forecasts_loaded} 场",
            f"**Polymarket 未开赛:** {self.matches_scanned} 场",
            "",
            "单边下注。胜率来自 `forecasts.yaml`，不是模型自动算出来的。",
            "结果不对时亏掉本金和手续费。这里只记模拟盘，不会自动下单。",
            "",
            "## 扫描概况",
            "",
            "| 指标 | 数值 |",
            "|------|------|",
            f"| 未开赛比赛 | {self.matches_scanned} |",
            f"| 启用的预测 | {self.forecasts_loaded} |",
            f"| 达到优势门槛 | {len(self.bets)} |",
            f"| 本次模拟开仓 | {self.opened} |",
            f"| 模拟资金 | {self.bankroll:,.2f} |",
            "",
        ]
        if self.bets:
            lines += [
                "## 本次价值注",
                "",
                "| 比赛 | 方向 | 胜率 | 卖价 | 优势 | 投入 |",
                "|------|------|------|------|------|------|",
            ]
            for bet in self.bets:
                lines.append(
                    f"| {bet.match.home_team} vs {bet.match.away_team} "
                    f"| {bet.outcome_name} | {bet.model_prob:.1%} | {bet.ask:.3f} "
                    f"| {bet.edge:.2%} | {bet.stake:.2f} |"
                )
            lines.append("")
        else:
            lines += [
                "## 本次价值注",
                "",
                "没有达到优势门槛的方向。在 `forecasts.yaml` 里写上你的胜率，并把 `enabled` 设为 true。",
                "",
            ]
        if self.note:
            lines += [self.note, ""]
        return "\n".join(lines)
