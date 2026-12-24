"""Polite, bounded HTTP fetch shared by the RSS adapters.

Every adapter identifies itself with the same User-Agent, uses a finite
timeout, and retries only transient failures (timeouts, connection errors,
HTTP 429 and 5xx) with exponential backoff. Permanent client errors such as
403/404 fail immediately so a blocked feed is not hammered.

One fetch, retries and waits included, ends after ``budget`` seconds: the
control plane stops the whole collector (four feeds, one after the other) at
120 s, so one slow publisher must not use up the others' time.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

import httpx

USER_AGENT = "book-news-scraping/1.0 (+https://github.com/bookchaowalit/content-news-scraper)"
RSS_ACCEPT = "application/rss+xml, application/atom+xml, application/xml, text/xml"
DEFAULT_TIMEOUT = 10.0
DEFAULT_BUDGET = 25.0
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 2.0
MAX_RETRY_AFTER = 60.0
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class FeedFetchError(RuntimeError):
    """Raised when a feed cannot be fetched after the bounded retries."""


def _retry_after_seconds(response: httpx.Response, fallback: float) -> float:
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isdigit():
        return min(float(raw), MAX_RETRY_AFTER)
    return fallback


def _get(url: str, headers: dict[str, str], timeout: float, limit: float) -> httpx.Response:
    """``httpx.get`` that returns or raises within ``limit`` seconds of wall time.

    httpx applies its timeout to each network step, so redirects or a body that trickles in can
    take far longer. The request runs in a daemon thread that is left behind when time is up; it
    holds nothing but its own connection and does not keep the process alive.
    """
    done: list[httpx.Response] = []
    failed: list[Exception] = []

    def work() -> None:
        try:
            done.append(httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True))
        except Exception as exc:  # noqa: BLE001 - raised again in the caller's thread
            failed.append(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(limit)
    if failed:
        raise failed[0]
    if not done:
        raise httpx.ReadTimeout("time budget used up")
    return done[0]


def fetch_bytes(
    url: str,
    *,
    source: str,
    accept: str = RSS_ACCEPT,
    timeout: float = DEFAULT_TIMEOUT,
    attempts: int = DEFAULT_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    budget: float = DEFAULT_BUDGET,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bytes:
    """Fetch ``url`` and return a non-empty body or raise ``FeedFetchError``."""

    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    last_error = "unknown error"
    end = clock() + budget
    for attempt in range(1, attempts + 1):
        delay = backoff * (2 ** (attempt - 1))
        left = end - clock()
        if left <= 0:  # the wait before this attempt ran over
            attempt -= 1
            break
        try:
            response = _get(url, headers, min(timeout, left), left)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = type(exc).__name__
        else:
            status = getattr(response, "status_code", 200)
            if status in RETRYABLE_STATUS:
                last_error = f"HTTP {status}"
                delay = _retry_after_seconds(response, delay)
            else:
                response.raise_for_status()
                if not response.content:
                    raise ValueError(f"{source} response is empty")
                return response.content
        if attempt == attempts or clock() + delay >= end:
            break
        sleep(delay)
    raise FeedFetchError(f"{source} fetch failed after {attempt} attempts: {last_error}")
