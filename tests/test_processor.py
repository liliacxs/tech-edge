import asyncio
from datetime import UTC, datetime

import pytest

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, ArticleStatus, Batch
from tech_edge.processing.errors import AccessDeniedError, AnalysisError, TransientFetchError
from tech_edge.processing.extraction_pool import ExtractionPool
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.processing.fetcher import FetchedPage
from tech_edge.processing.processor import BatchProcessor
from tech_edge.storage.memory import InMemoryRepository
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
    script: dict[str, list[Exception | bytes]],
    analyser: FakeAnalyser | None = None,
    *,
    max_concurrent_analyses: int = 4,
) -> tuple[BatchProcessor, InMemoryRepository, FakeFetcher, dict[str, str]]:
    repository = InMemoryRepository()
    now = datetime.now(UTC)
    articles = [
        Article(id=f"article_{i}", batch_id="batch_1", url=url, created_at=now)
        for i, url in enumerate(script)
    ]
    await repository.create_batch(
        Batch(id="batch_1", created_at=now, article_ids=[a.id for a in articles]), articles
    )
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
    return processor, repository, fetcher, {a.url: a.id for a in articles}


async def test_one_failure_does_not_stop_the_batch() -> None:
    processor, repository, fetcher, ids = await setup(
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

    progress = await repository.get_progress("batch_1")
    assert progress.status == "completed_with_errors"


async def test_content_is_kept_when_analysis_fails() -> None:
    processor, repository, _, ids = await setup(
        {"https://f.com/badllm": [ARTICLE_HTML]}, FakeAnalyser(fail_for={"https://f.com/badllm"})
    )
    article_id = ids["https://f.com/badllm"]
    await processor.process_article(article_id)
    assert article_id in await repository.get_contents([article_id])
    assert await repository.get_analyses([article_id]) == {}


async def test_retry_adds_an_attempt_to_the_same_record() -> None:
    processor, repository, _, ids = await setup(
        {"https://b.com/x": [AccessDeniedError("HTTP 403"), ARTICLE_HTML]}
    )
    article_id = ids["https://b.com/x"]
    assert await processor.process_article(article_id) is ArticleStatus.FAILED

    await repository.reset_for_retry(article_id)
    assert await processor.process_article(article_id) is ArticleStatus.COMPLETED

    article = await repository.get_article(article_id)
    assert article is not None
    assert [a.status for a in article.attempts] == [ArticleStatus.FAILED, ArticleStatus.COMPLETED]
    assert article.attempts[0].error is not None
    assert article.error is None


async def test_unexpected_errors_are_contained() -> None:
    processor, repository, _, ids = await setup(
        {"https://a.com/x": [RuntimeError("bug")], "https://b.com/y": [ARTICLE_HTML]}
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


async def test_analysis_concurrency_is_bounded() -> None:
    analyser = SlowAnalyser()
    script: dict[str, list[Exception | bytes]] = {
        f"https://site{i}.com/a": [ARTICLE_HTML] for i in range(8)
    }
    processor, repository, _, ids = await setup(script, analyser, max_concurrent_analyses=2)
    await processor.process_articles(list(ids.values()))
    assert analyser.peak == 2
    assert (await repository.get_progress("batch_1")).status == "completed"
