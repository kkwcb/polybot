"""Exercise the real CLI against a simulated exchange. No credentials or network required."""

import base64
import io
import os
import sqlite3
import tempfile
import time
from contextlib import closing, redirect_stderr, redirect_stdout
from decimal import Decimal as D
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import bot
from eth_bot import api
from eth_bot.strategy import market_slug
from tests.test_strategy import book, candle


class CliTests(TestCase):
    def test_safe_defaults_and_vm_compatibility(self):
        self.assertFalse(bot.arguments([]).live)
        self.assertEqual(bot.arguments([]).stake, D(5))
        args = bot.arguments(["--live", "--favorite-3m", "--assets", "eth", "--stake", "25"])
        self.assertTrue(args.live)
        self.assertEqual(args.stake, D(25))
        self.assertEqual(bot.arguments(["--live", "--volatility-3m"]).stake, D(25))

    def test_dangerous_arguments_fail_before_connecting(self):
        with patch.object(bot, "credentials") as auth, redirect_stderr(io.StringIO()):
            for flags in (
                ["--live", "--stake", "25.01"],
                ["--live", "--once"],
                ["--live", "--pnl"],
                ["--live", "--accuracy"],
                ["--live", "--check-auth"],
                ["--liv"],
                ["--assets", "other"],
                ["--stake", "NaN"],
                ["--stake", "0"],
            ):
                with self.subTest(flags=flags), self.assertRaises(SystemExit):
                    bot.main(flags)
            auth.assert_not_called()

    def test_auth_check_never_places_orders_or_prints_balance(self):
        client = Mock()
        client.buying_power.return_value = D("87654.32")
        with (
            patch.object(bot, "credentials", return_value=()),
            patch.object(bot, "USClient", return_value=client),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(bot.main(["--check-auth"]), 0)
        client.buying_power.assert_called_once()
        client.place_order.assert_not_called()
        self.assertNotIn("87654.32", out.getvalue())

    def test_end_to_end_paper_and_read_only_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "test.sqlite3"
            feed = Mock()
            feed.snapshot.side_effect = [book(180), book(181)]
            with (
                patch.object(bot, "credentials", return_value=()),
                patch.object(bot, "USClient") as client,
                patch("eth_bot.trading.OrderBookStream", return_value=feed),
                patch("eth_bot.trading.candle_for", return_value=candle()),
                patch("eth_bot.strategy.reference_move", return_value=D(12)),
                patch("eth_bot.strategy.recent_volatility", return_value=20),
                patch("time.time", return_value=181),
                patch("time.sleep"),
                self.assertLogs("polymarket-bot", level="INFO") as logs,
            ):
                self.assertEqual(bot.main(["--once", "--state", str(state), "--stake", "25"]), 0)
                self.assertIn(
                    "ETH quote guard: skip drops >= 1 cent at RMS >= 15 bps", logs.output[0]
                )
                client.return_value.place_order.assert_not_called()
                client.return_value.buying_power.assert_not_called()
            with closing(sqlite3.connect(state)) as db:
                self.assertEqual(
                    db.execute("SELECT side FROM favorite_minute3_checks").fetchall(), [("YES",)]
                )
                self.assertEqual(db.execute("SELECT COUNT(*) FROM us_orders").fetchone(), (0,))
            before = state.read_bytes()
            with patch.object(bot, "credentials") as auth, redirect_stdout(io.StringIO()) as out:
                self.assertEqual(bot.main(["--accuracy", "--state", str(state)]), 0)
                self.assertIn("Paper signals | 1 checks | 1 trades", out.getvalue())
                auth.assert_not_called()
            self.assertEqual(before, state.read_bytes())


class ApiTests(TestCase):
    def test_env_file_and_override(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            env = Path(tmp) / ".env"
            key = str(uuid4())
            seed = os.urandom(32)
            env.write_text(
                f"POLYMARKET_KEY_ID={key}\nPOLYMARKET_SECRET_KEY={base64.b64encode(seed).decode()}\n"
            )
            self.assertEqual(api.credentials(env), (key, seed))
            os.environ["POLYMARKET_KEY_ID"] = str(uuid4())
            self.assertEqual(api.credentials(env)[0], os.environ["POLYMARKET_KEY_ID"])
            os.environ["POLYMARKET_SECRET_KEY"] = "0x" + "0" * 64
            with self.assertRaises(ValueError):
                api.credentials(env)

    def test_only_eth_ioc_can_be_sent(self):
        client = api.USClient(str(uuid4()), os.urandom(32))
        with patch.object(api, "request_json", return_value={"id": "order"}) as send:
            for slug, side, price, qty in (
                ("other", "YES", ".90", "20"),
                (market_slug(0), "bad", ".10", "20"),
                (market_slug(0), "NO", ".10", "30"),
                (market_slug(0), "YES", "1", "1"),
            ):
                with self.assertRaises(ValueError):
                    client.place_order(slug, side, D(price), D(qty), deadline=123)
            send.assert_not_called()
            for direction, order_side in (("YES", "BID"), ("NO", "ASK")):
                client.place_order(market_slug(0), direction, D(".10"), D(20), deadline=123)
                kwargs = send.call_args.kwargs
                self.assertEqual(send.call_args.args[0], api.API + "/v2/orders")
                self.assertEqual(
                    kwargs["body"]["time_in_force"], "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"
                )
                self.assertEqual(kwargs["body"]["side"], order_side)
                self.assertEqual(kwargs["body"]["price"]["value"], "0.10")
                self.assertEqual(kwargs["deadline"], 123)
                self.assertIn("Idempotency-Key", kwargs["auth"]("POST", "/v2/orders"))

    def test_deadline_prevents_request(self):
        with patch.object(api, "urlopen") as send, self.assertRaises(api.OrderWindowClosed):
            try:
                api.request_json(api.API + "/v2/orders", body={}, deadline=time.time() - 1)
            finally:
                send.assert_not_called()
