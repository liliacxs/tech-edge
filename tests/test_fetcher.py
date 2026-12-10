from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from tech_edge.processing.errors import (
    AccessDeniedError,
    FetchError,
    ResponseTooLargeError,
    TransientFetchError,
    UnsupportedContentTypeError,
)
from tech_edge.processing.fetcher import Fetcher

pytestmark = pytest.mark.anyio

HTML = {"content-type": "text/html; charset=utf-8"}
URL = "https://example.com/article"


def make_fetcher(
    handler: Callable[[httpx.Request], httpx.Response], *, max_bytes: int = 1000
) -> Fetcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    return Fetcher(client, max_concurrency=5, max_per_host=2, total_timeout=5, max_bytes=max_bytes)


async def test_returns_page_content() -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(200, headers=HTML, content=b"<html>hi</html>"))
    page = await fetcher.fetch(URL)
    assert page.content == b"<html>hi</html>"
    assert page.final_url == URL


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_transient_status_is_retryable(status: int) -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(status, headers={"retry-after": "7"}))
    with pytest.raises(TransientFetchError) as info:
        await fetcher.fetch(URL)
    assert info.value.retryable and info.value.retry_after == 7


async def test_not_found_is_permanent() -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(404))
    with pytest.raises(FetchError) as info:
        await fetcher.fetch(URL)
    assert not info.value.retryable


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_paywall_statuses_are_access_denied(status: int) -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(status))
    with pytest.raises(AccessDeniedError):
        await fetcher.fetch(URL)


async def test_rejects_non_html() -> None:
    fetcher = make_fetcher(
        lambda r: httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")
    )
    with pytest.raises(UnsupportedContentTypeError):
        await fetcher.fetch(URL)


async def test_rejects_declared_oversize_response() -> None:
    fetcher = make_fetcher(lambda r: httpx.Response(200, headers=HTML, content=b"x" * 2000))
    with pytest.raises(ResponseTooLargeError):
        await fetcher.fetch(URL)


async def test_rejects_oversize_stream_without_content_length() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"x" * 300

    fetcher = make_fetcher(lambda r: httpx.Response(200, headers=HTML, content=chunks()))
    with pytest.raises(ResponseTooLargeError):
        await fetcher.fetch(URL)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
async def test_network_errors_are_transient(error: type[httpx.TransportError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("boom", request=request)

    with pytest.raises(TransientFetchError):
        await make_fetcher(handler).fetch(URL)
