"""ETH market discovery and the minute-three favorite / volatility rule."""

import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, DecimalException
from http.client import HTTPException
from urllib.parse import urlencode

from .api import GATEWAY, PREFIX, request_json

CANDLE_SECONDS = 300
FAVORITE_SECONDS = 120  # Time remaining three minutes after the open.
SUBMISSION_GRACE = 3
MAX_BOOK_AGE = 2
QUOTE_DROP = Decimal("0.01")
QUOTE_DROP_RMS_BPS = 15
FEE_BUDGET_COEFFICIENT = Decimal("0.11")
FEE_ROUNDING_BUFFER = Decimal("0.01")
FEED_ERRORS = (
    OSError,
    HTTPException,
    IndexError,
    KeyError,
    TypeError,
    ValueError,
    DecimalException,
)


@dataclass(frozen=True)
class Candle:
    id: str
    slug: str
    end: float
    minimum: Decimal
    fee: Decimal
    price_to_beat: Decimal


@dataclass(frozen=True)
class Order:
    side: str
    yes_price: Decimal
    quantity: Decimal

    @property
    def side_price(self):
        return self.yes_price if self.side == "YES" else 1 - self.yes_price


def timestamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("Missing exchange time zone")
    return dt.timestamp()


def market_slug(start):
    return f"{PREFIX}{datetime.fromtimestamp(start, UTC):%Y-%m-%d-%H%Mz}"


def candle_for(start):
    """Validate the exact asset, opening benchmark, time window and order terms."""
    slug = market_slug(start)
    query = urlencode({"slug": slug, "limit": 1})
    for row in request_json(f"{GATEWAY}/v1/markets?{query}", timeout=2)["markets"]:
        if row.get("slug") != slug or row.get("status") != "MARKET_STATUS_OPEN":
            continue
        if (
            row.get("category") != "crypto"
            or not row.get("active")
            or row.get("closed")
            or row.get("archived")
        ):
            continue
        terms = row.get("assetPriceTerms") or {}
        asset = terms.get("asset") or {}
        if (
            terms.get("marketType") != "ASSET_PRICE_MARKET_TYPE_UP_DOWN"
            or asset.get("assetClass") != "ASSET_CLASS_CRYPTO"
            or asset.get("symbol") != "eth"
            or terms.get("indexSymbol") != "ETHUSD_RTI"
            or terms.get("priceDecimals") != 2
            or terms.get("horizon") != "5m"
            or timestamp(terms["windowStart"]) != start
        ):
            continue
        end = timestamp(terms["windowEnd"])
        sides = {
            (s.get("description"), s.get("long"))
            for s in row["marketSides"]
            if s.get("tradable") is True
        }
        if end != start + CANDLE_SECONDS or sides != {("Yes", True), ("No", False)}:
            continue
        minimum = Decimal(str(row["minimumTradeQty"]))
        fee = Decimal(str(row.get("feeCoefficient", FEE_BUDGET_COEFFICIENT)))
        opening = terms.get("priceToBeat") or {}
        if opening.get("currency") != "USD":
            continue
        reference = Decimal(str(opening["value"]))
        if (
            minimum.is_finite()
            and minimum > 0
            and fee.is_finite()
            and fee >= 0
            and reference.is_finite()
            and reference > 0
        ):
            return Candle(
                str(row["id"]), slug, end, minimum, max(fee, FEE_BUDGET_COEFFICIENT), reference
            )
    return None


def in_window(candle, checkpoint=FAVORITE_SECONDS):
    return checkpoint - SUBMISSION_GRACE < candle.end - time.time() <= checkpoint


def benchmark_prices(start, cutoff):
    query = urlencode(
        {"assets": "crypto:eth", "bucket": "ASSET_PRICE_BUCKET_1S", "from": start, "to": cutoff - 1}
    )
    (series,) = request_json(f"{GATEWAY}/v1/asset-prices/history?{query}", timeout=2)["series"]
    if (
        series["asset"] != {"assetClass": "ASSET_CLASS_CRYPTO", "symbol": "eth"}
        or series["currency"] != "USD"
        or series["bucket"] != "ASSET_PRICE_BUCKET_1S"
    ):
        raise ValueError("unexpected benchmark series")
    prices = {}
    for row in series["candles"]:
        second = int(row["timestamp"])
        if not start <= second < cutoff:
            continue
        price = Decimal(str(row["close"]))
        if second in prices or int(row["tickCount"]) <= 0 or not price.is_finite() or price <= 0:
            raise ValueError("invalid or gap-filled reference second")
        prices[second] = price
    return prices


def levels(rows):
    result = []
    for row in rows:
        price = Decimal(str(row["px"]["value"]))
        qty = Decimal(str(row["qty"]))
        if price.is_finite() and qty.is_finite() and 0 < price < 1 and qty > 0:
            result.append((price, qty))
    return result


def affordable_quantity(price, step, stake, coefficient=FEE_BUDGET_COEFFICIENT):
    cost_per_contract = price + coefficient * price * (1 - price)
    return ((stake - FEE_ROUNDING_BUFFER) / cost_per_contract).quantize(step, rounding=ROUND_DOWN)


