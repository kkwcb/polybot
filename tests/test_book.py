import json
import queue
import time
import unittest
from unittest.mock import Mock, patch

from eth_bot.book import WS_PATH, OrderBookStream


def frame(second, slug="eth"):
    return json.dumps(
        {
            "marketData": {
                "marketSlug": slug,
                "state": "MARKET_STATE_OPEN",
                "transactTime": f"2026-12-07T00:00:{second:02d}Z",
                "bids": [],
                "offers": [],
            }
        }
    )


class Socket:
    def __init__(self):
        self.sent = []
        self.inbox = queue.Queue()
        self.closed = False

    def send(self, message):
        self.sent.append(json.loads(message))

    def recv(self, timeout):
        try:
            data = self.inbox.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError from exc
        if isinstance(data, Exception):
            raise data
        return data

    def close(self):
        self.closed = True


class BookTests(unittest.TestCase):
    def test_filters_snapshot_messages(self):
        stream = OrderBookStream(Mock(), "eth")
        with self.assertRaises(ValueError):
            stream.snapshot()
        stream._receive(frame(10))
        stream._receive(frame(8))
        stream._receive(frame(20, "other"))
        stream._receive('{"heartbeat": {}}')
        self.assertEqual(stream.snapshot(), json.loads(frame(10))["marketData"])
        with self.assertRaises(ValueError):
            stream._receive(frame(11).replace('"bids": []', '"bids": null'))
        stream.close()
        with self.assertRaises(ValueError):
            stream.snapshot()

    def test_subscribe_drop_reconnect_and_close(self):
        first, second = Socket(), Socket()
        stream = OrderBookStream(Mock(), "eth")

        def wait_for(predicate):
            timeout = time.monotonic() + 3
            while not predicate():
                if time.monotonic() > timeout:
                    self.fail("stream did not reach expected state")
                time.sleep(0.005)

        with (
            self.assertLogs("polymarket-bot", level="WARNING"),
            patch("websockets.sync.client.connect", side_effect=[first, second]),
        ):
            stream.start()
            try:
                first.inbox.put(frame(10))
                wait_for(lambda: stream._book is not None)
                self.assertEqual(first.sent[0]["subscribe"]["marketSlugs"], ["eth"])
                first.inbox.put(ConnectionResetError())
                wait_for(lambda: first.closed)
                with self.assertRaises(ValueError):
                    stream.snapshot()
                second.inbox.put(frame(8))
                second.inbox.put(frame(11))
                wait_for(lambda: stream._book is not None)
                self.assertEqual(stream.snapshot(), json.loads(frame(11))["marketData"])
                stream.client.auth_headers.assert_called_with("GET", WS_PATH)
                self.assertEqual(stream.client.auth_headers.call_count, 2)
            finally:
                stream.close()
        self.assertTrue(second.closed)
        with self.assertRaises(ValueError):
            stream.snapshot()
