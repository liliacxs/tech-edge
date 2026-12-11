import asyncio
import os

import pytest

from tech_edge.processing.errors import ExtractionError
from tech_edge.processing.extraction_pool import ExtractionPool, gil_enabled, resolve_kind
from tech_edge.processing.extractor import ExtractedArticle
from tests.helpers import make_content

pytestmark = pytest.mark.anyio

PAGE = (
    "<html><head><title>Pool test</title></head><body><article><p>"
    + "Parallel extraction keeps the event loop free for requests. " * 20
    + "</p></article></body></html>"
).encode()


def crash_on_poison(html: bytes, url: str, *, max_chars: int) -> ExtractedArticle:
    """Stands in for a parser that segfaults: kills its worker process on bad input."""
    if html == b"poison":
        os._exit(1)
    return make_content(text=html.decode())


def test_auto_picks_processes_with_the_gil_and_threads_without() -> None:
    assert resolve_kind("auto") == ("process" if gil_enabled() else "thread")
    assert resolve_kind("thread") == "thread"


@pytest.mark.parametrize("kind", ["process", "thread"])
async def test_extracts_pages_concurrently(kind: str) -> None:
    pool = ExtractionPool(kind, 2)  # type: ignore[arg-type]
    try:
        results = await asyncio.gather(
            *(pool.extract(PAGE, f"https://example.com/{i}", max_chars=5000) for i in range(4))
        )
    finally:
        pool.shutdown()
    assert all(result.title == "Pool test" for result in results)
    assert [result.url for result in results] == [f"https://example.com/{i}" for i in range(4)]


async def test_survives_a_crashing_worker() -> None:
    pool = ExtractionPool("process", 2, extract=crash_on_poison)
    try:
        with pytest.raises(ExtractionError, match="crashed"):
            await pool.extract(b"poison", "https://example.com/bad", max_chars=100)
        healthy = await pool.extract(b"fine page", "https://example.com/ok", max_chars=100)
    finally:
        pool.shutdown()
    assert healthy.text == "fine page"
