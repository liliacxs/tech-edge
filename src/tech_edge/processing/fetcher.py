import asyncio
import weakref
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from tech_edge.processing.errors import (
    AccessDeniedError,
    FetchError,
    ResponseTooLargeError,
    TransientFetchError,
    UnsupportedContentTypeError,
)
from tech_edge.processing.network_guard import DestinationPolicy

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
ACCESS_DENIED_STATUS = frozenset({401, 402, 403, 451})
HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})


@dataclass(frozen=True, slots=True)
class FetchedPage:
    requested_url: str
    final_url: str
    content: bytes


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header given as seconds or as an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class Fetcher:
    """Fetches HTML pages with bounded concurrency, timeouts and a response size cap.

    One call is one attempt. Retrying is the caller's job, so concurrency slots are
    released while a job waits out its backoff. Redirects are followed here, not by
    httpx, so every hop is checked against the destination policy before any request
    is sent. The client's transport should be a GuardedTransport, which checks the
    addresses each host name resolves to.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        max_concurrency: int,
        max_per_host: int,
        total_timeout: float,
        max_bytes: int,
        max_redirects: int,
        policy: DestinationPolicy,
    ) -> None:
        self._client = client
        self._max_redirects = max_redirects
        self._policy = policy
        self._global_slots = asyncio.Semaphore(max_concurrency)
        # Weak values: a host's semaphore disappears once no job is using it.
        self._host_slots: weakref.WeakValueDictionary[str, asyncio.Semaphore] = (
            weakref.WeakValueDictionary()
        )
        self._max_per_host = max_per_host
        self._total_timeout = total_timeout
        self._max_bytes = max_bytes

    def _slot_for(self, host: str) -> asyncio.Semaphore:
        slot = self._host_slots.get(host)
        if slot is None:
            slot = asyncio.Semaphore(self._max_per_host)
            self._host_slots[host] = slot
        return slot

    async def fetch(self, url: str) -> FetchedPage:
        host_slot = self._slot_for(httpx.URL(url).host)
        async with host_slot, self._global_slots:
            try:
                async with asyncio.timeout(self._total_timeout):
                    return await self._fetch(url)
            except TimeoutError as exc:
                raise TransientFetchError(f"timed out after {self._total_timeout}s") from exc
            except httpx.TimeoutException as exc:
                raise TransientFetchError(f"timed out: {type(exc).__name__}") from exc
            except (httpx.UnsupportedProtocol, httpx.LocalProtocolError) as exc:
                raise FetchError(f"invalid request: {exc}") from exc
            except httpx.TransportError as exc:
                raise TransientFetchError(f"connection error: {type(exc).__name__}") from exc
            except httpx.RequestError as exc:
                # DecodingError and the like: retrying gives the same result.
                raise FetchError(f"{type(exc).__name__}: {exc}") from exc

    async def _fetch(self, url: str) -> FetchedPage:
        target = httpx.URL(url)
        for _ in range(self._max_redirects + 1):
            self._policy.check_url(target)
            request = self._client.build_request("GET", target)
            response = await self._client.send(request, stream=True)
            try:
                if not response.has_redirect_location:
                    return await self._read(url, response)
                try:
                    target = response.url.join(response.headers["location"])
                except httpx.InvalidURL as exc:
                    raise FetchError(f"invalid redirect location: {exc}") from exc
            finally:
                await response.aclose()
        raise FetchError(f"more than {self._max_redirects} redirects")

    async def _read(self, url: str, response: httpx.Response) -> FetchedPage:
        status = response.status_code
        if status in RETRYABLE_STATUS:
            raise TransientFetchError(
                f"HTTP {status}",
                retry_after=parse_retry_after(response.headers.get("retry-after")),
            )
        if status in ACCESS_DENIED_STATUS:
            raise AccessDeniedError(f"HTTP {status}: access denied, likely a login or paywall")
        if status >= 400:
            raise FetchError(f"HTTP {status}")

        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type and content_type not in HTML_CONTENT_TYPES:
            raise UnsupportedContentTypeError(f"expected HTML, got {content_type}")

        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self._max_bytes:
            raise ResponseTooLargeError(f"declared size {declared} exceeds {self._max_bytes}")

        # Count decoded bytes as they arrive, so a lying or missing Content-Length
        # header, or a compression bomb, cannot get past the limit.
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > self._max_bytes:
                raise ResponseTooLargeError(f"response exceeds {self._max_bytes} bytes")

        return FetchedPage(requested_url=url, final_url=str(response.url), content=bytes(body))
