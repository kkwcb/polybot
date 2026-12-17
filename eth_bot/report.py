"""Read-only P/L on the strategy's confirmed live fills using execution-level prices."""

from collections import defaultdict
from decimal import Decimal
from urllib.parse import urlencode

from .api import API, PREFIX, request_json
from .ledger import LIVE, WALLET
from .strategy import timestamp
from .trading import TERMINAL


def trades(client, since):
    """Page newest first. Never store portfolio responses or include unrelated trades."""
    params = {"limit": 100, "types": "ACTIVITY_TYPE_TRADE", "sortOrder": "SORT_ORDER_DESCENDING"}
    cursors = set()
    previous = float("inf")
    while True:
        page = request_json(
            f"{API}/v1/portfolio/activities?{urlencode(params)}", auth=client.auth_headers
        )
        for item in page["activities"]:
            trade = item["trade"]
            when = timestamp(trade["createTime"])
            if when > previous:
                raise ValueError("Unexpected activity ordering")
            previous = when
            if when < since:
                return
            if trade["marketSlug"].startswith(PREFIX):
                yield trade
        if page.get("eof"):
            return
        cursor = page.get("nextCursor")
        if not cursor or cursor in cursors or not page["activities"]:
            raise ValueError("Incomplete activity history")
        params["cursor"] = cursor
        cursors.add(cursor)


def usd(amount):
    value = Decimal(amount["value"])
    if amount["currency"] != "USD" or not value.is_finite() or value < 0:
        raise ValueError("Invalid USD value")
    return value


def live_profit(ledger, client):
    rows = ledger.db.execute(
        """
        SELECT o.order_id,f.slug,o.asset,o.status,o.shares,o.created_at,r.actual
        FROM favorite_minute3_checks f JOIN us_orders o ON o.condition_id=f.slug AND o.wallet=?
        LEFT JOIN eth_results r ON r.slug=f.slug
        WHERE f.mode=? AND f.reserved=1 AND f.slug GLOB ?
    """,
        (WALLET, LIVE, PREFIX + "*"),
    ).fetchall()
    wanted = {}
    pending = unfilled = 0
    for oid, slug, side, status, qty, created, actual in rows:
        if status == "expired" or (status in TERMINAL and qty is not None and Decimal(qty) == 0):
            unfilled += 1
        elif not oid or status not in TERMINAL or not qty or actual not in ("YES", "NO"):
            pending += 1
        else:
            if oid in wanted or side not in ("YES", "NO") or Decimal(qty) <= 0:
                raise ValueError("Unexpected live ledger entry")
            wanted[oid] = (slug, side, Decimal(qty), timestamp(created), actual)
    sums = defaultdict(Decimal)
    seen = set()
    fees = cost = payout = Decimal(0)
    if wanted:
        # Allow for a small offset between the VM clock and the exchange clock.
        earliest = min(r[3] for r in wanted.values()) - 60
        for trade in trades(client, earliest):
            leg = trade["aggressorExecution" if trade["isAggressor"] else "passiveExecution"]
            oid = leg["order"]["id"]
            if oid not in wanted:
                continue
            slug, side, _, _, actual = wanted[oid]
            yes = usd(leg["lastPx"])
            qty = Decimal(str(leg["lastShares"]))
            if (
                slug != trade["marketSlug"]
                or trade["id"] in seen
                or trade["state"] not in ("TRADE_STATE_NEW", "TRADE_STATE_CLEARED")
                or leg["order"]["side"]
                != ("ORDER_SIDE_BUY" if side == "YES" else "ORDER_SIDE_SELL")
                or not 0 < yes < 1
                or not qty.is_finite()
                or qty <= 0
            ):
                raise ValueError("Execution mismatch")
            seen.add(trade["id"])
            sums[oid] += qty
            fees += usd(leg["commissionNotionalCollected"])
            cost += qty * (yes if side == "YES" else 1 - yes)
            if side == actual:
                payout += qty
    if any(sums[oid] != r[2] for oid, r in wanted.items()):
        raise ValueError("Could not match every confirmed fill to account activity")
    return (
        f"ETH | {len(wanted)} settled | {pending} pending or unconfirmed | {unfilled} unfilled | "
        f"fees ${fees:.2f} | net P/L ${payout - cost - fees:+.2f} before rebates"
    )
