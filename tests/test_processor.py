import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

import pytest

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, ArticleStatus, BatchStatus, Claim, new_batch
from tech_edge.processing.errors import AccessDeniedError, AnalysisError, TransientFetchError
from tech_edge.processing.extraction_pool import ExtractionPool
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.processing.fetcher import FetchedPage
from tech_edge.processing.processor import BatchProcessor
from tech_edge.storage.repository import Repository
from tests.helpers import make_analysis

pytestmark = pytest.mark.anyio

ARTICLE_HTML = (
    "<html><head><title>Story</title></head><body><article><p>"
    + "Plenty of readable words in this article body. " * 20
    + "</p></article></body></html>"
).encode()

type Step = Exception | bytes | Callable[[], Awaitable[bytes]]


class FakeFetcher:
    """Serves scripted results per URL: each fetch takes the next one."""

    def __init__(self, script: dict[str, list[Step]]) -> None:
        self.script = script
        self.calls: dict[str, int] = {}

    async def fetch(self, url: str) -> FetchedPage:
        self.calls[url] = self.calls.get(url, 0) + 1
        step = self.script[url].pop(0)
        if isinstance(step, Exception):
            raise step
        content = step if isinstance(step, bytes) else await step()
        return FetchedPage(requested_url=url, final_url=url, content=content)


class FakeAnalyser:
    def __init__(self, fail_for: set[str] | None = None) -> None:
        self.fail_for = fail_for or set()

    async def analyse(self, article: ExtractedArticle) -> ArticleAnalysis:
        if article.url in self.fail_for:
            raise AnalysisError("response did not match the schema")
        return make_analysis()


async def no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def extraction() -> AsyncIterator[ExtractionPool]:
    pool = ExtractionPool("thread", 2)
    yield pool
    pool.shutdown()


class Harness:
    def __init__(self, repository: Repository, extraction: ExtractionPool) -> None:
        self.repository = repository
        self.extraction = extraction
        self.processors: list[BatchProcessor] = []

    async def batch(self, urls: list[str]) -> tuple[UUID, dict[str, UUID]]:
        batch, articles = new_batch(urls, datetime.now(UTC))
        await self.repository.create_batch(batch, articles)
        return batch.id, {a.url: a.id for a in articles}

    def processor(
        self,
        fetcher: FakeFetcher,
        analyser: FakeAnalyser | None = None,
        **options: float,
    ) -> BatchProcessor:
        settings: dict[str, float] = {
            "max_in_flight": 10,
            "lease_seconds": 60,
            "poll_interval": 0.05,
            "article_timeout": 30,
            "max_concurrent_analyses": 4,
        } | options
        processor = BatchProcessor(
            fetcher,
            analyser or FakeAnalyser(),
            self.repository,
            self.extraction,
            max_in_flight=int(settings["max_in_flight"]),
            lease_seconds=settings["lease_seconds"],
            poll_interval=settings["poll_interval"],
            article_timeout=settings["article_timeout"],
            max_concurrent_analyses=int(settings["max_concurrent_analyses"]),
            max_attempts=3,
            retry_base_delay=1,
            retry_max_delay=10,
            max_text_chars=5000,
            sleep=no_sleep,
        )
        self.processors.append(processor)
        return processor

    async def run(self, processor: BatchProcessor) -> None:
        processor.start()
        async with asyncio.timeout(10):
            await processor.wait_idle()

    async def article(self, article_id: UUID) -> Article:
        found = await self.repository.get_article(article_id)
        assert found is not None
        return found

    async def batch_status(self, batch_id: UUID) -> BatchStatus:
        batch = await self.repository.get_batch(batch_id)
        assert batch is not None
        return batch.status


@pytest.fixture
async def harness(repository: Repository, extraction: ExtractionPool) -> AsyncIterator[Harness]:
    harness = Harness(repository, extraction)
    yield harness
    for processor in harness.processors:
        await processor.aclose(grace_seconds=1)


