"""Polymarket 每日最高气温区间的限价单。

概率来自 GFS 集合预报的日最高气温。结算规则按市场说明：先换算到市场单位，
再把一半向上取整（朝正无穷）成整数度，看落在哪个区间。

只在卖价比模型概率至少低一个门槛时，在卖价下方挂买单。挂单不成交就不成交，
避免吃单。挂单手续费按 0 计。
"""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")

_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

_TITLE_RE = re.compile(
    r"^Highest temperature in (?P<city>.+?) on (?P<month>[A-Za-z]+) (?P<day>\d+)\?$"
)
_SLUG_DATE_RE = re.compile(
    r"on-(?P<month>[a-z]+)-(?P<day>\d{1,2})-(?P<year>\d{4})$"
)
_STATION_RE = re.compile(r"reported at (.+?) \(([A-Z]{4})\)")
_BUCKET_RE = re.compile(
    r"^(?:(?P<lo>-?\d+)\s*[-–]\s*(?P<hi>-?\d+)|(?P<single>-?\d+))"
    r"\s*°\s*(?P<unit>[CFcf])"
    r"(?:\s+or\s+(?P<tail>below|higher|above))?$"
)


def round_half_up(value: float) -> int:
    """一半向上取整，朝正无穷。16.5 → 17，-8.5 → -8。"""
    return math.floor(value + 0.5)


def to_market_unit(celsius: float, unit: str) -> float:
    if unit == "F":
        return celsius * 9.0 / 5.0 + 32.0
    if unit == "C":
        return celsius
    raise ValueError(f"未知温度单位: {unit}")


@dataclass(frozen=True)
class Bucket:
    """整数度区间。两端都包含；None 表示这一侧不封口。"""

    label: str
    unit: str
    lo: int | None
    hi: int | None

    def contains(self, degree: int) -> bool:
        if self.lo is not None and degree < self.lo:
            return False
        if self.hi is not None and degree > self.hi:
            return False
        return True


def parse_bucket(label: str) -> Bucket | None:
    text = label.strip()
    match = _BUCKET_RE.match(text)
    if match is None:
        return None
    unit = match.group("unit").upper()
    tail = (match.group("tail") or "").lower()
    if match.group("lo") is not None:
        if tail:
            return None
        return Bucket(text, unit, int(match.group("lo")), int(match.group("hi")))
    single = int(match.group("single"))
    if tail == "below":
        return Bucket(text, unit, None, single)
    if tail in ("higher", "above"):
        return Bucket(text, unit, single, None)
    return Bucket(text, unit, single, single)


def bucket_probability(celsius_values: list[float], bucket: Bucket) -> float:
    if not celsius_values:
        return 0.0
    hits = 0
    for value in celsius_values:
        degree = round_half_up(to_market_unit(value, bucket.unit))
        if bucket.contains(degree):
            hits += 1
    # 31 个成员全落在同一档时记成 32/33，而不是 100%。
    return (hits + 1) / (len(celsius_values) + 2)


def floor_to_tick(price: float, tick: float) -> float:
    if tick <= 0:
        raise ValueError("tick 必须为正")
    steps = math.floor((price + 1e-9) / tick)
    return round(steps * tick, 6)


def maker_buy_price(
    model_prob: float,
    ask: float,
    tick: float,
    min_edge: float,
) -> float | None:
    """卖价已经比模型低出门槛时，在卖价下一档和「模型减门槛」里取更低的一档。"""
    if not (0 < model_prob <= 1) or not (0 < ask < 1) or tick <= 0:
        return None
    if model_prob - ask < min_edge - 1e-9:
        return None
    raw = min(model_prob - min_edge, ask - tick)
    price = floor_to_tick(raw, tick)
    if price <= 0 or price >= ask - 1e-9:
        return None
    if model_prob - price < min_edge - 1e-9:
        return None
    return price


def quote_shares(price: float, max_stake_usd: float, min_shares: float) -> int | None:
    if price <= 0 or max_stake_usd <= 0 or min_shares <= 0:
        return None
    shares = int(math.floor((max_stake_usd / price) + 1e-9))
    if shares * price > max_stake_usd + 1e-6:
        shares -= 1
    if shares < min_shares:
        return None
    return shares


def format_price(price: float, tick: float) -> str:
    decimals = 0
    scaled = tick
    while decimals < 6 and abs(scaled - round(scaled)) > 1e-8:
        scaled *= 10
        decimals += 1
    if decimals == 0:
        decimals = 2
    return f"{price:.{decimals}f}"


