from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from tech_edge.processing.errors import (
    AccessDeniedError,
    BlockedDestinationError,
    FetchError,
    ResponseTooLargeError,
    TransientFetchError,
    UnsupportedContentTypeError,
)
from tech_edge.processing.fetcher import Fetcher
from tech_edge.processing.network_guard import DestinationPolicy

pytestmark = pytest.mark.anyio

HTML = {"content-type": "text/html; charset=utf-8"}
URL = "https://example.com/article"


def make_fetcher(
    handler: Callable[[httpx.Request], httpx.Response], *, max_bytes: int = 1000
) -> Fetcher:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Fetcher(
        client,
        max_concurrency=5,
        max_per_host=2,
        total_timeout=5,
        max_bytes=max_bytes,
        max_redirects=3,
        policy=DestinationPolicy(),
    )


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


# --- redirects -------------------------------------------------------------------


class Site:
    """A fake web: path or URL -> response, recording every URL requested."""

    def __init__(self, routes: dict[str, httpx.Response]) -> None:
        self.routes = routes
        self.requested: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        return self.routes.get(str(request.url)) or httpx.Response(404)


def redirect(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


async def test_follows_redirects_and_reports_the_final_url() -> None:
    site = Site(
        {
            URL: redirect("/moved"),
            "https://example.com/moved": redirect("https://www.example.com/final", 301),
            "https://www.example.com/final": httpx.Response(200, headers=HTML, content=b"ok"),
        }
    )
    page = await make_fetcher(site).fetch(URL)
    assert page.final_url == "https://www.example.com/final"
    assert page.requested_url == URL
    assert page.content == b"ok"


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/admin",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data/iam/",
        "http://[::ffff:10.0.0.1]/",
        "https://example.com:6379/",
        "file:///etc/passwd",
        "gopher://example.com/",
    ],
)
async def test_redirects_to_blocked_destinations_are_never_requested(target: str) -> None:
    site = Site({URL: redirect(target)})
    with pytest.raises(BlockedDestinationError) as info:
        await make_fetcher(site).fetch(URL)
    assert not info.value.retryable
    assert site.requested == [URL]  # the blocked target was never contacted


async def test_too_many_redirects_fail_permanently() -> None:
    site = Site({f"https://example.com/{i}": redirect(f"/{i + 1}") for i in range(10)})
    with pytest.raises(FetchError) as info:
        await make_fetcher(site).fetch("https://example.com/0")
    assert "redirects" in str(info.value) and not info.value.retryable
    assert len(site.requested) == 4  # the first request plus 3 redirects


async def test_blocked_start_url_is_never_requested() -> None:
    site = Site({})
    with pytest.raises(BlockedDestinationError):
        await make_fetcher(site).fetch("http://10.1.2.3/")
    assert site.requested == []
