"""Evaluate one ETH market per five minutes. A paper scan has no order client."""

import logging
import time
from decimal import Decimal

from .api import OrderWindowClosed
from .book import OrderBookStream
from .strategy import (
    CANDLE_SECONDS,
    FAVORITE_SECONDS,
    FEED_ERRORS,
    MAX_BOOK_AGE,
    SUBMISSION_GRACE,
    candle_for,
    favorite_entry,
    in_window,
    market_slug,
    timestamp,
)

LOG = logging.getLogger("polymarket-bot")
TERMINAL = {
    "ORDER_STATE_FILLED",
    "ORDER_STATE_EXPIRED",
    "ORDER_STATE_CANCELED",
    "ORDER_STATE_CANCELLED",
    "ORDER_STATE_REJECTED",
}


def confirm(client, ledger, market, slug, order_id, requested, side):
    try:
        r = client.get_order(order_id)
        quantity = Decimal(str(r["quantity"]))
        filled = Decimal(str(r["cumQuantity"]))
        if (
            r["id"] != order_id
            or r["marketSlug"] != slug
            or r["side"] != {"YES": "BID", "NO": "ASK"}[side]
            or not quantity.is_finite()
            or not filled.is_finite()
            or quantity != Decimal(requested)
            or not 0 <= filled <= quantity
            or quantity <= 0
        ):
            raise ValueError("unexpected order report")
        status = r["state"] if r["state"] in TERMINAL else "accepted"
    except FEED_ERRORS as exc:
        LOG.warning("%s | fill not yet confirmed (%s)", slug, type(exc).__name__)
        return
    ledger.record_fill(market, order_id, status, filled)
    LOG.info("%s | %s | %s of %s shares filled", slug, status, filled, quantity)


def submit(client, ledger, candle, order, book):
    deadline = min(
        candle.end - FAVORITE_SECONDS + SUBMISSION_GRACE,
        timestamp(book["transactTime"]) + MAX_BOOK_AGE,
    )
    if time.time() >= deadline or not ledger.reserve(candle, order):
        return
    try:
        oid = client.place_order(
            candle.slug, order.side, order.yes_price, order.quantity, deadline=deadline
        )
    except OrderWindowClosed:
        ledger.acknowledge(candle.id, "expired")
        LOG.info("%s | submission window expired", candle.slug)
        return
    except FEED_ERRORS as exc:
        ledger.acknowledge(candle.id, "unconfirmed")
        LOG.error(
            "%s | submission uncertain (%s), check the exchange before any action",
            candle.slug,
            type(exc).__name__,
        )
        return
    ledger.acknowledge(candle.id, "accepted", oid)
    confirm(client, ledger, candle.id, candle.slug, oid, order.quantity, order.side)


def scan(start, stake, stream, ledger, client=None):
    """Persist a skip if discovery, pricing, confirmation or buying power fails."""
    slug = market_slug(start)
    end = start + CANDLE_SECONDS
    if not end - FAVORITE_SECONDS <= time.time() < end - FAVORITE_SECONDS + SUBMISSION_GRACE:
        return
    live = client is not None
    try:
        candle = candle_for(start)
        if candle is None:
            order, reason = None, "market unavailable"
        else:
            book, order, reason = favorite_entry(candle, stake, stream)
            if order and live and client.buying_power() < stake:
                order, reason = None, "insufficient buying power"
            if order and (
                not in_window(candle)
                or not 0 <= time.time() - timestamp(book["transactTime"]) <= MAX_BOOK_AGE
            ):
                order, reason = None, "order window or quote expired"
    except FEED_ERRORS as exc:
        order, reason = None, f"data unavailable ({type(exc).__name__})"
    if not ledger.observe(slug, end, stake, order, reason, live=live):
        return
    if not order:
        LOG.info("%s | skipped | %s", slug, reason)
        return
    LOG.info(
        "%s | %s | %s shares %s at $%s",
        slug,
        "Live candidate" if live else "Paper",
        order.quantity,
        "Up" if order.side == "YES" else "Down",
        order.side_price,
    )
    if live:
        submit(client, ledger, candle, order, book)


def run(args, book_client, ledger):
    client = book_client if args.live else None
    now = time.time()
    start = int(now) // CANDLE_SECONDS * CANDLE_SECONDS
    if now >= start + CANDLE_SECONDS - FAVORITE_SECONDS + SUBMISSION_GRACE:
        start += CANDLE_SECONDS
    while True:
        target = start + CANDLE_SECONDS - FAVORITE_SECONDS
        time.sleep(max(0, target - 5 - time.time()))
        stream = OrderBookStream(book_client, market_slug(start))
        try:
            stream.start()
            time.sleep(max(0, target - time.time()))
            scan(start, args.stake, stream, ledger, client)
        finally:
            stream.close()
        ledger.score()
        if client is not None:
            for fields in ledger.pending():
                confirm(client, ledger, *fields)
        if args.once:
            return
        start = max(start + CANDLE_SECONDS, int(time.time()) // CANDLE_SECONDS * CANDLE_SECONDS)