@dataclass
class WeatherSettings:
    min_edge: float = 0.08
    min_ask: float = 0.05
    max_ask: float = 0.70
    max_spread: float = 0.20
    max_stake_usd: float = 10.0
    max_edge: float = 0.25
    daily_loss_limit_usd: float = 30.0
    max_open_usd: float = 80.0
    min_members: int = 20
    skip_same_day: bool = True
    horizon_days: int = 3
    max_pages: int = 6

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "WeatherSettings":
        raw = config.get("weather") or {}
        return cls(
            min_edge=float(raw.get("min_edge", 0.08)),
            min_ask=float(raw.get("min_ask", 0.05)),
            max_ask=float(raw.get("max_ask", 0.70)),
            max_spread=float(raw.get("max_spread", 0.20)),
            max_stake_usd=float(raw.get("max_stake_usd", 10.0)),
            max_edge=float(raw.get("max_edge", 0.25)),
            daily_loss_limit_usd=float(raw.get("daily_loss_limit_usd", 30.0)),
            max_open_usd=float(raw.get("max_open_usd", 80.0)),
            min_members=int(raw.get("min_members", 20)),
            skip_same_day=bool(raw.get("skip_same_day", True)),
            horizon_days=int(raw.get("horizon_days", 3)),
            max_pages=int(raw.get("max_pages", 6)),
        )


@dataclass
class ParsedEvent:
    city: str
    obs_date: date
    slug: str
    unit: str
    station: str
    icao: str


def parse_event_header(title: str, slug: str, description: str) -> ParsedEvent | None:
    """只保留写明取整规则、并且能定位到机场的每日最高气温盘。"""
    title_match = _TITLE_RE.match(title.strip())
    slug_match = _SLUG_DATE_RE.search(slug.strip())
    if title_match is None or slug_match is None:
        return None
    month = _MONTHS.get(slug_match.group("month"))
    if month is None:
        return None
    if "rounded to the nearest whole degree" not in description:
        return None
    if "whole degrees Fahrenheit" in description:
        unit = "F"
    elif "whole degrees Celsius" in description:
        unit = "C"
    else:
        return None
    station_match = _STATION_RE.search(description)
    if station_match is None:
        return None
    try:
        obs = date(int(slug_match.group("year")), month, int(slug_match.group("day")))
    except ValueError:
        return None
    return ParsedEvent(
        city=title_match.group("city").strip(),
        obs_date=obs,
        slug=slug.strip(),
        unit=unit,
        station=station_match.group(1).strip(),
        icao=station_match.group(2),
    )


def observation_in_window(
    obs: date,
    local_today: date,
    *,
    skip_same_day: bool,
    horizon_days: int,
) -> bool:
    start = local_today.toordinal() + (1 if skip_same_day else 0)
    end = local_today.toordinal() + horizon_days
    return start <= obs.toordinal() <= end


@dataclass
class Quote:
    city: str
    station: str
    icao: str
    obs_date: str
    slug: str
    bucket: str
    unit: str
    token_id: str
    tick: float
    model_prob: float
    members: int
    ask: float
    bid: float
    edge: float
    limit_price: float | None
    shares: int | None

    @property
    def actionable(self) -> bool:
        return self.limit_price is not None and self.shares is not None

    @property
    def cost(self) -> float:
        if not self.actionable or self.limit_price is None or self.shares is None:
            return 0.0
        return round(self.limit_price * self.shares, 4)


def build_quote(
    *,
    city: str,
    station: str,
    icao: str,
    obs_date: str,
    slug: str,
    bucket: Bucket,
    token_id: str,
    tick: float,
    min_shares: float,
    celsius_values: list[float],
    ask: float,
    bid: float,
    settings: WeatherSettings,
    unit: str,
) -> Quote | None:
    if bucket.unit != unit:
        return None
    if len(celsius_values) < settings.min_members:
        return None
    if not (settings.min_ask <= ask <= settings.max_ask):
        return None
    if bid <= 0 or ask - bid > settings.max_spread + 1e-9:
        return None
    prob = bucket_probability(celsius_values, bucket)
    edge = prob - ask
    limit = None
    shares = None
    # 差出一截以上，多半是格点日最高和机场观测不是同一个数，不挂。
    if edge <= settings.max_edge + 1e-9:
        limit = maker_buy_price(prob, ask, tick, settings.min_edge)
        if limit is not None:
            shares = quote_shares(limit, settings.max_stake_usd, min_shares)
            if shares is None:
                limit = None
    return Quote(
        city=city,
        station=station,
        icao=icao,
        obs_date=obs_date,
        slug=slug,
        bucket=bucket.label,
        unit=bucket.unit,
        token_id=token_id,
        tick=tick,
        model_prob=prob,
        members=len(celsius_values),
        ask=ask,
        bid=bid,
        edge=edge,
        limit_price=limit,
        shares=shares,
    )