def signed_move_bps(average, opening, side):
    """Positive values mean the underlying moved toward the chosen side."""
    return (average - opening) * (10000 if side == "YES" else -10000) / opening


def opening_volatility(strikes, start):
    """RMS of up to 24 adjacent five-minute opening moves in basis points."""
    returns = [
        signed_move_bps(strikes[t], strikes[t - 300], "YES")
        for t in range(start - 23 * 300, start + 1, 300)
        if t in strikes and t - 300 in strikes
    ]
    if len(returns) < 12:
        return None
    return math.sqrt(sum(float(x) ** 2 for x in returns) / len(returns))


def recent_openings(candle, windows=24):
    start = int(candle.end) - CANDLE_SECONDS
    slugs = {market_slug(t): t for t in range(start - windows * 300, start, 300)}
    query = urlencode({"slug": list(slugs), "limit": len(slugs)}, doseq=True)
    strikes = {start: candle.price_to_beat}
    for row in request_json(f"{GATEWAY}/v1/markets?{query}", timeout=2)["markets"]:
        t = slugs.get(row["slug"])
        if t is None:
            continue
        terms = row["assetPriceTerms"]
        price = terms.get("priceToBeat") or {}
        if (
            terms["asset"]["symbol"] != "eth"
            or terms["indexSymbol"] != "ETHUSD_RTI"
            or terms["horizon"] != "5m"
            or timestamp(terms["windowStart"]) != t
            or price.get("currency") != "USD"
        ):
            continue
        value = Decimal(str(price["value"]))
        if value.is_finite() and value > 0:
            strikes[t] = value
    return strikes


def recent_volatility(candle):
    return opening_volatility(recent_openings(candle), int(candle.end) - CANDLE_SECONDS)


def meets_volatility_threshold(move, volatility):
    """Move is in basis points, positive in the proposed trade direction."""
    return bool(volatility and move is not None and float(move) >= 0.5 * volatility)


def reference_move(candle):
    cutoff = int(candle.end) - FAVORITE_SECONDS
    prices = benchmark_prices(cutoff - 10, cutoff)
    if set(prices) != set(range(cutoff - 10, cutoff)):
        raise ValueError(f"ETH reference feed incomplete ({len(prices)}/10 seconds)")
    return signed_move_bps(sum(prices.values()) / 10, candle.price_to_beat, "YES")


def favorite_entry(candle, stake, stream):
    """Fix the side and size, then require a fresh quote at least one second later."""
    if not in_window(candle, FAVORITE_SECONDS) or stream is None:
        return None, None, "minute-three window or book unavailable"

    def snapshot():
        book = stream.snapshot()
        if book["marketSlug"] != candle.slug or book["state"] != "MARKET_STATE_OPEN":
            raise ValueError("book is not open for this candle")
        stamp = timestamp(book["transactTime"])
        if not 0 <= time.time() - stamp <= MAX_BOOK_AGE:
            raise ValueError("stale or future book")
        bids, asks = levels(book["bids"]), levels(book["offers"])
        if not bids or not asks:
            raise ValueError("one-sided book")
        bid, ask = max(bids), min(asks)
        if bid[0] >= ask[0]:
            raise ValueError("locked or crossed book")
        return book, stamp, bid, ask

    try:
        _, stamp, bid, ask = snapshot()
        confirm_after = time.monotonic() + 1
        midpoint = (bid[0] + ask[0]) / 2

        if midpoint == Decimal("0.5"):
            return None, None, "no favorite at a tied midpoint"
        side = "YES" if midpoint > Decimal("0.5") else "NO"
        limit, initial_depth = ask if side == "YES" else bid
        limit_cost = limit if side == "YES" else 1 - limit
        step = Decimal(1) if candle.minimum >= 1 else Decimal("0.01")
        quantity = affordable_quantity(limit_cost, step, stake, candle.fee)
        if quantity < candle.minimum or initial_depth < quantity:
            return None, None, "insufficient initial size or budget"

        move = reference_move(candle) * (1 if side == "YES" else -1)
        if move <= 0:
            return None, None, "ETH reference tied or opposed the favorite"
        rms = recent_volatility(candle)
        if not meets_volatility_threshold(move, rms):
            return None, None, "insufficient history or move below half the recent RMS return"
        time.sleep(max(0, confirm_after - time.monotonic()))
        book, next_stamp, bid, ask = snapshot()
        if not in_window(candle, FAVORITE_SECONDS):
            return None, None, "minute-three window expired"
        if next_stamp <= stamp:
            return None, None, "no newer book update after one second"

        price, depth = ask if side == "YES" else bid
        cost = price if side == "YES" else 1 - price
        if cost > limit_cost or depth < quantity:
            return None, None, "price worsened or full size is no longer available"
        # Compare the selected side's cost. For Down, a higher Yes bid makes Down cheaper.
        if rms >= QUOTE_DROP_RMS_BPS and limit_cost - cost >= QUOTE_DROP:
            reason = f"ETH quote guard | {limit_cost:.2f} to {cost:.2f} at {rms:.2f} bps RMS"
            return None, None, reason

        return book, Order(side, price, quantity), None
    except FEED_ERRORS as exc:
        return None, None, f"market data unavailable ({type(exc).__name__})"
