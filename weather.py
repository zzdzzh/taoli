"""Polymarket 每日最高气温限价单。

默认只扫描，把模型概率和卖价打印出来。
--paper 把限价单记在本地，不发给交易所。
--live 才会用钱包挂 post-only 买单，并且必须同时带 --confirm-live。

    python weather.py demo
    python weather.py scan
    python weather.py scan --paper
    python weather.py settle --city Paris --date 2026-12-05 --degrees 7
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from src.scanner import load_config
from src.weather_feed import WeatherFeed, yes_token_id
from src.weather_limits import (
    SHANGHAI,
    Quote,
    WeatherBook,
    WeatherOrder,
    WeatherSettings,
    build_quote,
    format_price,
    parse_bucket,
    parse_event_header,
    observation_in_window,
)

ROOT = Path(__file__).resolve().parent


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def _book_path(path: str) -> Path:
    target = Path(path)
    if not target.is_absolute():
        target = ROOT / target
    return target


def load_book(path: Path) -> WeatherBook:
    if not path.exists():
        return WeatherBook()
    raw = json.loads(path.read_text(encoding="utf-8"))
    orders = [WeatherOrder.from_dict(item) for item in raw.get("orders") or []]
    return WeatherBook(orders=orders)


def save_book(path: Path, book: WeatherBook) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"orders": [order.to_dict() for order in book.orders]}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def collect_quotes(config: dict, settings: WeatherSettings) -> tuple[list[Quote], dict[str, float]]:
    feed = WeatherFeed()
    events = feed.fetch_events(settings.max_pages)
    parsed_rows: list[tuple[dict, object, dict]] = []
    for event in events:
        if event.get("closed"):
            continue
        header = parse_event_header(
            event.get("title") or "",
            event.get("slug") or "",
            event.get("description") or "",
        )
        if header is None:
            continue
        try:
            airport = feed.geocode_airport(header.icao, header.station)
        except Exception as exc:
            logging.warning("机场坐标失败 %s: %s", header.icao, exc)
            continue
        if airport is None:
            continue
        try:
            local_today = datetime.now(ZoneInfo(airport["timezone"])).date()
        except Exception:
            logging.warning("时区无效: %s", airport.get("timezone"))
            continue
        if not observation_in_window(
            header.obs_date,
            local_today,
            skip_same_day=settings.skip_same_day,
            horizon_days=settings.horizon_days,
        ):
            continue
        parsed_rows.append((event, header, airport))

    token_ids: list[str] = []
    prepared: list[tuple] = []
    for event, header, airport in parsed_rows:
        try:
            daily = feed.ensemble_daily(
                airport["latitude"], airport["longitude"], airport["timezone"],
            )
        except Exception as exc:
            logging.warning("集合预报失败 %s: %s", header.icao, exc)
            continue
        members = feed.member_highs(daily, header.obs_date.isoformat())
        for market in event.get("markets") or []:
            if market.get("closed") or market.get("acceptingOrders") is False:
                continue
            bucket = parse_bucket(market.get("groupItemTitle") or "")
            if bucket is None or bucket.unit != header.unit:
                continue
            token_id = yes_token_id(market)
            if not token_id:
                continue
            tick = float(market.get("orderPriceMinTickSize") or 0.01)
            min_shares = float(market.get("orderMinSize") or 5)
            prepared.append((event, header, airport, bucket, token_id, tick, min_shares, members))
            token_ids.append(token_id)

    sides = feed.clob_sides(token_ids)
    quotes: list[Quote] = []
    asks: dict[str, float] = {}
    seen_tokens: set[str] = set()
    for event, header, airport, bucket, token_id, tick, min_shares, members in prepared:
        del event
        if token_id in seen_tokens:
            continue
        seen_tokens.add(token_id)
        bid, ask = sides.get(token_id, (None, None))
        if ask is None:
            continue
        asks[token_id] = ask
        if bid is None:
            continue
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
        if quote is not None:
            quotes.append(quote)
    logging.info(
        "气温事件 %d，有卖价的区间 %d，达到门槛 %d",
        len(parsed_rows),
        len(quotes),
        sum(1 for quote in quotes if quote.actionable),
    )
    return quotes, asks


def _quote_row(quote: Quote) -> str:
    limit = f"{quote.limit_price:.3f}" if quote.limit_price is not None else "—"
    shares = str(quote.shares) if quote.shares is not None else "—"
    return (
        f"| {quote.city} | {quote.obs_date} | {quote.bucket} | {quote.model_prob:.1%} "
        f"| {quote.ask:.3f} | {quote.edge:+.1%} | {limit} | {shares} |"
    )


def render_report(
    quotes: list[Quote],
    orders: list[WeatherOrder],
    note: str,
    max_edge: float,
) -> str:
    lines = [
        "# 气温区间限价单",
        "",
        f"时间: {datetime.now(SHANGHAI).strftime('%Y-%m-%d %H:%M')} 北京时间",
        "",
        "模型是 GFS 集合预报的日最高气温，结算看的是机场例行观测里的最高值，两者不是同一个数。",
        "挂单价在卖价下面，手续费按 0 计算。没有 --live --confirm-live 时不会发到钱包。",
        "",
    ]
    if note:
        lines.extend([note, ""])
    header = "| 城市 | 日期 | 区间 | 模型 | 卖价 | 优势 | 限价 | 份数 |"
    rule = "| --- | --- | --- | --- | --- | --- | --- | --- |"
    actionable = sorted(
        (quote for quote in quotes if quote.actionable),
        key=lambda quote: quote.edge,
        reverse=True,
    )
    wide = sorted(
        (quote for quote in quotes if quote.edge > max_edge),
        key=lambda quote: quote.edge,
        reverse=True,
    )
    lines.extend(["## 可以挂的限价", "", header, rule])
    if actionable:
        lines.extend(_quote_row(quote) for quote in actionable[:20])
    else:
        lines.append("|  |  |  |  |  |  |  |  |")
        lines.append("")
        lines.append("这次没有优势落在 8 到 25 个点之间的区间。")
    lines.extend([
        "",
        "## 优势过大，不挂",
        "",
        "这些区间模型和卖价差超过 25 个点。格点日最高经常比机场观测冷一两度，不把它们当成单。",
        "",
        header,
        rule,
    ])
    if wide:
        lines.extend(_quote_row(quote) for quote in wide[:10])
    else:
        lines.append("|  |  |  |  |  |  |  |  |")
    lines.append("")
    lines.append("## 新挂单")
    lines.append("")
    if not orders:
        lines.append("没有新的限价单。")
    for order in orders:
        lines.append(
            f"- {order.city} {order.obs_date} {order.bucket}："
            f"模型 {order.model_prob:.1%}，卖价 {order.ask:.3f}，"
            f"限价 {order.limit_price:.3f}，{order.shares} 份，"
            f"占用 {order.cost:.2f} 美元，状态 {order.status}"
        )
    lines.append("")
    return "\n".join(lines)


def write_report(text: str, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(SHANGHAI).strftime("%Y%m%d_%H%M%S")
    (output / f"weather_{stamp}.md").write_text(text, encoding="utf-8")
    (output / "weather_latest.md").write_text(text, encoding="utf-8")


def submit_post_only(client: object, order: WeatherOrder) -> tuple[bool, str]:
    response = client.place_limit_order(  # type: ignore[attr-defined]
        token_id=order.token_id,
        side="BUY",
        price=format_price(order.limit_price, order.tick),
        size=str(order.shares),
        post_only=True,
    )
    if not getattr(response, "ok", False):
        code = getattr(response, "code", "")
        message = getattr(response, "message", "")
        return False, f"{code} {message}".strip()
    order.exchange_order_id = str(getattr(response, "order_id", ""))
    status = str(getattr(response, "status", "live"))
    if status == "matched":
        order.status = "filled"
        order.filled_at = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    else:
        order.status = "resting"
    order.note = f"交易所状态 {status}"
    return True, order.exchange_order_id


def open_live_client():
    key = os.environ.get("POLYMARKET_PRIVATE_KEY", "").strip()
    if not key:
        raise RuntimeError("缺少环境变量 POLYMARKET_PRIVATE_KEY，没有发送任何订单")
    from polymarket import SecureClient

    wallet = os.environ.get("POLYMARKET_WALLET_ADDRESS", "").strip() or None
    return SecureClient.create(private_key=key, wallet=wallet)


def cmd_scan(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    settings = WeatherSettings.from_config(config)
    book = load_book(_book_path(args.state))
    quotes, asks = collect_quotes(config, settings)
    filled = book.mark_fills(asks, settings.min_ask)
    if filled:
        logging.info("纸面成交 %d 笔", len(filled))
    orders, note = book.choose(quotes, settings, datetime.now(SHANGHAI).date())
    placed: list[WeatherOrder] = []
    if args.live:
        if not args.confirm_live:
            print("真下单被拒绝。加上 --confirm-live 才会把限价单发到 Polymarket。")
            print(render_report(quotes, orders, "这次没有发送订单", settings.max_edge))
            return 2
        try:
            client_cm = open_live_client()
        except RuntimeError as exc:
            print(exc)
            return 2
        with client_cm as client:
            for order in orders:
                try:
                    ok, detail = submit_post_only(client, order)
                except Exception as exc:
                    print(f"下单失败 {order.city} {order.bucket}: {exc}")
                    continue
                if ok:
                    book.orders.append(order)
                    placed.append(order)
                    print(f"已挂单 {order.city} {order.bucket} @ {order.limit_price:.3f} id={detail}")
                else:
                    print(f"拒单 {order.city} {order.bucket}: {detail}")
    elif args.paper:
        book.orders.extend(orders)
        placed = orders
    text = render_report(
        quotes,
        placed if (args.paper or args.live) else orders,
        note,
        settings.max_edge,
    )
    if args.paper or args.live or filled:
        save_book(_book_path(args.state), book)
    write_report(text, Path(args.output) if Path(args.output).is_absolute() else ROOT / args.output)
    print(text)
    if not args.paper and not args.live:
        print("以上是扫描结果。加 --paper 才记入本地模拟盘，不会发给 Polymarket。")
    return 0


def cmd_settle(args: argparse.Namespace) -> int:
    book = load_book(_book_path(args.state))
    done = book.settle(
        city=args.city,
        obs_date=args.date,
        degree=args.degrees,
        bucket_lookup={},
    )
    save_book(_book_path(args.state), book)
    if not done:
        print(f"没有待结算的已成交持仓: {args.city} {args.date}")
        return 1
    for order in done:
        print(
            f"{order.city} {order.bucket} 整数度 {args.degrees} "
            f"盈亏 {order.pnl:+.2f} 美元"
        )
    return 0


def cmd_positions(args: argparse.Namespace) -> int:
    book = load_book(_book_path(args.state))
    if not book.orders:
        print("本地还没有气温限价单")
        return 0
    for order in book.orders:
        print(
            f"{order.status:8} {order.obs_date} {order.city} {order.bucket} "
            f"限价 {order.limit_price:.3f} x {order.shares} 盈亏 {order.pnl:+.2f}"
        )
    return 0


def cmd_demo() -> int:
    """离线检查取整、门槛、挂单价、灰尘卖价和结算。"""
    settings = WeatherSettings()
    celsius = [16.4] * 14 + [16.6] * 17
    bucket = parse_bucket("17°C")
    assert bucket is not None
    from src.weather_limits import bucket_probability, round_half_up, to_market_unit

    assert round_half_up(16.5) == 17
    assert round_half_up(-8.5) == -8
    assert round_half_up(-1.7) == -2
    assert round_half_up(to_market_unit(18.3, "F")) == 65
    assert round_half_up(to_market_unit(17.8, "F")) == 64
    assert round_half_up(to_market_unit(-22.5, "F")) == -8
    assert abs(bucket_probability(celsius, bucket) - 18 / 33) < 1e-9

    rich = build_quote(
        city="Paris",
        station="Paris-Le Bourget Airport",
        icao="LFPB",
        obs_date="2026-12-06",
        slug="demo",
        bucket=bucket,
        token_id="yes-17",
        tick=0.01,
        min_shares=5,
        celsius_values=celsius,
        ask=0.40,
        bid=0.32,
        settings=settings,
        unit="C",
    )
    assert rich is not None and rich.actionable
    assert rich.limit_price is not None and rich.limit_price < rich.ask
    assert rich.model_prob - rich.limit_price >= settings.min_edge - 1e-9
    assert rich.cost <= settings.max_stake_usd + 1e-6

    thin = build_quote(
        city="Paris",
        station="Paris-Le Bourget Airport",
        icao="LFPB",
        obs_date="2026-12-06",
        slug="demo",
        bucket=bucket,
        token_id="yes-thin",
        tick=0.01,
        min_shares=5,
        celsius_values=celsius,
        ask=0.70,
        bid=0.62,
        settings=settings,
        unit="C",
    )
    assert thin is not None and not thin.actionable

    book = WeatherBook()
    chosen, _note = book.choose([rich], settings, datetime(2026, 12, 4, tzinfo=SHANGHAI).date())
    assert len(chosen) == 1
    book.orders.extend(chosen)
    assert book.mark_fills({"yes-17": 0.001}, settings.min_ask) == []
    assert book.orders[0].status == "resting"
    filled = book.mark_fills({"yes-17": chosen[0].limit_price}, settings.min_ask)
    assert len(filled) == 1 and filled[0].status == "filled"
    won = book.settle(
        city="Paris",
        obs_date="2026-12-06",
        degree=17,
        bucket_lookup={"17°C": bucket},
    )
    assert won and won[0].pnl > 0

    lost_order = WeatherOrder.from_dict(chosen[0].to_dict())
    lost_order.id = "lost"
    lost_order.status = "filled"
    book.orders.append(lost_order)
    lost = book.settle(
        city="Paris",
        obs_date="2026-12-06",
        degree=10,
        bucket_lookup={"17°C": bucket},
    )
    assert any(order.pnl < 0 for order in lost)

    stopped = WeatherBook()
    stopped.orders.append(WeatherOrder(
        id="loss",
        token_id="x",
        slug="other",
        city="Tokyo",
        station="Haneda",
        obs_date="2026-12-05",
        bucket="15°C",
        unit="C",
        model_prob=0.4,
        ask=0.2,
        limit_price=0.2,
        shares=10,
        cost=2,
        status="settled",
        pnl=-30,
        settled_at="2026-12-04T12:00:00+08:00",
    ))
    blocked, reason = stopped.choose(
        [rich], settings, datetime(2026, 12, 4, tzinfo=SHANGHAI).date(),
    )
    assert blocked == [] and "亏损上限" in reason

    header = parse_event_header(
        "Highest temperature in Paris on December 5?",
        "highest-temperature-in-paris-on-december-5-2026",
        "reported at Paris-Le Bourget Airport (LFPB). "
        "whole degrees Celsius. rounded to the nearest whole degree.",
    )
    assert header is not None and header.icao == "LFPB" and header.unit == "C"
    skipped = parse_event_header(
        "Highest temperature in Hong Kong on December 4?",
        "highest-temperature-in-hong-kong-on-december-4-2026",
        "Hong Kong Observatory measures to one decimal place.",
    )
    assert skipped is None

    print("离线演示通过")
    print(f"  17°C 模型 {rich.model_prob:.1%}，卖价 {rich.ask:.2f}，限价 {rich.limit_price:.2f}，占用 {rich.cost:.2f} 美元")
    print(f"  卖价 {thin.ask:.2f} 时优势 {thin.edge:+.1%}，不挂单")
    print(f"  押中盈亏 {won[0].pnl:+.2f}，押错会亏掉本金")
    print(f"  当日亏损达到上限时: {reason}")
    return 0


def main() -> int:
    load_dotenv(ROOT / ".env")
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Polymarket 每日最高气温限价单")
    parser.add_argument("command", nargs="?", default="scan",
                        choices=["scan", "demo", "settle", "positions", "week"])
    parser.add_argument("--days", type=int, default=7, help="回放最近几天已结算的气温盘")
    parser.add_argument("-c", "--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--state", default="data/weather_state.json")
    parser.add_argument("--output", default=str(ROOT / "reports"))
    parser.add_argument("--paper", action="store_true", help="把限价单记入本地模拟盘")
    parser.add_argument("--live", action="store_true", help="向 Polymarket 挂 post-only 买单")
    parser.add_argument("--confirm-live", action="store_true", help="确认这笔会占用钱包里的钱")
    parser.add_argument("--city", default="")
    parser.add_argument("--date", default="")
    parser.add_argument("--degrees", type=int)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    setup_logging(args.verbose)

    if args.command == "demo":
        return cmd_demo()
    if args.command == "week":
        from src.weather_backtest import render_week, run_week

        trades, notes = run_week(WeatherSettings.from_config(load_config(args.config)), args.days)
        text = render_week(trades, notes)
        write_report_text = text
        output = Path(args.output) if Path(args.output).is_absolute() else ROOT / args.output
        output.mkdir(parents=True, exist_ok=True)
        (output / "weather_week.md").write_text(write_report_text, encoding="utf-8")
        print(text)
        print(f"报告已写入 {output / 'weather_week.md'}")
        return 0
    if args.command == "positions":
        return cmd_positions(args)
    if args.command == "settle":
        if not args.city or not args.date or args.degrees is None:
            print("结算需要 --city --date YYYY-MM-DD --degrees 整数度")
            return 2
        return cmd_settle(args)
    return cmd_scan(args)


if __name__ == "__main__":
    sys.exit(main())