async def test_one_failure_does_not_stop_the_batch(harness: Harness) -> None:
    script: dict[str, list[Step]] = {
        "https://a.com/ok": [ARTICLE_HTML],
        "https://b.com/flaky": [TransientFetchError("503"), ARTICLE_HTML],
        "https://c.com/paywall": [AccessDeniedError("HTTP 402")],
        "https://d.com/down": [TransientFetchError("timeout")] * 3,
        "https://e.com/empty": [b"<html><body></body></html>"],
        "https://f.com/badllm": [ARTICLE_HTML],
    }
    batch_id, ids = await harness.batch(list(script))
    fetcher = FakeFetcher(script)
    await harness.run(harness.processor(fetcher, FakeAnalyser(fail_for={"https://f.com/badllm"})))

    assert (await harness.article(ids["https://a.com/ok"])).status is ArticleStatus.COMPLETED
    assert (await harness.article(ids["https://b.com/flaky"])).status is ArticleStatus.COMPLETED
    expected_errors = {
        "https://c.com/paywall": "access_denied",
        "https://d.com/down": "fetch_transient",
        "https://e.com/empty": "extraction_failed",
        "https://f.com/badllm": "analysis_failed",
    }
    for url, code in expected_errors.items():
        failed = await harness.article(ids[url])
        assert failed.status is ArticleStatus.FAILED
        assert failed.error is not None and failed.error.code == code
    assert fetcher.calls["https://b.com/flaky"] == 2
    assert fetcher.calls["https://c.com/paywall"] == 1  # permanent: not retried
    assert fetcher.calls["https://d.com/down"] == 3
    assert await harness.batch_status(batch_id) is BatchStatus.COMPLETED_WITH_ERRORS


async def test_content_is_kept_when_analysis_fails(harness: Harness) -> None:
    url = "https://f.com/badllm"
    _, ids = await harness.batch([url])
    await harness.run(
        harness.processor(FakeFetcher({url: [ARTICLE_HTML]}), FakeAnalyser(fail_for={url}))
    )
    article = await harness.article(ids[url])
    assert article.title == "Story" and article.status is ArticleStatus.FAILED
    text = await harness.repository.get_extracted_text(ids[url])
    assert text is not None and text.startswith("Plenty of readable words")
    assert await harness.repository.get_analyses([ids[url]]) == {}


async def test_retry_reuses_the_same_record(harness: Harness) -> None:
    url = "https://b.com/x"
    _, ids = await harness.batch([url])
    processor = harness.processor(FakeFetcher({url: [AccessDeniedError("HTTP 403"), ARTICLE_HTML]}))
    await harness.run(processor)
    assert (await harness.article(ids[url])).status is ArticleStatus.FAILED

    await harness.repository.reset_for_retry(ids[url])
    await harness.run(processor)
    article = await harness.article(ids[url])
    assert (article.status, article.attempts, article.error) == (ArticleStatus.COMPLETED, 2, None)


async def test_unexpected_errors_are_contained(harness: Harness) -> None:
    script: dict[str, list[Step]] = {
        "https://a.com/x": [RuntimeError("bug")],
        "https://b.com/y": [ARTICLE_HTML],
    }
    _, ids = await harness.batch(list(script))
    await harness.run(harness.processor(FakeFetcher(script)))
    broken = await harness.article(ids["https://a.com/x"])
    assert broken.error is not None and broken.error.code == "internal_error"
    healthy = await harness.article(ids["https://b.com/y"])
    assert healthy.status is ArticleStatus.COMPLETED


class SlowAnalyser(FakeAnalyser):
    """Records the most analyses it ever saw running at once."""

    def __init__(self) -> None:
        super().__init__()
        self.running = 0
        self.peak = 0

    async def analyse(self, article: ExtractedArticle) -> ArticleAnalysis:
        self.running += 1
        self.peak = max(self.peak, self.running)
        await asyncio.sleep(0.02)
        self.running -= 1
        return await super().analyse(article)


async def test_analysis_concurrency_is_bounded(harness: Harness) -> None:
    script: dict[str, list[Step]] = {f"https://site{i}.com/a": [ARTICLE_HTML] for i in range(8)}
    batch_id, _ = await harness.batch(list(script))
    analyser = SlowAnalyser()
    await harness.run(harness.processor(FakeFetcher(script), analyser, max_concurrent_analyses=2))
    assert analyser.peak == 2
    assert await harness.batch_status(batch_id) is BatchStatus.COMPLETED


async def test_in_flight_articles_are_bounded(harness: Harness) -> None:
    running = 0
    peak = 0

    async def slow_page() -> bytes:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return ARTICLE_HTML

    script: dict[str, list[Step]] = {f"https://s{i}.com/a": [slow_page] for i in range(9)}
    batch_id, _ = await harness.batch(list(script))
    await harness.run(harness.processor(FakeFetcher(script), max_in_flight=3))
    assert peak == 3
    assert await harness.batch_status(batch_id) is BatchStatus.COMPLETED


