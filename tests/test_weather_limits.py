"""气温限价单的离线检查。不访问网络。"""

from __future__ import annotations

import unittest
from datetime import date

from src.weather_limits import (
    SHANGHAI,
    WeatherBook,
    WeatherOrder,
    WeatherSettings,
    bucket_probability,
    build_quote,
    maker_buy_price,
    observation_in_window,
    parse_bucket,
    parse_event_header,
    quote_shares,
    round_half_up,
    to_market_unit,
)


class RoundingTests(unittest.TestCase):
    def test_half_up_matches_polymarket_examples(self) -> None:
        self.assertEqual(round_half_up(13.9), 14)
        self.assertEqual(round_half_up(16.5), 17)
        self.assertEqual(round_half_up(17.4), 17)
        self.assertEqual(round_half_up(-1.7), -2)
        self.assertEqual(round_half_up(-8.5), -8)
        self.assertEqual(round_half_up(to_market_unit(18.3, "F")), 65)
        self.assertEqual(round_half_up(to_market_unit(17.8, "F")), 64)
        self.assertEqual(round_half_up(to_market_unit(-22.5, "F")), -8)

    def test_buckets(self) -> None:
        exact = parse_bucket("17°C")
        below = parse_bucket("12°C or below")
        higher = parse_bucket("22°C or higher")
        span = parse_bucket("48-49°F")
        assert exact and below and higher and span
        self.assertTrue(exact.contains(17))
        self.assertFalse(exact.contains(16))
        self.assertTrue(below.contains(12))
        self.assertFalse(below.contains(13))
        self.assertTrue(higher.contains(22))
        self.assertFalse(higher.contains(21))
        self.assertTrue(span.contains(48) and span.contains(49))
        self.assertFalse(span.contains(47) or span.contains(50))

    def test_member_fraction(self) -> None:
        bucket = parse_bucket("17°C")
        assert bucket is not None
        values = [16.4] * 7 + [16.6] * 24
        self.assertAlmostEqual(bucket_probability(values, bucket), 25 / 33)


class OrderTests(unittest.TestCase):
    def test_limit_stays_under_the_ask_and_the_model(self) -> None:
        price = maker_buy_price(0.55, 0.40, 0.01, 0.08)
        self.assertEqual(price, 0.39)
        self.assertIsNone(maker_buy_price(0.45, 0.40, 0.01, 0.08))
        self.assertEqual(quote_shares(0.39, 10, 5), 25)
        self.assertIsNone(quote_shares(0.70, 3, 5))

    def test_quote_and_fill_and_loss_stop(self) -> None:
        settings = WeatherSettings()
        bucket = parse_bucket("17°C")
        assert bucket is not None
        values = [16.4] * 14 + [16.6] * 17
        quote = build_quote(
            city="Paris",
            station="Paris-Le Bourget Airport",
            icao="LFPB",
            obs_date="2026-12-06",
            slug="demo-paris",
            bucket=bucket,
            token_id="yes-17",
            tick=0.01,
            min_shares=5,
            celsius_values=values,
            ask=0.40,
            bid=0.32,
            settings=settings,
            unit="C",
        )
        assert quote is not None
        self.assertTrue(quote.actionable)
        assert quote.limit_price is not None
        self.assertLess(quote.limit_price, quote.ask)
        self.assertGreaterEqual(quote.model_prob - quote.limit_price, 0.08 - 1e-9)
        self.assertLessEqual(quote.cost, 10.0)
        wide = build_quote(
            city="Miami",
            station="Miami International Airport",
            icao="KMIA",
            obs_date="2026-12-05",
            slug="demo-miami",
            bucket=parse_bucket("82-83°F") or bucket,
            token_id="yes-wide",
            tick=0.01,
            min_shares=5,
            celsius_values=[28.0] * 31,
            ask=0.07,
            bid=0.05,
            settings=settings,
            unit="F",
        )
        assert wide is not None
        self.assertGreater(wide.edge, settings.max_edge)
        self.assertFalse(wide.actionable)

        no_edge = build_quote(
            city="Paris",
            station="Paris-Le Bourget Airport",
            icao="LFPB",
            obs_date="2026-12-06",
            slug="demo-paris",
            bucket=bucket,
            token_id="yes-thin",
            tick=0.01,
            min_shares=5,
            celsius_values=values,
            ask=0.70,
            bid=0.62,
            settings=settings,
            unit="C",
        )
        assert no_edge is not None
        self.assertFalse(no_edge.actionable)

        book = WeatherBook()
        day = date(2026, 12, 4)
        chosen, _note = book.choose([quote], settings, day)
        self.assertEqual(len(chosen), 1)
        book.orders.extend(chosen)
        self.assertEqual(book.mark_fills({"yes-17": 0.001}, settings.min_ask), [])
        filled = book.mark_fills({"yes-17": chosen[0].limit_price}, settings.min_ask)
        self.assertEqual(filled[0].status, "filled")
        won = book.settle(city="Paris", obs_date="2026-12-06", degree=17, bucket_lookup={})
        self.assertGreater(won[0].pnl, 0)

        loser = WeatherOrder.from_dict(chosen[0].to_dict())
        loser.id = "loser"
        loser.status = "filled"
        book.orders.append(loser)
        lost = book.settle(city="Paris", obs_date="2026-12-06", degree=10, bucket_lookup={})
        self.assertLess(lost[0].pnl, 0)

        stopped = WeatherBook()
        stopped.orders.append(WeatherOrder(
            id="stop",
            token_id="stop",
            slug="stop",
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
            settled_at="2026-12-04T08:00:00+08:00",
        ))
        blocked, reason = stopped.choose([quote], settings, day)
        self.assertEqual(blocked, [])
        self.assertIn("亏损上限", reason)

    def test_rules_filter_and_window(self) -> None:
        header = parse_event_header(
            "Highest temperature in NYC on December 5?",
            "highest-temperature-in-nyc-on-december-5-2026",
            "reported at LaGuardia Airport (KLGA). "
            "whole degrees Fahrenheit. rounded to the nearest whole degree.",
        )
        assert header is not None
        self.assertEqual(header.unit, "F")
        self.assertEqual(header.icao, "KLGA")
        self.assertIsNone(parse_event_header(
            "Highest temperature in Hong Kong on December 4?",
            "highest-temperature-in-hong-kong-on-december-4-2026",
            "Absolute Daily Max to one decimal place.",
        ))
        today = date(2026, 12, 4)
        self.assertTrue(observation_in_window(
            date(2026, 12, 5), today, skip_same_day=True, horizon_days=3,
        ))
        self.assertFalse(observation_in_window(
            date(2026, 12, 4), today, skip_same_day=True, horizon_days=3,
        ))
        self.assertFalse(observation_in_window(
            date(2026, 12, 8), today, skip_same_day=True, horizon_days=3,
        ))


