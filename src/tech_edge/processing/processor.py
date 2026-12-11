import asyncio
import logging
import time
from contextlib import suppress
from typing import Protocol
from uuid import UUID

from tech_edge.analysis.base import ArticleAnalyser
from tech_edge.domain import ArticleStatus, Claim, JobError
from tech_edge.processing.errors import ArticleTimeoutError, ProcessingError
from tech_edge.processing.extraction_pool import ExtractionPool
from tech_edge.processing.fetcher import FetchedPage
from tech_edge.processing.retry import Sleep, retry_async
from tech_edge.storage.repository import LeaseLostError, Repository

logger = logging.getLogger(__name__)


class PageFetcher(Protocol):
    async def fetch(self, url: str) -> FetchedPage: ...


def describe(claim: Claim) -> str:
    """Identifies one attempt at one article in logs, so a failure can be traced."""
    article = claim.article
    return (
        f"article={article.id} batch={article.batch_id} "
        f"attempt={article.attempts} url={article.url}"
    )


class BatchProcessor:
    """A queue worker: claims articles from storage and runs each through the pipeline.

    Pipeline per article: fetch (with retries), extract, save content, analyse, save
    analysis. Articles are independent: one failing never affects another.

    Work lives in the database, not in this process. The worker claims up to
    ``max_in_flight`` articles at a time on leases it keeps extending while it works.
    If the process dies, its leases expire and any worker, here or in another
    process, picks the articles up again. On a clean shutdown, unfinished articles are
    handed back at once. Each stage also has its own concurrency limit: fetching
    inside the fetcher, extraction by the worker pool's size, and analysis by a
    semaphore so an LLM provider's rate limits are respected.
    """

    def __init__(
        self,
        fetcher: PageFetcher,
        analyser: ArticleAnalyser,
        repository: Repository,
        extraction: ExtractionPool,
        *,
        max_in_flight: int,
        lease_seconds: float,
        poll_interval: float,
        article_timeout: float,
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
        self._max_in_flight = max_in_flight
        self._lease_seconds = lease_seconds
        self._poll_interval = poll_interval
        self._article_timeout = article_timeout
        self._analysis_slots = asyncio.Semaphore(max_concurrent_analyses)
        self._max_attempts = max_attempts
        self._retry_base_delay = retry_base_delay
        self._retry_max_delay = retry_max_delay
        self._max_text_chars = max_text_chars
        self._sleep = sleep

        self._held: dict[UUID, tuple[Claim, asyncio.Task[None]]] = {}
        self._interrupted: list[Claim] = []
        self._wake = asyncio.Event()
        self._idle = asyncio.Event()
        self._closing = False
        self._runner: asyncio.Task[None] | None = None
        self._heartbeat: asyncio.Task[None] | None = None

    # --- lifecycle ------------------------------------------------------------------

    def start(self) -> None:
        if self._runner is None:
            self._runner = asyncio.create_task(self._run(), name="queue-runner")
            self._heartbeat = asyncio.create_task(self._keep_leases(), name="lease-heartbeat")

    def wake(self) -> None:
        """New work may be waiting: claim now rather than at the next poll."""
        self._wake.set()

    async def wait_idle(self) -> None:
        """Wait until nothing is claimable and nothing is in flight. For tests and tools."""
        assert self._runner is not None, "start() the processor first"
        self._idle.clear()
        self.wake()
        await self._idle.wait()

    async def aclose(self, grace_seconds: float) -> None:
        """Stop claiming, give running articles ``grace_seconds`` to finish, then cancel
        the rest and hand them back to the queue."""
        self._closing = True
        self.wake()
        if self._runner is not None:
            await asyncio.gather(self._runner, return_exceptions=True)
        tasks = [task for _, task in self._held.values()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=grace_seconds)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            await asyncio.gather(self._heartbeat, return_exceptions=True)
        for claim in self._interrupted:
            try:
                await self._repository.release(claim)
            except Exception:
                logger.exception("could not release %s", describe(claim))
        if self._interrupted:
            logger.info("handed %d unfinished articles back to the queue", len(self._interrupted))

    # --- queue ----------------------------------------------------------------------

    async def _run(self) -> None:
        while not self._closing:
            self._wake.clear()
            free = self._max_in_flight - len(self._held)
            claims: list[Claim] = []
            if free > 0:
                try:
                    claims = await self._repository.claim(free, self._lease_seconds)
                except Exception:
                    logger.exception("claiming work failed; trying again shortly")
            for claim in claims:
                if self._closing:
                    self._interrupted.append(claim)
                else:
                    self._spawn(claim)
            if not claims and not self._held and not self._wake.is_set():
                self._idle.set()
            with suppress(TimeoutError):
                async with asyncio.timeout(self._poll_interval):
                    await self._wake.wait()

    def _spawn(self, claim: Claim) -> None:
        task = asyncio.create_task(self._work(claim), name=f"article-{claim.article.id}")
        self._held[claim.article.id] = (claim, task)

        def finished(_: asyncio.Task[None]) -> None:
            self._held.pop(claim.article.id, None)
            self.wake()  # a slot is free

        task.add_done_callback(finished)

    async def _work(self, claim: Claim) -> None:
        try:
            await self.process_article(claim)
        except asyncio.CancelledError:
            if self._closing:
                self._interrupted.append(claim)
            raise

    async def _keep_leases(self) -> None:
        """Extend held leases well before they expire; stop work whose lease was lost."""
        while True:
            await asyncio.sleep(self._lease_seconds / 3)
            held = [claim for claim, _ in self._held.values()]
            if not held:
                continue
            try:
                still_held = await self._repository.extend_leases(held, self._lease_seconds)
            except Exception:
                logger.exception("could not extend leases; trying again shortly")
                continue
            for claim in held:
                entry = self._held.get(claim.article.id)
                if claim.article.id not in still_held and entry is not None and entry[0] is claim:
                    logger.warning("lease lost, stopping work: %s", describe(claim))
                    entry[1].cancel()

    # --- pipeline -------------------------------------------------------------------

    async def process_article(self, claim: Claim) -> ArticleStatus | None:
        """Run one claimed article to completion or failure.

        Returns its final status, or None if the lease was lost and the result dropped.
        """
        article = claim.article
        context = describe(claim)
        started = time.monotonic()
        logger.debug("processing %s", context)
        deadline = asyncio.timeout(self._article_timeout)
        try:
            async with deadline:
                page = await retry_async(
                    lambda: self._fetcher.fetch(article.url),
                    max_attempts=self._max_attempts,
                    base_delay=self._retry_base_delay,
                    max_delay=self._retry_max_delay,
                    sleep=self._sleep,
                    label=f"fetch for {context}",
                )
                content = await self._extraction.extract(
                    page.content, page.final_url, max_chars=self._max_text_chars
                )
                await self._repository.save_content(claim, content)
                async with self._analysis_slots:
                    analysis = await self._analyser.analyse(content)
                await self._repository.complete(claim, analysis)
            logger.info("completed in %.1fs: %s", time.monotonic() - started, context)
            return ArticleStatus.COMPLETED
        except LeaseLostError:
            logger.warning("lease lost to another worker, result dropped: %s", context)
            return None
        except ProcessingError as exc:
            error = JobError(code=exc.code, message=str(exc))
        except TimeoutError:
            if deadline.expired():
                timeout = ArticleTimeoutError(f"gave up after {self._article_timeout:g}s")
                error = JobError(code=timeout.code, message=str(timeout))
            else:  # a timeout that escaped some stage's own handling: a bug
                logger.exception("unexpected timeout: %s", context)
                error = JobError(code="internal_error", message="TimeoutError")
        except Exception as exc:  # last-resort guard: a bug in one job must not sink the rest
            logger.exception("unexpected error: %s", context)
            error = JobError(code="internal_error", message=type(exc).__name__)
        logger.warning(
            "failed after %.1fs [%s] %s: %s",
            time.monotonic() - started,
            error.code,
            error.message,
            context,
        )
        try:
            await self._repository.fail(claim, error)
        except LeaseLostError:
            logger.warning("lease lost before the failure was recorded: %s", context)
            return None
        except Exception:
            logger.exception("could not record the failure: %s", context)
        return ArticleStatus.FAILED
