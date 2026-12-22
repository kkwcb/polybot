"""Minute-three checks against simulated ETH prices and order books."""

from datetime import UTC, datetime
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import Mock, patch

from eth_bot import strategy as s


def candle():
    return s.Candle("market", s.market_slug(0), 300, D(".01"), D(".11"), D(100))


def book(second, bid=".88", ask=".90", size="100"):
    return {
        "marketSlug": candle().slug,
        "state": "MARKET_STATE_OPEN",
        "transactTime": datetime.fromtimestamp(second, UTC).isoformat(),
        "bids": [{"px": {"value": bid}, "qty": size}],
        "offers": [{"px": {"value": ask}, "qty": size}],
    }


def decide(move="10", vol=20, first=None, second=None, now=181):
    stream = Mock()
    stream.snapshot.side_effect = [first or book(180), second or book(181)]
    with (
        patch.object(s.time, "time", return_value=now),
        patch.object(s.time, "sleep"),
        patch.object(s, "reference_move", return_value=D(move)),
        patch.object(s, "recent_volatility", return_value=vol),
    ):
        return s.favorite_entry(candle(), D(25), stream)[1]


class StrategyTests(TestCase):
    def test_exact_boundary_and_directions(self):
        up = decide()
        self.assertEqual(up.side, "YES")
        down = decide("-10", first=book(180, ".10", ".12"), second=book(181, ".10", ".12"))
        self.assertEqual((down.side, down.side_price, down.quantity), ("NO", D(".90"), up.quantity))
        self.assertIsNone(decide("9.9999"))
        self.assertIsNone(decide("-20"))
        self.assertIsNone(decide(vol=0))
        self.assertIsNone(decide(vol=None))

    def test_quote_guard_requires_both_a_cent_drop_and_high_volatility(self):
        cheaper = book(181, ".87", ".89")
        self.assertIsNone(decide(vol=15, second=cheaper))
        self.assertIsNone(decide(vol=20, second=book(181, ".85", ".86")))
        unchanged = decide(vol=20)
        below = decide(vol=14.999, second=cheaper)
        self.assertEqual(below.side_price, D(".89"))
        self.assertEqual(below.quantity, unchanged.quantity)

    def test_down_quote_guard_tracks_one_minus_the_best_bid(self):
        first = book(180, ".10", ".12")
        cheaper = book(181, ".11", ".12")
        self.assertIsNone(decide("-10", vol=15, first=first, second=cheaper))
        allowed = decide("-10", vol=14, first=first, second=cheaper)
        self.assertEqual((allowed.side, allowed.side_price), ("NO", D(".89")))
        same_bid = decide("-10", vol=15, first=first, second=book(181, ".10", ".11"))
        self.assertEqual(same_bid.side_price, D(".90"))

    def test_fee_reserve_and_rounding(self):
        for i in range(1, 100):
            price = D(i) / 100
            for step in (D(1), D(".01")):
                qty = s.affordable_quantity(price, step, D(25))
                per_share = price + D(".11") * price * (1 - price)
                self.assertLessEqual(qty * per_share, D("24.99"))
                self.assertGreater((qty + step) * per_share, D("24.99"))

    def test_book_and_timing_rejections(self):
        cases = [
            {"first": book(180, ".49", ".51")},
            {"first": book(180, ".90", ".90")},
            {"first": book(178)},
            {"first": book(182)},
            {"first": book(180, size="1")},
            {"second": book(180)},
            {"second": book(181, ask=".91")},
            {"second": book(181, size="1")},
            {"second": dict(book(181), marketSlug="another-market")},
            {"first": dict(book(180), offers=[])},
            {"second": dict(book(181), state="closed")},
            {"now": 179},
            {"now": 183},
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNone(decide(**case))

    def test_reference_requires_all_ten_completed_seconds(self):
        values = {i: D("100.20") for i in range(170, 180)}
        with patch.object(s, "benchmark_prices", return_value=values) as get:
            self.assertEqual(s.reference_move(candle()), 20)
            get.assert_called_once_with(170, 180)
            values[180] = values.pop(170)
            with self.assertRaises(ValueError):
                s.reference_move(candle())

    def test_reference_query_validates_tick_count(self):
        row = {
            "asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "eth"},
            "currency": "USD",
            "bucket": "ASSET_PRICE_BUCKET_1S",
            "candles": [{"timestamp": 170, "close": "101", "tickCount": 1}],
        }
        with patch.object(s, "request_json", return_value={"series": [row]}) as get:
            self.assertEqual(s.benchmark_prices(170, 180), {170: D(101)})
            self.assertIn("crypto%3Aeth", get.call_args.args[0])
            row["candles"][0]["tickCount"] = 0
            with self.assertRaises(ValueError):
                s.benchmark_prices(170, 180)

    def test_only_adjacent_past_returns(self):
        prices = {i * 300: D(100 + i) for i in range(13)}
        vol = s.opening_volatility(prices, 3600)
        self.assertGreater(vol, 0)
        prices[3900] = D(100000)
        self.assertEqual(vol, s.opening_volatility(prices, 3600))
        del prices[600]
        self.assertIsNone(s.opening_volatility(prices, 3600))

    def test_market_identity_and_window(self):
        terms = {
            "marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
            "asset": {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "eth"},
            "indexSymbol": "ETHUSD_RTI",
            "priceDecimals": 2,
            "horizon": "5m",
            "windowStart": "1970-01-01T00:00:00Z",
            "windowEnd": "1970-01-01T00:05:00Z",
            "priceToBeat": {"currency": "USD", "value": "100"},
        }
        market = {
            "slug": candle().slug,
            "id": "market",
            "active": True,
            "status": "MARKET_STATUS_OPEN",
            "category": "crypto",
            "minimumTradeQty": ".01",
            "assetPriceTerms": terms,
            "marketSides": [
                {"description": "Yes", "long": True, "tradable": True},
                {"description": "No", "long": False, "tradable": True},
            ],
        }
        with patch.object(s, "request_json", return_value={"markets": [market]}):
            self.assertEqual(s.candle_for(0), candle())
            for field, bad in (
                ("horizon", "1m"),
                ("windowEnd", "1970-01-01T01:00:00Z"),
                ("indexSymbol", "OTHER"),
                ("priceDecimals", 3),
            ):
                with patch.dict(terms, {field: bad}):
                    self.assertIsNone(s.candle_for(0))
            terms["asset"]["symbol"] = "other"
            self.assertIsNone(s.candle_for(0))
