import asyncio
import logging
from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from tech_edge.analysis.base import ArticleAnalyser
from tech_edge.domain import ArticleStatus, JobError
from tech_edge.processing.errors import ProcessingError
from tech_edge.processing.extraction_pool import ExtractionPool
from tech_edge.processing.fetcher import FetchedPage
from tech_edge.processing.retry import Sleep, retry_async
from tech_edge.storage.repository import Repository

logger = logging.getLogger(__name__)


class PageFetcher(Protocol):
    async def fetch(self, url: str) -> FetchedPage: ...


class BatchProcessor:
    """Runs articles through the pipeline in the background, each one independently.

    Pipeline per article: fetch (with retries), extract, save content, analyse, save
    analysis. Each stage has its own concurrency limit: fetching is bounded inside the
    fetcher, extraction by the worker pool's size, and analysis by a semaphore so an
    LLM provider's rate limits are respected. Work runs as tasks in this process;
    after a restart, ``resume_unfinished`` picks up whatever the database still has
    as pending or processing.
    """

    def __init__(
        self,
        fetcher: PageFetcher,
        analyser: ArticleAnalyser,
        repository: Repository,
        extraction: ExtractionPool,
        *,
        max_concurrent_analyses: int,
        max_attempts: int,
        retry_base_delay: float,
        retry_max_delay: float,
        max_text_chars: int,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._analyser = analyser
        self._repository = repository
        self._extraction = extraction
        self._analysis_slots = asyncio.Semaphore(max_concurrent_analyses)
        self._max_attempts = max_attempts
        self._retry_base_delay = retry_base_delay
        self._retry_max_delay = retry_max_delay
        self._max_text_chars = max_text_chars
        self._sleep = sleep
        self._tasks: set[asyncio.Task[None]] = set()

    def submit(self, article_ids: Sequence[UUID]) -> None:
        """Start processing articles without waiting for them."""
        task = asyncio.create_task(self.process_articles(list(article_ids)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def resume_unfinished(self) -> int:
        """Requeue articles left pending or processing by a previous run."""
        article_ids = await self._repository.list_unfinished_article_ids()
        if article_ids:
            self.submit(article_ids)
        return len(article_ids)

    async def process_articles(self, article_ids: list[UUID]) -> None:
        # process_article never raises a normal exception, so one article cannot
        # cancel the others.
        async with asyncio.TaskGroup() as group:
            for article_id in article_ids:
                group.create_task(self.process_article(article_id))

    async def process_article(self, article_id: UUID) -> ArticleStatus:
        try:
            article = await self._repository.start_attempt(article_id)
            page = await retry_async(
                lambda: self._fetcher.fetch(article.url),
                max_attempts=self._max_attempts,
                base_delay=self._retry_base_delay,
                max_delay=self._retry_max_delay,
                sleep=self._sleep,
                label=f"fetch {article.url}",
            )
            content = await self._extraction.extract(
                page.content, page.final_url, max_chars=self._max_text_chars
            )
            await self._repository.save_content(article_id, content)
            async with self._analysis_slots:
                analysis = await self._analyser.analyse(content)
            await self._repository.complete(article_id, analysis)
            return ArticleStatus.COMPLETED
        except ProcessingError as exc:
            logger.warning("article %s failed [%s]: %s", article_id, exc.code, exc)
            error = JobError(code=exc.code, message=str(exc))
        except Exception as exc:  # last-resort guard: a bug in one job must not sink the rest
            logger.exception("unexpected error processing article %s", article_id)
            error = JobError(code="internal_error", message=type(exc).__name__)
        try:
            await self._repository.fail(article_id, error)
        except Exception:
            logger.exception("could not record failure for article %s", article_id)
        return ArticleStatus.FAILED

    async def aclose(self, grace_seconds: float) -> None:
        """Wait up to ``grace_seconds`` for running work, then cancel the rest."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
