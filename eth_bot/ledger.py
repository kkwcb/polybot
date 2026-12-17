"""SQLite checkpoints and live order reservations. Retain the VM's unique market keys."""

import time
from datetime import UTC, datetime
from decimal import Decimal

from .api import GATEWAY, PREFIX, request_json
from .strategy import CANDLE_SECONDS, FEED_ERRORS, market_slug

WALLET = "polymarket-us"
LIVE = "live-volatility"
PAPER = "paper-volatility"


class Ledger:
    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS us_orders (
                wallet TEXT NOT NULL, market TEXT NOT NULL, asset TEXT NOT NULL,
                status TEXT NOT NULL, order_id TEXT, created_at TEXT NOT NULL,
                condition_id TEXT NOT NULL, question TEXT NOT NULL, outcome TEXT NOT NULL,
                outcome_index INTEGER NOT NULL, end_at TEXT NOT NULL, shares TEXT,
                spent TEXT, result TEXT, pnl TEXT, PRIMARY KEY (wallet, market)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_us_bet_per_slug
                ON us_orders(wallet, condition_id);
            CREATE TABLE IF NOT EXISTS favorite_minute3_checks (
                mode TEXT NOT NULL, slug TEXT NOT NULL, observed_at REAL NOT NULL, stake TEXT NOT NULL,
                side TEXT, entry_price TEXT, shares TEXT, fee TEXT, skip_reason TEXT,
                reserved INTEGER DEFAULT 0, PRIMARY KEY (mode, slug)
            );
            CREATE TABLE IF NOT EXISTS eth_results (
                slug TEXT PRIMARY KEY, end_at INTEGER NOT NULL, actual TEXT, checked_at INTEGER DEFAULT 0
            );
        """)
        # Older VM ledgers used a single table for all symbols. Only import ETH outcomes.
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='btc_predictions'"
        ).fetchone():
            with db:
                db.execute(
                    """INSERT OR IGNORE INTO eth_results (slug, end_at, actual)
                    SELECT p.slug, p.end_at, p.actual FROM btc_predictions p
                    WHERE p.seconds=120 AND p.slug GLOB ? AND EXISTS (
                        SELECT 1 FROM favorite_minute3_checks f WHERE f.slug=p.slug
                        AND f.mode IN (?,?) AND f.side IS NOT NULL)""",
                    (PREFIX + "*", LIVE, PAPER),
                )

    def observe(self, slug, end, stake, order, reason, *, live):
        """Persist each decision once, even if it was a skip."""
        if market_slug(end - CANDLE_SECONDS) != slug:
            raise ValueError("unexpected market")
        with self.db:
            cursor = self.db.execute(
                """
                INSERT INTO favorite_minute3_checks
                    (mode, slug, observed_at, stake, side, entry_price, shares, skip_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(mode, slug) DO NOTHING
            """,
                (
                    LIVE if live else PAPER,
                    slug,
                    time.time(),
                    str(stake),
                    order.side if order else None,
                    str(order.side_price) if order else None,
                    str(order.quantity) if order else None,
                    None if order else reason,
                ),
            )
            if order:
                self.db.execute(
                    "INSERT OR IGNORE INTO eth_results (slug,end_at) VALUES (?,?)", (slug, int(end))
                )
        return cursor.rowcount == 1

    def reserve(self, candle, order):
        """Commit before sending. An unknown response must never cause a second order."""
        with self.db:
            cursor = self.db.execute(
                """
                INSERT INTO us_orders (wallet,market,asset,status,created_at,condition_id,
                    question,outcome,outcome_index,end_at)
                VALUES (?, ?, ?, 'submitting', ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """,
                (
                    WALLET,
                    candle.id,
                    order.side,
                    datetime.now(UTC).isoformat(),
                    candle.slug,
                    candle.slug,
                    "Up" if order.side == "YES" else "Down",
                    int(order.side == "NO"),
                    datetime.fromtimestamp(candle.end, UTC).isoformat(),
                ),
            )
            if not cursor.rowcount:
                return False
            changed = self.db.execute(
                """UPDATE favorite_minute3_checks SET reserved=1
                WHERE mode=? AND slug=? AND side=? AND reserved=0""",
                (LIVE, candle.slug, order.side),
            )
            if changed.rowcount != 1:
                raise ValueError("missing live decision")
        return True

    def acknowledge(self, market, status, order_id=None):
        with self.db:
            self.db.execute(
                """UPDATE us_orders SET status=?,order_id=?
                WHERE wallet=? AND market=? AND status='submitting'""",
                (status, order_id, WALLET, market),
            )

    def record_fill(self, market, order_id, status, filled):
        with self.db:
            self.db.execute(
                """UPDATE us_orders SET status=?,shares=? WHERE wallet=? AND market=?
                AND order_id=? AND status='accepted'""",
                (status, str(filled), WALLET, market, order_id),
            )

    def pending(self):
        return self.db.execute(
            """SELECT o.market,o.condition_id,o.order_id,f.shares,o.asset
            FROM us_orders o JOIN favorite_minute3_checks f ON f.slug=o.condition_id
            WHERE o.wallet=? AND f.mode=? AND f.reserved=1 AND o.status='accepted'
            AND o.order_id IS NOT NULL AND o.condition_id GLOB ? ORDER BY o.created_at LIMIT 20""",
            (WALLET, LIVE, PREFIX + "*"),
        ).fetchall()

    def score(self):
        """Rotate pending ETH results. Missing or unresolved settlements stay pending."""
        rows = self.db.execute(
            """SELECT slug,end_at FROM eth_results
            WHERE actual IS NULL AND end_at<=? AND slug GLOB ?
            ORDER BY checked_at,end_at LIMIT 8""",
            (int(time.time()) - 10, PREFIX + "*"),
        ).fetchall()
        for slug, end_at in rows:
            with self.db:
                self.db.execute(
                    "UPDATE eth_results SET checked_at=? WHERE slug=?", (int(time.time()), slug)
                )
            if slug != market_slug(end_at - CANDLE_SECONDS):
                continue
            try:
                result = request_json(f"{GATEWAY}/v1/markets/{slug}/settlement", timeout=2)
                if result["slug"] != slug or result["settlement"] not in (0, 1):
                    continue
                actual = "YES" if result["settlement"] else "NO"
            except FEED_ERRORS:
                continue
            with self.db:
                self.db.execute("UPDATE eth_results SET actual=? WHERE slug=?", (actual, slug))

    def accuracy(self, live):
        """Count a partially filled order once, even when its remaining size expired."""
        rows = self.db.execute(
            """SELECT f.side,r.actual,o.shares,f.reserved FROM favorite_minute3_checks f
            LEFT JOIN eth_results r ON r.slug=f.slug
            LEFT JOIN us_orders o ON o.condition_id=f.slug AND o.wallet=?
            WHERE f.mode=? AND f.slug GLOB ?""",
            (WALLET, LIVE if live else PAPER, PREFIX + "*"),
        ).fetchall()
        trades = [
            (side, actual)
            for side, actual, filled, reserved in rows
            if side and (not live or (reserved and Decimal(filled or 0) > 0))
        ]
        settled = [side == actual for side, actual in trades if actual in ("YES", "NO")]
        rate = f"{sum(settled) / len(settled):.2%}" if settled else "n/a"
        return (
            f"{'Live fills' if live else 'Paper signals'} | {len(rows)} checks | "
            f"{len(trades)} trades | {len(trades) - len(settled)} pending settlement | "
            f"{sum(settled)}/{len(settled)} wins ({rate})"
        )
