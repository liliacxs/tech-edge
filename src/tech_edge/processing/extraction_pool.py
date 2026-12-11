"""Runs CPU-bound HTML extraction in parallel, off the event loop.

Parsing a large page takes hundreds of milliseconds of pure CPU. On a normal CPython
build the GIL stops threads from running that in parallel, so a process pool is used.
On a free-threaded build (python3.15t) threads run in parallel without the cost of
copying pages between processes, so a thread pool is used instead.
"""

import asyncio
import logging
import os
import sys
import warnings
from collections.abc import Callable
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import partial
from typing import Literal

from tech_edge.processing.errors import ExtractionError
from tech_edge.processing.extractor import ExtractedArticle, extract_article

logger = logging.getLogger(__name__)

type ExecutorKind = Literal["auto", "process", "thread"]
type ExtractFn = Callable[..., ExtractedArticle]

# Recycle worker processes now and then, so memory leaked by C parsers cannot pile up.
MAX_TASKS_PER_WORKER = 500


def gil_enabled() -> bool:
    is_enabled: Callable[[], bool] = getattr(sys, "_is_gil_enabled", lambda: True)
    return is_enabled()


def resolve_kind(kind: ExecutorKind) -> Literal["process", "thread"]:
    if kind == "auto":
        return "process" if gil_enabled() else "thread"
    return kind


def _init_worker() -> None:
    """Import the parser once per worker process rather than on the first page."""
    warnings.filterwarnings("ignore", message="SOCKS support")
    import trafilatura  # noqa: F401


def make_executor(kind: Literal["process", "thread"], workers: int) -> Executor:
    if kind == "thread":
        return ThreadPoolExecutor(max_workers=workers, thread_name_prefix="extract")
    return ProcessPoolExecutor(
        max_workers=workers, initializer=_init_worker, max_tasks_per_child=MAX_TASKS_PER_WORKER
    )


class ExtractionPool:
    """A bounded worker pool for extraction that survives crashed worker processes.

    A page that kills its worker (for example a parser segfault) breaks the whole
    process pool. The first job to notice replaces the pool, and each affected job is
    tried once more on the new pool. A page that crashes twice fails on its own.
    """

    def __init__(
        self,
        kind: ExecutorKind = "auto",
        workers: int | None = None,
        *,
        extract: ExtractFn = extract_article,
    ) -> None:
        self.kind = resolve_kind(kind)
        self.workers = workers or os.process_cpu_count() or 1
        self._extract = extract
        self._executor = make_executor(self.kind, self.workers)
        self._generation = 0

    async def extract(self, html: bytes, url: str, *, max_chars: int) -> ExtractedArticle:
        job = partial(self._extract, html, url, max_chars=max_chars)
        loop = asyncio.get_running_loop()
        for _ in range(2):
            executor, generation = self._executor, self._generation
            try:
                return await loop.run_in_executor(executor, job)
            except BrokenProcessPool:
                # No await between the check and the swap, so only one job rebuilds.
                if generation == self._generation:
                    logger.error("extraction worker crashed on %s; restarting the pool", url)
                    executor.shutdown(wait=False, cancel_futures=True)
                    self._executor = make_executor(self.kind, self.workers)
                    self._generation += 1
        raise ExtractionError("the extraction worker crashed on this page")

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
