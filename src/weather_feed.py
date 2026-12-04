"""拉取 Polymarket 气温盘、CLOB 买卖价，以及 Open-Meteo 的 GFS 集合预报。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger(__name__)

GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"
GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"


def _loads_list(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if isinstance(value, list):
        return value
    return []


class WeatherFeed:
    def __init__(self, timeout: int = 30):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "taoli-weather/1.0"
        self._airports: dict[str, dict[str, Any] | None] = {}
        self._ensembles: dict[tuple[float, float, str], dict[str, Any]] = {}

    def fetch_events(self, max_pages: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(1, max_pages + 1):
            resp = self.session.get(
                f"{GAMMA_URL}/public-search",
                params={
                    "q": "highest temperature",
                    "limit_per_type": 50,
                    "page": page,
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            events = resp.json().get("events") or []
            added = 0
            for event in events:
                title = event.get("title") or ""
                if not title.lower().startswith("highest temperature in "):
                    continue
                slug = event.get("slug") or ""
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                found.append(event)
                added += 1
            logger.info("气温搜索第 %d 页，新事件 %d", page, added)
            if added == 0:
                break
        return found

    def geocode_airport(self, icao: str, station_name: str) -> dict[str, Any] | None:
        if icao in self._airports:
            return self._airports[icao]
        located = self._search_airport(icao)
        if located is None and station_name:
            located = self._search_airport(station_name)
        self._airports[icao] = located
        if located is None:
            logger.warning("找不到机场坐标: %s %s", icao, station_name)
        return located

    def _search_airport(self, name: str) -> dict[str, Any] | None:
        resp = self.session.get(
            GEO_URL,
            params={"name": name, "count": 5, "language": "en"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        for item in resp.json().get("results") or []:
            if item.get("feature_code") != "AIRP":
                continue
            return {
                "name": item.get("name") or name,
                "latitude": float(item["latitude"]),
                "longitude": float(item["longitude"]),
                "timezone": item.get("timezone") or "UTC",
            }
        return None

    def ensemble_daily(
        self,
        latitude: float,
        longitude: float,
        timezone: str,
        past_days: int = 0,
    ) -> dict[str, Any]:
        key = (round(latitude, 4), round(longitude, 4), timezone, past_days)
        cached = self._ensembles.get(key)
        if cached is not None:
            return cached
        resp = self.session.get(
            ENSEMBLE_URL,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "daily": "temperature_2m_max",
                "models": "gfs_seamless",
                "forecast_days": 1 if past_days else 7,
                "past_days": past_days,
                "temperature_unit": "celsius",
                "timezone": timezone,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        daily = (resp.json().get("daily") or {})
        self._ensembles[key] = daily
        return daily

    def member_highs(self, daily: dict[str, Any], obs_date: str) -> list[float]:
        times = daily.get("time") or []
        if obs_date not in times:
            return []
        index = times.index(obs_date)
        keys = ["temperature_2m_max"]
        keys.extend(f"temperature_2m_max_member{i:02d}" for i in range(1, 31))
        values: list[float] = []
        for key in keys:
            series = daily.get(key)
            if not isinstance(series, list) or index >= len(series):
                continue
            raw = series[index]
            if raw is None:
                continue
            values.append(float(raw))
        return values

    def clob_sides(self, token_ids: list[str]) -> dict[str, tuple[float | None, float | None]]:
        """返回 token → (买价 best bid, 卖价 best ask)。"""
        result: dict[str, tuple[float | None, float | None]] = {}
        unique = list(dict.fromkeys(token_ids))
        for start in range(0, len(unique), 50):
            part = unique[start : start + 50]
            payload = []
            for token_id in part:
                payload.append({"token_id": token_id, "side": "BUY"})
                payload.append({"token_id": token_id, "side": "SELL"})
            try:
                resp = self.session.post(
                    f"{CLOB_URL}/prices",
                    json=payload,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                body = resp.json()
            except requests.RequestException as exc:
                logger.warning("CLOB 询价失败: %s", exc)
                continue
            if not isinstance(body, dict):
                continue
            for token_id, sides in body.items():
                if not isinstance(sides, dict):
                    continue
                result[str(token_id)] = (_price(sides.get("BUY")), _price(sides.get("SELL")))
        return result


    def prices_history(self, token_id: str) -> list[tuple[datetime, float]]:
        """成交价时间序列。时间是 UTC。"""
        resp = self.session.get(
            f"{CLOB_URL}/prices-history",
            params={"market": token_id, "interval": "max", "fidelity": 60},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        points: list[tuple[datetime, float]] = []
        for item in resp.json().get("history") or []:
            raw = item.get("p")
            stamp = item.get("t")
            if raw is None or stamp is None:
                continue
            try:
                price = float(raw)
                moment = datetime.fromtimestamp(int(stamp), timezone.utc)
            except (TypeError, ValueError, OSError):
                continue
            if 0 < price < 1:
                points.append((moment, price))
        points.sort(key=lambda item: item[0])
        return points


def yes_token_id(market: dict[str, Any]) -> str | None:
    outcomes = [str(item) for item in _loads_list(market.get("outcomes"))]
    tokens = [str(item) for item in _loads_list(market.get("clobTokenIds")) if item]
    if len(outcomes) < 1 or len(tokens) < 1:
        return None
    for index, name in enumerate(outcomes):
        if name.lower() == "yes" and index < len(tokens):
            return tokens[index]
    return tokens[0]


def _price(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        price = float(raw)
    except (TypeError, ValueError):
        return None
    if 0 < price < 1:
        return price
    return None
