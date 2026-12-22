"""Offline checks for scheduling, durable reservations, actual fills and reporting."""

import sqlite3
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from eth_bot import report, strategy, trading
from eth_bot.api import OrderWindowClosed
from eth_bot.ledger import Ledger
from eth_bot.strategy import Order, market_slug
from tests.test_strategy import book, candle


class TradingTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.ledger = Ledger(self.db)
        self.client = Mock()
        self.client.buying_power.return_value = D(25)
        self.client.place_order.return_value = "demo"
        self.client.get_order.return_value = {
            "id": "demo",
            "marketSlug": candle().slug,
            "side": "BID",
            "quantity": "20",
            "cumQuantity": "2",
            "state": "ORDER_STATE_EXPIRED",
        }
        self.order = Order("YES", D(".9"), D(20))
        self.stream = Mock()
        for item in (
            patch.object(trading.time, "time", return_value=181),
            patch.object(trading, "candle_for", return_value=candle()),
            patch.object(trading, "favorite_entry", return_value=(book(181), self.order, None)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def scan(self, live=True):
        trading.scan(0, D(25), self.stream, self.ledger, self.client if live else None)

    def settle(self):
        self.db.execute("UPDATE eth_results SET actual='YES'")
        self.db.commit()

    def test_paper_has_no_order_and_live_has_one_after_restart(self):
        self.scan(False)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM us_orders").fetchone()[0], 0)
        self.client.place_order.assert_not_called()
        self.scan()
        self.ledger = Ledger(self.db)
        self.scan()
        self.client.place_order.assert_called_once_with(
            candle().slug, "YES", D(".9"), D(20), deadline=183
        )
        self.assertFalse(self.ledger.reserve(candle(), self.order))
        self.assertIn("1 pending", self.ledger.accuracy(True))
        self.settle()
        self.assertIn("1/1 wins", self.ledger.accuracy(True))
        self.assertIn("1/1 wins", self.ledger.accuracy(False))

    def test_expired_with_zero_fill_is_excluded(self):
        self.client.get_order.return_value["cumQuantity"] = "0"
        self.scan()
        self.settle()
        self.assertIn("0/0 wins", self.ledger.accuracy(True))
        self.assertIn("1 unfilled", report.live_profit(self.ledger, self.client))

    def test_quote_guard_records_a_skip_before_reserving_or_submitting(self):
        for live in (False, True):
            self.stream.snapshot.side_effect = [book(180), book(181, ".87", ".89")]
            with (
                patch.object(trading, "favorite_entry", strategy.favorite_entry),
                patch.object(strategy.time, "sleep"),
                patch.object(strategy, "reference_move", return_value=D(10)),
                patch.object(strategy, "recent_volatility", return_value=15) as volatility,
                self.assertLogs("polymarket-bot", level="INFO") as logs,
            ):
                self.scan(live)
            volatility.assert_called_once_with(candle())
            self.assertIn("skipped | ETH quote guard", logs.output[0])
        rows = self.db.execute(
            "SELECT side, reserved, skip_reason FROM favorite_minute3_checks"
        ).fetchall()
        self.assertEqual(rows, [(None, 0, "ETH quote guard | 0.90 to 0.89 at 15.00 bps RMS")] * 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM us_orders").fetchone(), (0,))
        self.client.buying_power.assert_not_called()
        self.client.place_order.assert_not_called()

    def test_insufficient_cash_and_data_errors_skip(self):
        self.client.buying_power.return_value = D("24.99")
        self.scan()
        self.client.place_order.assert_not_called()
        self.assertEqual(
            self.db.execute("SELECT reserved FROM favorite_minute3_checks").fetchone(), (0,)
        )
        with patch.object(trading, "candle_for", side_effect=TimeoutError):
            self.scan(False)
        self.assertIn("0 trades", self.ledger.accuracy(False))

    def test_unknown_submission_never_retries(self):
        self.client.place_order.side_effect = TimeoutError
        with self.assertLogs("polymarket-bot", level="ERROR"):
            self.scan()
        self.scan()
        self.client.place_order.assert_called_once()
        self.assertEqual(
            self.db.execute("SELECT status FROM us_orders").fetchone(), ("unconfirmed",)
        )

    def test_expired_before_network(self):
        self.client.place_order.side_effect = OrderWindowClosed()
        self.scan()
        self.assertEqual(self.db.execute("SELECT status FROM us_orders").fetchone(), ("expired",))
        self.client.get_order.assert_not_called()

    def test_wrong_order_is_left_pending(self):
        self.client.get_order.return_value["marketSlug"] = "another-market"
        with self.assertLogs("polymarket-bot", level="WARNING"):
            self.scan()
        self.assertEqual(len(self.ledger.pending()), 1)
        self.client.get_order.return_value["marketSlug"] = candle().slug
        trading.confirm(self.client, self.ledger, *self.ledger.pending()[0])
        self.assertEqual(self.ledger.pending(), [])

    def test_once_runs_next_checkpoint_without_live_client(self):
        args = SimpleNamespace(stake=D(25), once=True, live=False)
        with (
            patch.object(trading.time, "time", side_effect=[184, 184, 475]),
            patch.object(trading.time, "sleep"),
            patch.object(trading, "OrderBookStream") as stream,
            patch.object(trading, "scan") as scan,
        ):
            ledger = Mock()
            trading.run(args, self.client, ledger)
        stream.assert_called_once_with(self.client, market_slug(300))
        scan.assert_called_once_with(300, D(25), stream.return_value, ledger, None)
        stream.return_value.close.assert_called_once()
        self.client.place_order.assert_not_called()

    def test_public_settlement_requires_matching_market(self):
        self.scan()
        with (
            patch.object(trading.time, "time", return_value=350),
            patch(
                "eth_bot.ledger.request_json", return_value={"slug": "wrong", "settlement": 1}
            ) as get,
        ):
            self.ledger.score()
            self.assertIn("1 pending", self.ledger.accuracy(True))
            get.return_value = {"slug": candle().slug, "settlement": 0}
            self.ledger.score()
            self.assertIn("0/1 wins", self.ledger.accuracy(True))

    def test_execution_prices_and_fees_include_partial_expiry(self):
        self.scan()
        self.settle()

        def sample(key, price, qty):
            return {
                "id": key,
                "marketSlug": candle().slug,
                "state": "TRADE_STATE_NEW",
                "isAggressor": True,
                "aggressorExecution": {
                    "order": {"id": "demo", "side": "ORDER_SIDE_BUY"},
                    "lastPx": {"currency": "USD", "value": price},
                    "lastShares": qty,
                    "commissionNotionalCollected": {"currency": "USD", "value": ".01"},
                },
            }

        fills = [sample("a", ".86", ".5"), sample("b", ".90", "1.5")]
        with patch.object(report, "trades", return_value=fills):
            self.assertIn("$+0.20", report.live_profit(self.ledger, self.client))
            fills.pop()
            with self.assertRaises(ValueError):
                report.live_profit(self.ledger, self.client)
            fills.append(fills[0])
            with self.assertRaises(ValueError):
                report.live_profit(self.ledger, self.client)
