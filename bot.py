"""Trade Polymarket US five-minute ETH markets at minute three. Defaults to paper mode."""

import argparse
import logging
import os
import sqlite3
import sys
from contextlib import closing
from decimal import Decimal, DecimalException
from pathlib import Path
from urllib.error import HTTPError

from eth_bot.api import LIVE_STAKE, USClient, credentials
from eth_bot.ledger import Ledger
from eth_bot.report import live_profit
from eth_bot.strategy import (
    FEE_ROUNDING_BUFFER,
    FEED_ERRORS,
    QUOTE_DROP,
    QUOTE_DROP_RMS_BPS,
)
from eth_bot.trading import run

DEFAULT_STATE = Path(__file__).resolve().with_name("orders-us.sqlite3")
LOG = logging.getLogger("polymarket-bot")
QUOTE_GUARD = (
    f"ETH quote guard: skip drops >= {QUOTE_DROP * 100:.0f} cent at RMS >= {QUOTE_DROP_RMS_BPS} bps"
)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=QUOTE_GUARD, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once", action="store_true", help="one paper check at the next minute-three window"
    )
    mode.add_argument("--live", action="store_true", help="place real ETH orders, up to $25 each")
    mode.add_argument("--check-auth", action="store_true", help="read-only API credential check")
    mode.add_argument("--accuracy", action="store_true", help="local paper and live win rates")
    mode.add_argument(
        "--pnl", action="store_true", help="live profit after fees using exchange executions"
    )
    parser.add_argument(
        "--stake", help="USD cap per order, including a fee reserve ($5 paper, $25 live)"
    )
    parser.add_argument(
        "--state", type=Path, default=DEFAULT_STATE, help="ledger path (default orders-us.sqlite3)"
    )
    # The VM's ETH launch command remains valid. There are no other strategies.
    parser.add_argument(
        "--favorite-3m", "--volatility-3m", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument("--assets", type=str.lower, choices=["eth"], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        args.stake = (
            Decimal(args.stake)
            if args.stake is not None
            else (LIVE_STAKE if args.live else Decimal(5))
        )
        if not args.stake.is_finite() or args.stake <= FEE_ROUNDING_BUFFER:
            raise ValueError
    except (DecimalException, ValueError):
        parser.error("--stake must be a finite dollar amount above $0.01")
    if args.live and args.stake > LIVE_STAKE:
        parser.error("live stake cannot exceed $25 per ETH candle")
    return args


def report(args):
    if not args.state.is_file():
        print("No ledger yet. Run a paper check first.")
        return 0
    # Upgrade older schemas only in memory. Reports never modify the source ledger.
    with closing(sqlite3.connect(":memory:")) as db:
        with closing(sqlite3.connect(args.state.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            src.backup(db)
        ledger = Ledger(db)
        if args.accuracy:
            print(ledger.accuracy(False))
            print(ledger.accuracy(True))
        else:
            ledger.score()
            print(live_profit(ledger, USClient(*credentials())))
    return 0


def main(argv=None):
    args = arguments(argv)
    try:
        if args.accuracy or args.pnl:
            return report(args)
        client = USClient(*credentials())
        if args.check_auth:
            client.buying_power()
            print("Polymarket US accepted the read-only balance request.")
            return 0
        LOG.info(
            "%s | ETH 5m | minute-three volatility filter | %s | $%s cap",
            "LIVE" if args.live else "Paper",
            QUOTE_GUARD,
            args.stake,
        )
        with closing(sqlite3.connect(args.state, timeout=2)) as db:
            run(args, client, Ledger(db))
    except KeyboardInterrupt:
        LOG.info("Stopped")
    except HTTPError as exc:
        print(f"Polymarket US request failed (HTTP {exc.code}).", file=sys.stderr)
        return 1
    except (ImportError, sqlite3.Error, *FEED_ERRORS) as exc:
        print(
            f"Bot unavailable ({type(exc).__name__}). Check setup, API credentials, connection and ledger.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