async def test_a_stuck_article_times_out(harness: Harness) -> None:
    async def never() -> bytes:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    script: dict[str, list[Step]] = {
        "https://slow.com/a": [never],
        "https://ok.com/b": [ARTICLE_HTML],
    }
    _, ids = await harness.batch(list(script))
    await harness.run(harness.processor(FakeFetcher(script), article_timeout=0.2))
    stuck = await harness.article(ids["https://slow.com/a"])
    assert stuck.error is not None and stuck.error.code == "article_timeout"
    ok = await harness.article(ids["https://ok.com/b"])
    assert ok.status is ArticleStatus.COMPLETED


async def test_a_stale_worker_drops_its_result(harness: Harness) -> None:
    url = "https://a.com/x"
    _, ids = await harness.batch([url])
    (stale,) = await harness.repository.claim(1, lease_seconds=0)
    await asyncio.sleep(0.01)
    (current,) = await harness.repository.claim(1, lease_seconds=60)  # another worker

    processor = harness.processor(FakeFetcher({url: [ARTICLE_HTML]}))
    assert await processor.process_article(stale) is None
    article = await harness.article(ids[url])
    assert article.status is ArticleStatus.PROCESSING  # untouched: still the other worker's
    assert article.title is None
    assert current.article.id == ids[url]


async def test_work_stops_when_its_lease_is_lost(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocks() -> bytes:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    url = "https://a.com/x"
    _, ids = await harness.batch([url])

    async def nothing_held(claims: list[Claim], lease_seconds: float) -> set[UUID]:
        return set()  # as if another worker had taken every lease over

    monkeypatch.setattr(harness.repository, "extend_leases", nothing_held)
    processor = harness.processor(FakeFetcher({url: [blocks]}), lease_seconds=0.15)
    processor.start()
    async with asyncio.timeout(5):
        await started.wait()
        await cancelled.wait()
    article = await harness.article(ids[url])
    assert article.status is ArticleStatus.PROCESSING  # left for the new lease holder


async def test_shutdown_hands_unfinished_work_back(harness: Harness) -> None:
    started = asyncio.Event()

    async def blocks() -> bytes:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    url = "https://a.com/x"
    batch_id, ids = await harness.batch([url])
    processor = harness.processor(FakeFetcher({url: [blocks]}))
    processor.start()
    async with asyncio.timeout(5):
        await started.wait()
    await processor.aclose(grace_seconds=0.05)

    article = await harness.article(ids[url])
    assert (article.status, article.attempts) == (ArticleStatus.PENDING, 1)
    assert await harness.batch_status(batch_id) is BatchStatus.PENDING


async def test_work_abandoned_by_a_crashed_worker_is_finished(harness: Harness) -> None:
    script: dict[str, list[Step]] = {
        "https://a.com/1": [ARTICLE_HTML],
        "https://b.com/2": [ARTICLE_HTML],
    }
    batch_id, ids = await harness.batch(list(script))
    # A worker claimed the first article and died: its lease simply runs out.
    (abandoned,) = await harness.repository.claim(1, lease_seconds=0.05)
    assert abandoned.article.id == ids["https://a.com/1"]
    await asyncio.sleep(0.1)

    await harness.run(harness.processor(FakeFetcher(script)))
    assert await harness.batch_status(batch_id) is BatchStatus.COMPLETED
    assert (await harness.article(ids["https://a.com/1"])).attempts == 2
    assert (await harness.article(ids["https://b.com/2"])).attempts == 1


async def test_failures_are_logged_with_context(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    url = "https://c.com/paywall"
    batch_id, ids = await harness.batch([url])
    with caplog.at_level(logging.WARNING, logger="tech_edge.processing.processor"):
        await harness.run(harness.processor(FakeFetcher({url: [AccessDeniedError("HTTP 402")]})))
    message = next(r.getMessage() for r in caplog.records if "failed after" in r.getMessage())
    for part in (
        "[access_denied]",
        "HTTP 402",
        f"article={ids[url]}",
        f"batch={batch_id}",
        "attempt=1",
        f"url={url}",
    ):
        assert part in message, (part, message)
