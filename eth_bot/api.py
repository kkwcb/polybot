"""Polymarket US retail endpoints used by the bot."""

import base64
import binascii
import json
import os
import re
import shlex
import threading
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

GATEWAY = "https://gateway.polymarket.us"
API = "https://api.polymarket.us"
PREFIX = "cpceth-eth-updown-5m-"
LIVE_STAKE = Decimal(25)
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
KEY_NAMES = {"POLYMARKET_KEY_ID", "POLYMARKET_SECRET_KEY"}
_last_request = None
_request_lock = threading.Lock()


def credentials(env_file=ENV_FILE):
    values = {}
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            name, sep, raw = line.strip().removeprefix("export ").partition("=")
            if sep and name.strip() in KEY_NAMES:
                try:
                    parts = shlex.split(raw, comments=True)
                except ValueError:
                    raise ValueError(f"Check quoting for {name.strip()} in .env") from None
                if len(parts) > 1:
                    raise ValueError(f"Invalid value for {name.strip()} in .env")
                values[name.strip()] = parts[0] if parts else ""
    values.update({key: os.environ[key] for key in KEY_NAMES if key in os.environ})
    try:
        key_id = str(UUID(values.get("POLYMARKET_KEY_ID", "")))
    except ValueError:
        raise ValueError("Set the Polymarket US Key ID in POLYMARKET_KEY_ID") from None
    secret = values.get("POLYMARKET_SECRET_KEY") or ""
    if re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", secret):
        raise ValueError(
            "POLYMARKET_SECRET_KEY must be the US API secret from the developer portal"
        )
    try:
        decoded = base64.b64decode(secret + "=" * (-len(secret) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        decoded = b""
    if len(decoded) not in {32, 64}:
        raise ValueError("Set the Polymarket US API secret in POLYMARKET_SECRET_KEY")
    return key_id, decoded[:32]


class OrderWindowClosed(Exception):
    """The local deadline elapsed before the request was sent."""


def request_json(url, *, body=None, auth=None, deadline=None, timeout=10, min_interval=0.1):
    global _last_request
    headers = {"User-Agent": "eth-minute-three/1.0", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    request = Request(url, data=body, headers=headers)
    with _request_lock:
        if _last_request is not None:
            time.sleep(max(0, min_interval - (time.monotonic() - _last_request)))
        _last_request = time.monotonic()
    if auth is not None:
        for header, value in auth(request.get_method(), urlsplit(url).path).items():
            request.add_unredirected_header(header, value)
    if deadline is not None and time.time() >= deadline:
        raise OrderWindowClosed()
    with urlopen(request, timeout=timeout) as response:
        return json.load(response, parse_float=Decimal)


class USClient:
    def __init__(self, key_id, seed):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.key_id = key_id
        self.signer = Ed25519PrivateKey.from_private_bytes(seed)

    def auth_headers(self, method, path):
        timestamp = str(time.time_ns() // 1_000_000)
        message = f"{timestamp}{method}{path}".encode()
        return {
            "X-PM-Access-Key": self.key_id,
            "X-PM-Timestamp": timestamp,
            "X-PM-Signature": base64.b64encode(self.signer.sign(message)).decode("ascii"),
        }

    def buying_power(self):
        data = request_json(f"{API}/v1/account/balances", auth=self.auth_headers)
        balances = data["balances"]
        if not balances:
            return Decimal(0)
        usd = [row for row in balances if row["currency"] == "USD"]
        if len(usd) != 1:
            raise ValueError("Could not identify a single USD buying-power balance")
        value = Decimal(str(usd[0]["buyingPower"]))
        if not value.is_finite():
            raise ValueError("The US API returned invalid buying power")
        return value

    def place_order(self, slug, side, price, quantity, *, deadline):
        if not re.fullmatch(PREFIX + r"\d{4}-\d{2}-\d{2}-\d{4}z", slug) or side not in (
            "YES",
            "NO",
        ):
            raise ValueError("Only ETH five-minute Up/Down orders are supported")
        if not price.is_finite() or not quantity.is_finite() or not 0 < price < 1 or quantity <= 0:
            raise ValueError("Invalid price or quantity")
        if quantity * (price if side == "YES" else 1 - price) > LIVE_STAKE:
            raise ValueError("Order exceeds the live cap")
        idempotency_key = str(uuid4())

        def order_headers(method, path):
            return {**self.auth_headers(method, path), "Idempotency-Key": idempotency_key}

        result = request_json(
            f"{API}/v2/orders",
            auth=order_headers,
            deadline=deadline,
            body={
                "marketSlug": slug,
                "side": "BID" if side == "YES" else "ASK",
                "price": {"value": format(price, "f"), "currency": "USD"},
                "quantity": format(quantity, "f"),
                "time_in_force": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            },
        )
        order_id = result["id"]
        if not isinstance(order_id, str) or not order_id:
            raise ValueError("Order response had no exchange order ID")
        return order_id

    def get_order(self, order_id):
        return request_json(f"{API}/v2/order/{quote(order_id, safe='')}", auth=self.auth_headers)[
            "order"
        ]