class ReplayTests(unittest.TestCase):
    def test_fill_uses_prices_after_the_decision(self) -> None:
        from datetime import datetime, timedelta, timezone

        from src.weather_backtest import (
            Print,
            last_print_before,
            settlement_pnl,
            traded_at_or_below,
            winning_label,
        )

        start = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
        points = [
            Print(start - timedelta(hours=2), 0.40),
            Print(start - timedelta(hours=1), 0.36),
            Print(start + timedelta(hours=3), 0.35),
            Print(start + timedelta(hours=30), 0.01),
        ]
        self.assertEqual(last_print_before(points, start, timedelta(hours=6)), 0.36)
        end = start + timedelta(hours=20)
        self.assertTrue(traded_at_or_below(points, start, end, 0.35))
        self.assertFalse(traded_at_or_below(points, start, end, 0.34))
        self.assertEqual(settlement_pnl(9.75, 25, True, True), 15.25)
        self.assertEqual(settlement_pnl(9.75, 25, False, True), -9.75)
        self.assertEqual(settlement_pnl(9.75, 25, True, False), 0.0)
        self.assertEqual(winning_label([
            {"groupItemTitle": "10°C", "outcomes": ["Yes", "No"], "outcomePrices": ["0", "1"]},
            {"groupItemTitle": "12°C or higher", "outcomes": ["Yes", "No"], "outcomePrices": ["1", "0"]},
        ]), "12°C or higher")


class LiveSubmitTests(unittest.TestCase):
    def test_post_only_buy_is_what_gets_sent(self) -> None:
        from weather import submit_post_only

        order = WeatherOrder(
            id="1",
            token_id="token",
            slug="slug",
            city="Paris",
            station="LFPB",
            obs_date="2026-12-06",
            bucket="17°C",
            unit="C",
            model_prob=0.7,
            ask=0.4,
            limit_price=0.39,
            shares=25,
            cost=9.75,
            tick=0.01,
        )

        class Fake:
            def __init__(self) -> None:
                self.kwargs = None

            def place_limit_order(self, **kwargs):
                self.kwargs = kwargs

                class Response:
                    ok = True
                    order_id = "ord-1"
                    status = "live"

                return Response()

        fake = Fake()
        ok, detail = submit_post_only(fake, order)
        self.assertTrue(ok)
        self.assertEqual(detail, "ord-1")
        assert fake.kwargs is not None
        self.assertEqual(fake.kwargs["side"], "BUY")
        self.assertTrue(fake.kwargs["post_only"])
        self.assertEqual(fake.kwargs["price"], "0.39")
        self.assertEqual(fake.kwargs["size"], "25")
        self.assertEqual(order.status, "resting")


if __name__ == "__main__":
    unittest.main()
