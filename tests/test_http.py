"""Offline tests for the shared polite fetch helper."""

import asyncio
import gzip
import socket
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import httpx

from news.http import USER_AGENT, FeedFetchError, _get, fetch_bytes

SEND = "news.http.httpx.AsyncHTTPTransport.handle_async_request"


def _response(status: int, content: bytes = b"<rss/>", headers=None) -> httpx.Response:
    request = httpx.Request("GET", "https://publisher.example/feed")
    return httpx.Response(status, content=content, headers=headers or {}, request=request)


class FetchBytesTests(unittest.TestCase):
    def test_success_sends_identifying_user_agent_and_timeout(self):
        with patch("news.http._download", return_value=_response(200)) as get:
            body = fetch_bytes("https://publisher.example/feed", source="Demo", sleep=lambda _s: None)
        self.assertEqual(body, b"<rss/>")
        kwargs = get.call_args.kwargs
        self.assertEqual(kwargs["headers"]["User-Agent"], USER_AGENT)
        self.assertLessEqual(kwargs["timeout"], 10.0)
        self.assertGreater(kwargs["timeout"], 9.0)

    def test_retries_transient_status_then_succeeds(self):
        sleeps: list[float] = []
        responses = [_response(503), _response(429, headers={"Retry-After": "5"}), _response(200)]
        with patch("news.http._download", side_effect=responses) as get:
            body = fetch_bytes("https://publisher.example/feed", source="Demo", sleep=sleeps.append)
        self.assertEqual(body, b"<rss/>")
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleeps, [2.0, 5.0])

    def test_retries_timeouts_and_gives_up(self):
        sleeps: list[float] = []
        with patch("news.http._download", side_effect=httpx.ReadTimeout("slow")) as get:
            with self.assertRaises(FeedFetchError) as ctx:
                fetch_bytes("https://publisher.example/feed", source="Demo", attempts=3, sleep=sleeps.append)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleeps, [2.0, 4.0])
        self.assertIn("ReadTimeout", str(ctx.exception))

    def test_permanent_client_error_is_not_retried(self):
        with patch("news.http._download", return_value=_response(403)) as get:
            with self.assertRaises(httpx.HTTPStatusError):
                fetch_bytes("https://publisher.example/feed", source="Demo", sleep=lambda _s: None)
        self.assertEqual(get.call_count, 1)

    def test_retry_after_is_capped(self):
        sleeps: list[float] = []
        responses = [_response(429, headers={"Retry-After": "3600"}), _response(200)]
        with patch("news.http._download", side_effect=responses):
            fetch_bytes("https://publisher.example/feed", source="Demo", budget=120, sleep=sleeps.append)
        self.assertEqual(sleeps, [60.0])

    def test_slow_publisher_stops_within_the_budget(self):
        now = [0.0]

        def slow(*_args, timeout, **_kwargs):
            now[0] += timeout
            raise httpx.ReadTimeout("slow")

        def sleep(seconds):
            now[0] += seconds

        with patch("news.http._download", side_effect=slow):
            with self.assertRaises(FeedFetchError):
                fetch_bytes("https://publisher.example/feed", source="Demo", sleep=sleep, clock=lambda: now[0])
        # Four feeds run one after the other inside the control plane's 120 s.
        self.assertLessEqual(now[0] * 4, 110)

    def test_trickling_response_is_cut_at_the_budget_and_closed(self):
        closed = threading.Event()

        class Trickle(httpx.AsyncByteStream):  # every read is in time, the whole body never ends
            async def __aiter__(self):
                while True:
                    await asyncio.sleep(0.01)
                    yield b"x"

            async def aclose(self):
                closed.set()

        started = time.monotonic()
        with patch(SEND, return_value=httpx.Response(200, stream=Trickle())):
            with self.assertRaises(FeedFetchError) as ctx:
                fetch_bytes("https://publisher.example/feed", source="Demo", budget=0.3)
        self.assertTrue(closed.is_set())  # closed before the fetch returns
        self.assertLess(time.monotonic() - started, 2)
        self.assertIn("ReadTimeout", str(ctx.exception))

    def test_error_body_is_not_read(self):
        class Never(httpx.AsyncByteStream):
            async def __aiter__(self):
                raise AssertionError("the body of an error is not read")
                yield b""

        limited = httpx.Response(429, headers={"Retry-After": "60"}, stream=Never())
        with patch(SEND, return_value=limited) as send:
            for _ in range(2):
                with self.assertRaises(FeedFetchError):
                    fetch_bytes("https://publisher.example/feed", source="Demo")
        self.assertEqual(send.call_count, 1)
        for status in (403, 404):
            with patch(SEND, return_value=httpx.Response(status, stream=Never())):
                with self.assertRaises(httpx.HTTPStatusError):
                    fetch_bytes(f"https://publisher.example/{status}", source="Demo")

    def test_redirects_are_followed_up_to_the_httpx_default(self):
        def answer(request):
            hop = int(request.url.path.strip("/"))
            if hop < hops:
                return httpx.Response(302, headers={"Location": f"/{hop + 1}"})
            return httpx.Response(200, content=b"<rss/>")

        with patch(SEND, side_effect=answer):
            hops = 20
            self.assertEqual(_get("https://publisher.example/0", {}, 1, 5).content, b"<rss/>")
            hops = 21
            with self.assertRaises(httpx.TooManyRedirects):
                _get("https://publisher.example/0", {}, 1, 5)

    def test_no_redirect_hop_after_the_limit(self):
        async def late(_request):
            await asyncio.sleep(0.5)
            return httpx.Response(302, headers={"Location": "/new"})

        with patch(SEND, side_effect=late) as send:
            with self.assertRaises(httpx.ReadTimeout):
                _get("https://publisher.example/feed", {}, 1, 0.05)
        self.assertEqual(send.call_count, 1)

    def test_retry_after_may_be_a_date(self):
        when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=50), usegmt=True)
        waits: list[float] = []
        answers = [_response(429, headers={"Retry-After": when}), _response(200)]
        with patch("news.http._download", side_effect=answers):
            fetch_bytes("https://publisher.example/feed", source="Demo", budget=120, sleep=waits.append)
        self.assertGreater(waits[0], 45)
        self.assertLessEqual(waits[0], 50)

    def test_stalled_lookup_is_cancelled_and_nothing_connects_later(self):
        release, returned = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stalled(*_args, **_kwargs):
            release.wait(10)
            returned.set()
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9))]

        started = time.monotonic()
        with patch.dict("os.environ", clear=True), patch("news.http.socket.getaddrinfo", side_effect=stalled):
            with patch("socket.socket.connect") as connect:
                with self.assertRaises(FeedFetchError):
                    fetch_bytes("http://publisher.example/feed", source="Demo", budget=0.2)
                self.assertLess(time.monotonic() - started, 2)
                release.set()
                self.assertTrue(returned.wait(2))
                time.sleep(0.05)
        connect.assert_not_called()

    def test_compressed_body_and_retry_after_survive_the_download(self):
        packed = httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(b"<rss/>"))
        with patch(SEND, return_value=packed):
            self.assertEqual(fetch_bytes("https://publisher.example/feed", source="Demo"), b"<rss/>")

    def test_overslept_wait_keeps_the_last_error(self):
        now = [0.0]

        def oversleep(_seconds):
            now[0] = 26.0

        with patch("news.http._download", return_value=_response(503)) as get:
            with self.assertRaises(FeedFetchError) as ctx:
                fetch_bytes("https://publisher.example/feed", source="Demo", sleep=oversleep, clock=lambda: now[0])
        self.assertEqual(get.call_count, 1)
        self.assertIn("after 1 attempts: HTTP 503", str(ctx.exception))

    def test_wait_longer_than_the_budget_gives_up_at_once(self):
        sleeps: list[float] = []
        with patch("news.http._download", return_value=_response(429, headers={"Retry-After": "60"})) as get:
            with self.assertRaises(FeedFetchError) as ctx:
                fetch_bytes("https://publisher.example/feed", source="Demo", sleep=sleeps.append)
        self.assertEqual((get.call_count, sleeps), (1, []))
        self.assertIn("after 1 attempts: HTTP 429", str(ctx.exception))

    def test_a_rerun_does_not_ask_again_before_retry_after_ends(self):
        limited = _response(429, headers={"Retry-After": "60"})
        with patch("news.http._download", return_value=limited) as get:
            for _ in range(2):  # the control plane reruns the collector a second later
                with self.assertRaises(FeedFetchError) as ctx:
                    fetch_bytes("https://publisher.example/feed", source="Demo", sleep=lambda _s: None)
        self.assertEqual(get.call_count, 1)
        self.assertIn("asked to wait", str(ctx.exception))

    def test_retry_after_of_the_last_attempt_is_kept(self):
        limited = _response(429, headers={"Retry-After": "5"})
        waits: list[float] = []
        with patch("news.http._download", return_value=limited):
            for _ in range(2):
                with self.assertRaises(FeedFetchError):
                    fetch_bytes("https://publisher.example/feed", source="Demo", attempts=1, sleep=waits.append)
        self.assertEqual(len(waits), 1)
        self.assertGreater(waits[0], 4)

    def test_empty_body_is_rejected(self):
        with patch("news.http._download", return_value=_response(200, content=b"")):
            with self.assertRaises(ValueError):
                fetch_bytes("https://publisher.example/feed", source="Demo", sleep=lambda _s: None)


if __name__ == "__main__":
    unittest.main()
