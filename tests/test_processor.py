import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, ArticleStatus, BatchStatus, new_batch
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


class FakeFetcher:
    """Serves scripted results per URL: each fetch pops the next one."""

    def __init__(self, script: dict[str, list[Exception | bytes]]) -> None:
        self.script = script
        self.calls: dict[str, int] = {}

    async def fetch(self, url: str) -> FetchedPage:
        self.calls[url] = self.calls.get(url, 0) + 1
        result = self.script[url].pop(0)
        if isinstance(result, Exception):
            raise result
        return FetchedPage(requested_url=url, final_url=url, content=result)


class FakeAnalyser:
    def __init__(self, fail_for: set[str] | None = None) -> None:
        self.seen: list[ExtractedArticle] = []
        self.fail_for = fail_for or set()

    async def analyse(self, article: ExtractedArticle) -> ArticleAnalysis:
        self.seen.append(article)
        if article.url in self.fail_for:
            raise AnalysisError("response did not match the schema")
        return make_analysis()


async def no_sleep(_: float) -> None:
    return None


async def setup(
    repository: Repository,
    script: dict[str, list[Exception | bytes]],
    analyser: FakeAnalyser | None = None,
    *,
    max_concurrent_analyses: int = 4,
) -> tuple[BatchProcessor, FakeFetcher, dict[str, UUID], UUID]:
    batch, articles = new_batch(list(script), datetime.now(UTC))
    await repository.create_batch(batch, articles)
    fetcher = FakeFetcher(script)
    processor = BatchProcessor(
        fetcher,
        analyser or FakeAnalyser(),
        repository,
        ExtractionPool("thread", 2),
        max_concurrent_analyses=max_concurrent_analyses,
        max_attempts=3,
        retry_base_delay=1,
        retry_max_delay=10,
        max_text_chars=5000,
        sleep=no_sleep,
    )
    return processor, fetcher, {a.url: a.id for a in articles}, batch.id


async def test_one_failure_does_not_stop_the_batch(repository: Repository) -> None:
    processor, fetcher, ids, batch_id = await setup(
        repository,
        {
            "https://a.com/ok": [ARTICLE_HTML],
            "https://b.com/flaky": [TransientFetchError("503"), ARTICLE_HTML],
            "https://c.com/paywall": [AccessDeniedError("HTTP 402")],
            "https://d.com/down": [TransientFetchError("timeout")] * 3,
            "https://e.com/empty": [b"<html><body></body></html>"],
            "https://f.com/badllm": [ARTICLE_HTML],
        },
        FakeAnalyser(fail_for={"https://f.com/badllm"}),
    )
    await processor.process_articles(list(ids.values()))

    async def article(url: str) -> Article:
        found = await repository.get_article(ids[url])
        assert found is not None
        return found

    assert (await article("https://a.com/ok")).status is ArticleStatus.COMPLETED
    assert (await article("https://b.com/flaky")).status is ArticleStatus.COMPLETED
    expected_errors = {
        "https://c.com/paywall": "access_denied",
        "https://d.com/down": "fetch_transient",
        "https://e.com/empty": "extraction_failed",
        "https://f.com/badllm": "analysis_failed",
    }
    for url, code in expected_errors.items():
        failed = await article(url)
        assert failed.status is ArticleStatus.FAILED
        assert failed.error is not None and failed.error.code == code
    assert fetcher.calls["https://b.com/flaky"] == 2
    assert fetcher.calls["https://c.com/paywall"] == 1
    assert fetcher.calls["https://d.com/down"] == 3

    batch = await repository.get_batch(batch_id)
    assert batch is not None
    assert batch.status is BatchStatus.COMPLETED_WITH_ERRORS
    assert batch.completed_at is not None


async def test_content_is_kept_when_analysis_fails(repository: Repository) -> None:
    processor, _, ids, _ = await setup(
        repository,
        {"https://f.com/badllm": [ARTICLE_HTML]},
        FakeAnalyser(fail_for={"https://f.com/badllm"}),
    )
    article_id = ids["https://f.com/badllm"]
    await processor.process_article(article_id)
    article = await repository.get_article(article_id)
    assert article is not None and article.title == "Story"
    text = await repository.get_extracted_text(article_id)
    assert text is not None and text.startswith("Plenty of readable words")
    assert await repository.get_analyses([article_id]) == {}


async def test_retry_adds_an_attempt_to_the_same_record(repository: Repository) -> None:
    processor, _, ids, _ = await setup(
        repository, {"https://b.com/x": [AccessDeniedError("HTTP 403"), ARTICLE_HTML]}
    )
    article_id = ids["https://b.com/x"]
    assert await processor.process_article(article_id) is ArticleStatus.FAILED

    await repository.reset_for_retry(article_id)
    assert await processor.process_article(article_id) is ArticleStatus.COMPLETED

    article = await repository.get_article(article_id)
    assert article is not None
    assert article.attempts == 2
    assert article.status is ArticleStatus.COMPLETED
    assert article.error is None


async def test_unexpected_errors_are_contained(repository: Repository) -> None:
    processor, _, ids, _ = await setup(
        repository, {"https://a.com/x": [RuntimeError("bug")], "https://b.com/y": [ARTICLE_HTML]}
    )
    await processor.process_articles(list(ids.values()))
    broken = await repository.get_article(ids["https://a.com/x"])
    assert broken is not None and broken.error is not None
    assert broken.error.code == "internal_error"
    healthy = await repository.get_article(ids["https://b.com/y"])
    assert healthy is not None and healthy.status is ArticleStatus.COMPLETED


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


async def test_analysis_concurrency_is_bounded(repository: Repository) -> None:
    analyser = SlowAnalyser()
    script: dict[str, list[Exception | bytes]] = {
        f"https://site{i}.com/a": [ARTICLE_HTML] for i in range(8)
    }
    processor, _, ids, batch_id = await setup(
        repository, script, analyser, max_concurrent_analyses=2
    )
    await processor.process_articles(list(ids.values()))
    assert analyser.peak == 2
    batch = await repository.get_batch(batch_id)
    assert batch is not None and batch.status is BatchStatus.COMPLETED


async def test_resume_requeues_unfinished_articles(repository: Repository) -> None:
    processor, _, ids, batch_id = await setup(
        repository, {"https://a.com/1": [ARTICLE_HTML], "https://b.com/2": [ARTICLE_HTML]}
    )
    # As if the server stopped mid-article: one left processing, one never started.
    await repository.start_attempt(ids["https://a.com/1"])

    assert await processor.resume_unfinished() == 2
    await processor.aclose(grace_seconds=5)

    batch = await repository.get_batch(batch_id)
    assert batch is not None and batch.status is BatchStatus.COMPLETED
    resumed = await repository.get_article(ids["https://a.com/1"])
    assert resumed is not None and resumed.attempts == 2
