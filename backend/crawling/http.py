"""Polite, bounded HTTP transport shared by managed crawls and CLI downloaders."""

import asyncio
import datetime as dt
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterable
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import aiohttp
from tqdm import tqdm

LOG = logging.getLogger(__name__)
MAX_BODY = 5 * 1024 * 1024
REDIRECTS = frozenset({301, 302, 303, 307, 308})


async def parallel[T, R](
    values: Iterable[T],
    action: Callable[[T], Awaitable[R]],
    concurrency: int,
    *,
    progress: tqdm | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> list[R]:
    """Run `action` on a bounded worker pool, keep input order, and cancel peers on failure."""
    if concurrency < 1:
        raise ValueError("Concurrency must be positive")
    iterator = enumerate(values)
    results: dict[int, R] = {}

    async def worker() -> None:
        for index, value in iterator:
            results[index] = await action(value)
            if progress is not None:
                progress.update()
            if checkpoint is not None and len(results) % concurrency == 0:
                checkpoint()
            await asyncio.sleep(0)

    tasks = [asyncio.create_task(worker()) for _ in range(concurrency)]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if checkpoint is not None:
            checkpoint()
    return [results[index] for index in sorted(results)]


def retry_delay(error: Exception, attempts: int, max_wait: float = 120) -> float:
    """Honor Retry-After up to `max_wait` seconds, else back off exponentially."""
    header = (
        error.headers.get("Retry-After") if isinstance(error, aiohttp.ClientResponseError) and error.headers else None
    )
    if not header:
        return min(60.0, 2**attempts)
    try:
        seconds = float(header)
    except ValueError:
        seconds = (parsedate_to_datetime(header) - dt.datetime.now(dt.UTC)).total_seconds()
    if not math.isfinite(seconds) or seconds > max_wait:
        raise ValueError(f"Retry-After {header!r} exceeds the worker wait budget; retry this crawl later")
    return max(0, seconds)


def origin(url: str) -> str:
    """Return scheme://host[:port] without credentials, path or fragment."""
    parts = urlsplit(url)
    if parts.username or parts.password or parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"URL outside configured origin: {url}")
    return f"{parts.scheme}://{parts.netloc}"


class Fetcher:
    """Same-origin GETs with request spacing, bounded redirects/bodies and transient-error retries."""

    def __init__(
        self,
        *origins: str,
        delay: float = 0.0,
        accept: tuple[str, ...] | None = ("html",),
        attempts: int = 4,
        max_wait: float = 120,
    ) -> None:
        """Allow only `origins`; `accept` are Content-Type substrings (None accepts any)."""
        if not origins or not math.isfinite(delay) or attempts < 1:
            raise ValueError("Expected an origin, a finite delay and at least one attempt")
        self.origins = frozenset(origin(url) for url in origins)
        self.delay = delay
        self.accept = accept
        self.attempts = attempts
        self.max_wait = max_wait
        self.lock = asyncio.Lock()
        self.last_request = 0.0

    def check_url(self, url: str) -> str:
        """Apply the same-origin policy to discovery and every redirect."""
        url = url.partition("#")[0]
        try:
            allowed = origin(url) in self.origins
        except ValueError:
            allowed = False
        if not allowed:
            raise ValueError(f"URL outside configured origin: {url}")
        return url

    async def fetch(self, session: aiohttp.ClientSession, url: str) -> str:
        """Return the decoded body of the final same-origin response."""
        data, charset = await self._follow(session, url)
        return data.decode(charset)

    async def read(self, session: aiohttp.ClientSession, url: str) -> bytes:
        """Return the raw body of the final same-origin response."""
        return (await self._follow(session, url))[0]

    async def _follow(self, session: aiohttp.ClientSession, url: str) -> tuple[bytes, str]:
        url = self.check_url(url)
        for _ in range(6):
            result = await self._attempt(session, url)
            if not isinstance(result, str):
                return result
            url = self.check_url(urljoin(url, result))
        raise ValueError(f"Too many redirects: {url}")

    async def _attempt(self, session: aiohttp.ClientSession, url: str) -> tuple[bytes, str] | str:
        for attempt in range(1, self.attempts + 1):
            if self.delay > 0:
                async with self.lock:
                    if (wait := self.delay - (time.monotonic() - self.last_request)) > 0:
                        await asyncio.sleep(wait)
                    self.last_request = time.monotonic()
            try:
                return await self._request(session, url)
            except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientResponseError) as error:
                if attempt == self.attempts or (
                    isinstance(error, aiohttp.ClientResponseError) and error.status != 429 and error.status < 500
                ):
                    raise
                delay = retry_delay(error, attempt, self.max_wait)
                LOG.warning("Retrying %s in %.1fs after %s", url, delay, error)
                await asyncio.sleep(delay)
        raise RuntimeError(f"Retries exhausted: {url}")

    async def _request(self, session: aiohttp.ClientSession, url: str) -> tuple[bytes, str] | str:
        """Return `(body, charset)`, or a redirect Location to follow."""
        async with session.get(url, allow_redirects=False) as response:
            if response.status in REDIRECTS:
                return location(response, url)
            response.raise_for_status()
            return await self._read(response, url)

    async def _read(self, response: aiohttp.ClientResponse, url: str) -> tuple[bytes, str]:
        content_type = response.headers.get("Content-Type", "").casefold()
        if response.status != 200 or (self.accept is not None and not any(k in content_type for k in self.accept)):
            raise ValueError(f"Expected {'/'.join(self.accept or ('any',)).upper()} 200 response at {url}")
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > MAX_BODY:
                raise ValueError(f"Page exceeds {MAX_BODY} bytes: {url}")
        return bytes(data), response.charset or "utf-8"


def location(response: aiohttp.ClientResponse, url: str) -> str:
    """Return a redirect target, rejecting redirects without Location."""
    if not (target := response.headers.get("Location")):
        raise ValueError(f"Redirect without Location: {url}")
    return target
