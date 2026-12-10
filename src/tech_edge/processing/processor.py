import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum

from tech_edge.processing.analyser import ArticleAnalyser
from tech_edge.processing.errors import ProcessingError
from tech_edge.processing.extractor import ExtractedArticle, extract_article
from tech_edge.processing.fetcher import Fetcher
from tech_edge.processing.retry import Sleep, retry_async

logger = logging.getLogger(__name__)


class JobStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class JobOutcome:
    url: str
    status: JobStatus
    article: ExtractedArticle | None = None
    error_code: str | None = None
    error_message: str | None = None


class BatchProcessor:
    """Runs batches in the background, one independent pipeline per URL.

    Pipeline per URL: fetch (with retries), extract, analyse. Persisting results is a
    later step. Tasks live in this process, so a restart loses in-flight work until a
    database-backed job queue replaces this runner.
    """

    def __init__(
        self,
        fetcher: Fetcher,
        analyser: ArticleAnalyser,
        *,
        max_attempts: int,
        retry_base_delay: float,
        retry_max_delay: float,
        max_text_chars: int,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._fetcher = fetcher
        self._analyser = analyser
        self._max_attempts = max_attempts
        self._retry_base_delay = retry_base_delay
        self._retry_max_delay = retry_max_delay
        self._max_text_chars = max_text_chars
        self._sleep = sleep
        self._tasks: set[asyncio.Task[list[JobOutcome]]] = set()

    def submit(self, batch_id: str, urls: list[str]) -> None:
        """Start processing a batch without waiting for it."""
        task = asyncio.create_task(self.process_batch(batch_id, urls), name=f"batch:{batch_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def process_batch(self, batch_id: str, urls: list[str]) -> list[JobOutcome]:
        # process_url never raises a normal exception, so one URL cannot cancel the rest.
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(self.process_url(batch_id, url)) for url in urls]
        outcomes = [task.result() for task in tasks]
        failed = sum(outcome.status is JobStatus.FAILED for outcome in outcomes)
        logger.info(
            "batch %s finished: %d completed, %d failed",
            batch_id,
            len(outcomes) - failed,
            failed,
        )
        return outcomes

    async def process_url(self, batch_id: str, url: str) -> JobOutcome:
        try:
            page = await retry_async(
                lambda: self._fetcher.fetch(url),
                max_attempts=self._max_attempts,
                base_delay=self._retry_base_delay,
                max_delay=self._retry_max_delay,
                sleep=self._sleep,
                label=f"fetch {url}",
            )
            article = await asyncio.to_thread(
                extract_article, page.content, page.final_url, max_chars=self._max_text_chars
            )
            await self._analyser.analyse(article)
        except ProcessingError as exc:
            logger.warning("batch %s: %s failed [%s]: %s", batch_id, url, exc.code, exc)
            return JobOutcome(
                url=url, status=JobStatus.FAILED, error_code=exc.code, error_message=str(exc)
            )
        except Exception as exc:  # last-resort guard: a bug in one job must not sink the batch
            logger.exception("batch %s: unexpected error processing %s", batch_id, url)
            return JobOutcome(
                url=url,
                status=JobStatus.FAILED,
                error_code="internal_error",
                error_message=type(exc).__name__,
            )
        # TODO: persist the analysis and mark the job completed in the database.
        return JobOutcome(url=url, status=JobStatus.COMPLETED, article=article)

    async def aclose(self, grace_seconds: float) -> None:
        """Wait up to ``grace_seconds`` for running batches, then cancel the rest."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
