"""用已经结算的气温盘回放限价单。

决策时刻是观测日前一天下午 6 点（当地）。当时的价格用最近一笔成交，
卖价按成交价再高一个最小报价档。限价单只在这之后、观测日中午之前成交过
不高于限价的价格时，算作成交。没成交的挂单盈亏是 0。

Open-Meteo 只保留最近几天的集合成员。更早的日期没有同一套预报，不补算。
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .weather_feed import WeatherFeed, yes_token_id
from .weather_limits import (
    SHANGHAI,
    Quote,
    WeatherBook,
    WeatherSettings,
    bucket_probability,
    build_quote,
    parse_bucket,
    parse_event_header,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Print:
    at: datetime
    price: float


def last_print_before(points: list[Print], moment: datetime, max_age: timedelta) -> float | None:
    """决策时刻之前、没有过期的最后一笔成交。"""
    chosen: Print | None = None
    for point in points:
        if point.at > moment or moment - point.at > max_age:
            continue
        if chosen is None or point.at > chosen.at:
            chosen = point
    if chosen is None:
        return None
    return chosen.price


def traded_at_or_below(
    points: list[Print],
    start: datetime,
    end: datetime,
    limit: float,
) -> bool:
    """挂单之后、截止时刻之前，有没有成交价落到限价上。"""
    for point in points:
        if start < point.at <= end and point.price <= limit + 1e-9:
            return True
    return False


def settlement_pnl(cost: float, shares: int, won: bool, filled: bool) -> float:
    if not filled:
        return 0.0
    if won:
        return round(shares - cost, 4)
    return round(-cost, 4)


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if isinstance(value, list):
        return value
    return []


def winning_label(markets: list[dict[str, Any]]) -> str | None:
    winners: list[str] = []
    for market in markets:
        outcomes = [str(item) for item in _as_list(market.get("outcomes"))]
        prices = _as_list(market.get("outcomePrices"))
        yes = None
        for index, name in enumerate(outcomes):
            if name.lower() != "yes" or index >= len(prices):
                continue
            try:
                yes = float(prices[index])
            except (TypeError, ValueError):
                yes = None
        if yes is not None and yes >= 0.99:
            label = (market.get("groupItemTitle") or "").strip()
            if label:
                winners.append(label)
    if len(winners) != 1:
        return None
    return winners[0]


def _worth_fetching(prob: float, settings: WeatherSettings) -> bool:
    """卖价还不知道时，先看概率有没有可能落进 8 到 25 个点。"""
    lowest_ask = max(settings.min_ask, prob - settings.max_edge)
    highest_ask = min(settings.max_ask, prob - settings.min_edge)
    return lowest_ask <= highest_ask + 1e-9


@dataclass
class ReplayTrade:
    city: str
    obs_date: str
    bucket: str
    model_prob: float
    ask: float
    limit_price: float
    shares: int
    cost: float
    filled: bool
    won: bool
    pnl: float
    winner: str


def render_week(trades: list[ReplayTrade], notes: list[str]) -> str:
    filled = [trade for trade in trades if trade.filled]
    wins = [trade for trade in filled if trade.won]
    pnl = round(sum(trade.pnl for trade in trades), 2)
    stake = round(sum(trade.cost for trade in filled), 2)
    lines = [
        "# 气温限价单一周回放",
        "",
        f"时间: {datetime.now(SHANGHAI).strftime('%Y-%m-%d %H:%M')} 北京时间",
        "",
        "这是已结算盘口的回放，不是以后的收入。挂单手续费按 0。",
        "成交价当作当时的市场价格，卖价按成交价再高一个报价档。",
        "只有挂单之后、观测日中午之前又成交到限价，才算这笔买到了。",
        "预报用的是 Open-Meteo 还留着的 GFS 集合成员。更早的日子成员是空的，没有拿别的数补上。",
        "一天只在前一晚挂一次，所以当天亏掉 30 美元就停，拦不住同一批单。卡住笔数的是 80 美元的未结算上限。",
        "",
    ]
    lines.extend(notes)
    lines.extend([
        "",
        f"挂出 {len(trades)} 笔，成交 {len(filled)} 笔，成交里押中 {len(wins)} 笔。",
        f"成交本金 {stake:.2f} 美元，盈亏 {pnl:+.2f} 美元。",
        "",
    ])
    if filled:
        largest = max(filled, key=lambda trade: trade.pnl)
        rest = round(pnl - largest.pnl, 2)
        lines.append(
            f"盈亏最大的一笔是 {largest.obs_date} {largest.city} {largest.bucket} {largest.pnl:+.2f} 美元。"
            f"去掉这一笔，其余盈亏 {rest:+.2f} 美元。"
        )
    lines.extend([
        "",
        "## 按天",
        "",
        "| 日期 | 挂出 | 成交 | 押中 | 本金 | 盈亏 |",
        "| --- | --- | --- | --- | --- | --- |",
    ])
    by_day: dict[str, list[ReplayTrade]] = defaultdict(list)
    for trade in trades:
        by_day[trade.obs_date].append(trade)
    for obs in sorted(by_day):
        group = by_day[obs]
        got = [trade for trade in group if trade.filled]
        hit = [trade for trade in got if trade.won]
        lines.append(
            f"| {obs} | {len(group)} | {len(got)} | {len(hit)} | "
            f"{sum(trade.cost for trade in got):.2f} | {sum(trade.pnl for trade in group):+.2f} |"
        )
    lines.extend([
        "",
        "## 每一笔",
        "",
        "| 日期 | 城市 | 买入 | 胜出 | 模型 | 卖价 | 限价 | 成交 | 盈亏 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for trade in sorted(trades, key=lambda item: (item.obs_date, -item.pnl)):
        lines.append(
            f"| {trade.obs_date} | {trade.city} | {trade.bucket} | {trade.winner} | "
            f"{trade.model_prob:.0%} | {trade.ask:.3f} | {trade.limit_price:.3f} | "
            f"{'是' if trade.filled else '否'} | {trade.pnl:+.2f} |"
        )
    if not trades:
        lines.append("|  |  |  |  |  |  |  |  |  |")
    lines.append("")
    return "\n".join(lines)


def _events_covering(feed: WeatherFeed, first: date, today: date) -> list[dict[str, Any]]:
    """按日期搜索。泛搜索只会停在最近两天，盖不住一周。"""
    months = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ]
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    day = first
    while day < today:
        query = f"highest temperature on {months[day.month - 1]} {day.day}"
        for page in range(1, 4):
            resp = feed.session.get(
                "https://gamma-api.polymarket.com/public-search",
                params={"q": query, "limit_per_type": 50, "page": page},
                timeout=feed.timeout,
            )
            resp.raise_for_status()
            added = 0
            for event in resp.json().get("events") or []:
                slug = event.get("slug") or ""
                title = event.get("title") or ""
                if not title.lower().startswith("highest temperature in ") or not slug or slug in seen:
                    continue
                seen.add(slug)
                found.append(event)
                added += 1
            if added == 0:
                break
        day += timedelta(days=1)
    return found


def run_week(settings: WeatherSettings, days: int = 7) -> tuple[list[ReplayTrade], list[str]]:
    feed = WeatherFeed()
    today_shanghai = datetime.now(SHANGHAI).date()
    first = today_shanghai - timedelta(days=days)
    events = _events_covering(feed, first, today_shanghai)
    kept: list[tuple[dict[str, Any], Any, str]] = []
    skipped_unresolved = 0
    for event in events:
        header = parse_event_header(
            event.get("title") or "",
            event.get("slug") or "",
            event.get("description") or "",
        )
        if header is None:
            continue
        if not (first <= header.obs_date < today_shanghai):
            continue
        winner = winning_label(event.get("markets") or [])
        if winner is None:
            skipped_unresolved += 1
            continue
        kept.append((event, header, winner))

    quotes: list[Quote] = []
    history: dict[str, list[Print]] = {}
    winners: dict[str, str] = {}
    member_days: set[str] = set()
    missing_members = 0
    missing_price = 0

    for event, header, winner in kept:
        airport = feed.geocode_airport(header.icao, header.station)
        if airport is None:
            continue
        try:
            zone = ZoneInfo(airport["timezone"])
        except Exception:
            logger.warning("时区无效: %s", airport.get("timezone"))
            continue
        try:
            daily = feed.ensemble_daily(
                airport["latitude"],
                airport["longitude"],
                airport["timezone"],
                past_days=days + 1,
            )
        except Exception as exc:
            logger.warning("集合预报失败 %s: %s", header.icao, exc)
            continue
        members = feed.member_highs(daily, header.obs_date.isoformat())
        if len(members) < settings.min_members:
            missing_members += 1
            continue
        member_days.add(header.obs_date.isoformat())
        winners[header.slug] = winner
        decision = datetime.combine(
            header.obs_date - timedelta(days=1), time(18, 0), tzinfo=zone,
        ).astimezone(timezone.utc)
        fill_end = datetime.combine(
            header.obs_date, time(12, 0), tzinfo=zone,
        ).astimezone(timezone.utc)
        jobs: list[tuple[Any, str, float, float]] = []
        for market in event.get("markets") or []:
            bucket = parse_bucket(market.get("groupItemTitle") or "")
            if bucket is None or bucket.unit != header.unit:
                continue
            token_id = yes_token_id(market)
            if not token_id:
                continue
            prob = bucket_probability(members, bucket)
            if not _worth_fetching(prob, settings):
                continue
            tick = float(market.get("orderPriceMinTickSize") or 0.01)
            min_shares = float(market.get("orderMinSize") or 5)
            jobs.append((bucket, token_id, tick, min_shares))

        def _load(token_id: str) -> tuple[str, list[Print]]:
            points = [
                Print(at, price) for at, price in feed.prices_history(token_id)
            ]
            return token_id, points

        loaded: dict[str, list[Print]] = {}
        for _bucket, token_id, _tick, _min_shares in jobs:
            if token_id in loaded:
                continue
            try:
                _token, points = _load(token_id)
            except Exception as exc:
                logger.warning("历史价格失败 %s: %s", token_id[:8], exc)
                continue
            loaded[token_id] = points

        for bucket, token_id, tick, min_shares in jobs:
            points = loaded.get(token_id) or []
            printed = last_print_before(points, decision, timedelta(hours=6))
            if printed is None:
                missing_price += 1
                continue
            ask = min(0.99, round(printed + tick, 6))
            bid = max(tick, round(printed - tick, 6))
            quote = build_quote(
                city=header.city,
                station=header.station,
                icao=header.icao,
                obs_date=header.obs_date.isoformat(),
                slug=header.slug,
                bucket=bucket,
                token_id=token_id,
                tick=tick,
                min_shares=min_shares,
                celsius_values=members,
                ask=ask,
                bid=bid,
                settings=settings,
                unit=header.unit,
            )
            if quote is None:
                continue
            quotes.append(quote)
            history[token_id] = points
            # 截止时刻挂在 quote 上不方便，用 token 再查一次窗口。下面统一用日期重建。

    # 把截止时刻存进闭包外的表
    windows: dict[str, tuple[datetime, datetime]] = {}
    for event, header, _winner in kept:
        airport = feed.geocode_airport(header.icao, header.station)
        if airport is None:
            continue
        try:
            zone = ZoneInfo(airport["timezone"])
        except Exception:
            continue
        windows[header.slug] = (
            datetime.combine(
                header.obs_date - timedelta(days=1), time(18, 0), tzinfo=zone,
            ).astimezone(timezone.utc),
            datetime.combine(
                header.obs_date, time(12, 0), tzinfo=zone,
            ).astimezone(timezone.utc),
        )

    trades: list[ReplayTrade] = []
    by_date: dict[str, list[Quote]] = defaultdict(list)
    for quote in quotes:
        by_date[quote.obs_date].append(quote)
    for obs in sorted(by_date):
        chosen, _note = WeatherBook().choose(
            by_date[obs], settings, date.fromisoformat(obs),
        )
        for order in chosen:
            start, end = windows.get(order.slug, (datetime.min.replace(tzinfo=timezone.utc), datetime.min.replace(tzinfo=timezone.utc)))
            points = history.get(order.token_id) or []
            filled = traded_at_or_below(points, start, end, order.limit_price)
            won = winners.get(order.slug) == order.bucket
            pnl = settlement_pnl(order.cost, order.shares, won, filled)
            trades.append(ReplayTrade(
                city=order.city,
                obs_date=order.obs_date,
                bucket=order.bucket,
                model_prob=order.model_prob,
                ask=order.ask,
                limit_price=order.limit_price,
                shares=order.shares,
                cost=order.cost,
                filled=filled,
                won=won and filled,
                pnl=pnl,
                winner=winners.get(order.slug, ""),
            ))

    spanned = sorted({header.obs_date.isoformat() for _event, header, _winner in kept})
    member_list = sorted(member_days)
    order_days = sorted({trade.obs_date for trade in trades})
    quiet = [day for day in member_list if day not in order_days]
    notes = [
        f"想回放的是 {first.isoformat()} 到 {today_shanghai.isoformat()} 之前，共 {days} 天。",
        f"这几天里已经结算、规则也写明取整的城市日是 {len(kept)} 个。",
        f"预报成员还在的观测日：{('、'.join(member_list) if member_list else '没有')}。",
        f"实际挂出限价单的观测日：{('、'.join(order_days) if order_days else '没有')}。",
        f"成员已经空了、所以没进模拟的城市日：{missing_members}。决策时刻前 6 小时没有成交、所以没报价的区间：{missing_price}。还没分出胜负的跳过 {skipped_unresolved} 个。",
        f"搜索里见到的观测日：{('、'.join(spanned) if spanned else '没有')}。",
    ]
    if quiet:
        notes.append(
            "这些观测日有预报，但没有一笔同时满足价差和 8 到 25 个点："
            + "、".join(quiet)
            + "。"
        )
    return trades, notes
