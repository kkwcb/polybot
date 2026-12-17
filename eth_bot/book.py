"""Receive full Polymarket US order-book snapshots for one ETH contract."""

import json
import logging
import threading
from datetime import datetime
from decimal import Decimal

LOG = logging.getLogger("polymarket-bot")
WS_PATH = "/v1/ws/markets"
WS_URL = "wss://api.polymarket.us" + WS_PATH


class OrderBookStream:
    def __init__(self, client, slug):
        self.client = client
        self.slug = slug
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._book = None
        self._timestamp = None
        self._thread = None

    def start(self):
        from websockets.sync.client import connect

        if self._thread is not None or self._stopped.is_set():
            raise ValueError("Book stream already started or closed")
        self._thread = threading.Thread(
            target=self._run, args=(connect,), daemon=True, name=f"book-{self.slug}"
        )
        self._thread.start()
        return self

    def close(self):
        self._stopped.set()
        with self._lock:
            self._book = None
        if self._thread is not None:
            self._thread.join(timeout=3)

    def snapshot(self):
        """Return the latest full snapshot for read-only use."""
        with self._lock:
            if self._book is None or self._stopped.is_set():
                raise ValueError("WebSocket book unavailable")
            return self._book

    def _receive(self, message):
        payload = json.loads(message, parse_float=Decimal)
        if "error" in payload:
            raise ValueError("market subscription error")
        book = payload.get("marketData")
        if book is None or book.get("marketSlug") != self.slug:
            return
        stamp = datetime.fromisoformat(book["transactTime"])
        if (
            stamp.tzinfo is None
            or not isinstance(book.get("bids"), list)
            or not isinstance(book.get("offers"), list)
            or not book.get("state")
        ):
            raise ValueError("incomplete market data")
        # Leave depth, price and freshness checks to the order selection path.
        with self._lock:
            if not self._stopped.is_set() and (self._timestamp is None or stamp >= self._timestamp):
                self._book = book
                self._timestamp = stamp

    def _run(self, connect):
        from websockets.exceptions import WebSocketException

        subscribe = json.dumps(
            {
                "subscribe": {
                    "requestId": "eth-book",
                    "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA",
                    "marketSlugs": [self.slug],
                }
            }
        )
        backoff = 0.25
        while not self._stopped.is_set():
            socket = None
            try:
                headers = self.client.auth_headers("GET", WS_PATH)
                socket = connect(
                    WS_URL, additional_headers=headers, open_timeout=2, close_timeout=0.5
                )
                socket.send(subscribe)
                while not self._stopped.is_set():
                    try:
                        message = socket.recv(timeout=0.25)
                    except TimeoutError:
                        continue
                    self._receive(message)
                    backoff = 0.25
            except (
                OSError,
                WebSocketException,
                ValueError,
                KeyError,
                TypeError,
                RuntimeError,
            ) as exc:
                if not self._stopped.is_set():
                    LOG.warning("%s | book stream interrupted | %s", self.slug, type(exc).__name__)
            finally:
                with self._lock:
                    self._book = None
                if socket is not None:
                    socket.close()
            self._stopped.wait(backoff)
            backoff = min(2, 2 * backoff)
