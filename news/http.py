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

import hashlib
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

import httpx

USER_AGENT = "book-news-scraping/1.0 (+https://github.com/bookchaowalit/content-news-scraper)"
RSS_ACCEPT = "application/rss+xml, application/atom+xml, application/xml, text/xml"
DEFAULT_TIMEOUT = 10.0
DEFAULT_BUDGET = 25.0
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 2.0
MAX_RETRY_AFTER = 60.0
COOLDOWN_DIR = Path.home() / ".cache" / "book-news-scraping" / "cooldown"
MAX_REDIRECTS = 5
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class FeedFetchError(RuntimeError):
    """Raised when a feed cannot be fetched after the bounded retries."""


def _retry_after_seconds(response: httpx.Response, fallback: float) -> float:
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isdigit():
        return min(float(raw), MAX_RETRY_AFTER)
    try:
        wait = parsedate_to_datetime(raw).timestamp() - time.time()
    except (ValueError, OverflowError):
        return fallback
    return min(max(wait, 0.0), MAX_RETRY_AFTER)


def _download(url: str, *, headers: dict[str, str], timeout: float, limit: float) -> httpx.Response:
    """GET that starts no step after ``limit`` seconds; the connection is closed then."""
    end = time.monotonic() + limit
    with httpx.Client(headers=headers, timeout=timeout) as client:
        for _ in range(MAX_REDIRECTS + 1):
            if time.monotonic() >= end:
                raise httpx.ReadTimeout("time budget used up")
            with client.stream("GET", url) as response:
                if time.monotonic() >= end and response.status_code not in RETRYABLE_STATUS:
                    raise httpx.ReadTimeout("time budget used up")
                if response.next_request is not None:  # its body is not needed
                    url = str(response.next_request.url)
                    continue
                kept = {k: v for k, v in response.headers.items() if k.lower() == "retry-after"}
                body = bytearray()
                if response.status_code not in RETRYABLE_STATUS:  # those are decided by the headers alone
                    for chunk in response.iter_bytes():
                        body += chunk
                        if time.monotonic() >= end:
                            raise httpx.ReadTimeout("time budget used up")
                return httpx.Response(response.status_code, headers=kept, content=bytes(body), request=response.request)
    raise httpx.TooManyRedirects("too many redirects")


def _get(url: str, headers: dict[str, str], timeout: float, limit: float) -> httpx.Response:
    """``_download`` that returns or raises within ``limit`` seconds of wall time.

    httpx applies its timeout to each network step and none to the DNS lookup, so the download runs
    in a daemon thread. One left behind ends by itself at its next network step or timeout, and it
    does not keep the process alive.
    """
    done: list[httpx.Response] = []
    failed: list[Exception] = []

    def work() -> None:
        try:
            done.append(_download(url, headers=headers, timeout=timeout, limit=limit))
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


def _cooldown_file(url: str) -> Path:
    return COOLDOWN_DIR / hashlib.sha256(url.encode()).hexdigest()[:16]


def _cooldown_left(url: str) -> float:
    """Seconds left of a Retry-After an earlier run could not wait out (the control plane reruns at once)."""
    try:
        return min(float(_cooldown_file(url).read_text()) - time.time(), MAX_RETRY_AFTER)
    except (OSError, ValueError):
        return 0.0


def _save_cooldown(url: str, seconds: float) -> None:
    try:
        COOLDOWN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _cooldown_file(url).write_text(str(time.time() + seconds))
    except OSError:
        pass  # only a courtesy to the publisher: the fetch has failed either way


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
    cooldown = _cooldown_left(url)
    if cooldown >= budget:
        raise FeedFetchError(f"{source} fetch not tried: the publisher asked to wait {cooldown:.0f} s more")
    end = clock() + budget
    if cooldown > 0:
        sleep(cooldown)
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
                if "Retry-After" in response.headers and (attempt == attempts or clock() + delay >= end):
                    _save_cooldown(url, delay)
            else:
                response.raise_for_status()
                if not response.content:
                    raise ValueError(f"{source} response is empty")
                return response.content
        if attempt == attempts or clock() + delay >= end:
            break
        sleep(delay)
    raise FeedFetchError(f"{source} fetch failed after {attempt} attempts: {last_error}")