@dataclass
class WeatherOrder:
    id: str
    token_id: str
    slug: str
    city: str
    station: str
    obs_date: str
    bucket: str
    unit: str
    model_prob: float
    ask: float
    limit_price: float
    shares: int
    cost: float
    tick: float = 0.01
    status: str = "resting"
    exchange_order_id: str = ""
    pnl: float = 0.0
    opened_at: str = ""
    filled_at: str = ""
    settled_at: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WeatherOrder":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in raw.items() if k in known})


def order_from_quote(quote: Quote, now: datetime | None = None) -> WeatherOrder | None:
    if not quote.actionable or quote.limit_price is None or quote.shares is None:
        return None
    moment = now or datetime.now(SHANGHAI)
    return WeatherOrder(
        id=uuid.uuid4().hex[:12],
        token_id=quote.token_id,
        slug=quote.slug,
        city=quote.city,
        station=quote.station,
        obs_date=quote.obs_date,
        bucket=quote.bucket,
        unit=quote.unit,
        model_prob=quote.model_prob,
        ask=quote.ask,
        limit_price=quote.limit_price,
        shares=quote.shares,
        cost=quote.cost,
        tick=quote.tick,
        opened_at=moment.isoformat(timespec="seconds"),
    )


@dataclass
class WeatherBook:
    orders: list[WeatherOrder] = field(default_factory=list)

    def blocking_tokens(self) -> set[str]:
        return {
            order.token_id
            for order in self.orders
            if order.status in ("resting", "filled")
        }

    def blocking_slugs(self) -> set[str]:
        return {
            order.slug
            for order in self.orders
            if order.status in ("resting", "filled")
        }

    def open_cost(self) -> float:
        return sum(
            order.cost
            for order in self.orders
            if order.status in ("resting", "filled")
        )

    def realized_on(self, day: date) -> float:
        key = day.isoformat()
        total = 0.0
        for order in self.orders:
            if order.status != "settled" or not order.settled_at.startswith(key):
                continue
            total += order.pnl
        return total

    def mark_fills(self, asks: dict[str, float], min_ask: float, now: datetime | None = None) -> list[WeatherOrder]:
        """卖价落到限价上才算挂单被吃到。更低的灰尘卖价不算成交。"""
        moment = now or datetime.now(SHANGHAI)
        filled: list[WeatherOrder] = []
        for order in self.orders:
            if order.status != "resting":
                continue
            ask = asks.get(order.token_id)
            if ask is None:
                continue
            if ask + 1e-9 < min_ask:
                continue
            if ask <= order.limit_price + 1e-9:
                order.status = "filled"
                order.filled_at = moment.isoformat(timespec="seconds")
                order.note = "卖价落到限价，按挂单价计入，手续费 0"
                filled.append(order)
        return filled

    def choose(
        self,
        quotes: list[Quote],
        settings: WeatherSettings,
        day: date,
    ) -> tuple[list[WeatherOrder], str]:
        if self.realized_on(day) <= -settings.daily_loss_limit_usd:
            return [], (
                f"今日已实现盈亏 {self.realized_on(day):.2f}，"
                f"达到亏损上限 {settings.daily_loss_limit_usd:.0f} 美元，停止新挂单"
            )
        tokens = self.blocking_tokens()
        slugs = set(self.blocking_slugs())
        room = settings.max_open_usd - self.open_cost()
        chosen: list[WeatherOrder] = []
        ranked = sorted(
            (quote for quote in quotes if quote.actionable),
            key=lambda quote: quote.edge,
            reverse=True,
        )
        for quote in ranked:
            if quote.token_id in tokens or quote.slug in slugs:
                continue
            order = order_from_quote(quote)
            if order is None:
                continue
            if order.cost > room + 1e-9:
                continue
            chosen.append(order)
            tokens.add(order.token_id)
            slugs.add(order.slug)
            room -= order.cost
        if not chosen:
            return [], "没有新的限价单"
        return chosen, ""

    def settle(
        self,
        *,
        city: str,
        obs_date: str,
        degree: int,
        bucket_lookup: dict[str, Bucket],
        now: datetime | None = None,
    ) -> list[WeatherOrder]:
        moment = now or datetime.now(SHANGHAI)
        done: list[WeatherOrder] = []
        city_key = city.casefold()
        for order in self.orders:
            if order.status != "filled":
                continue
            if order.obs_date != obs_date or city_key not in order.city.casefold():
                continue
            bucket = bucket_lookup.get(order.bucket)
            if bucket is None:
                bucket = parse_bucket(order.bucket)
            if bucket is None:
                continue
            payout = float(order.shares) if bucket.contains(degree) else 0.0
            order.pnl = round(payout - order.cost, 4)
            order.status = "settled"
            order.settled_at = moment.isoformat(timespec="seconds")
            order.note = f"整数度 {degree}{' 落在' if payout else ' 没有落在'} {order.bucket}"
            done.append(order)
        return done
