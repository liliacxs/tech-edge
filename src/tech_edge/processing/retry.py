import asyncio
import logging
import random
from collections.abc import Awaitable, Callable

from tech_edge.processing.errors import ProcessingError, TransientFetchError

logger = logging.getLogger(__name__)

type Sleep = Callable[[float], Awaitable[None]]


def backoff_delay(attempt: int, *, base: float, cap: float) -> float:
    """Exponential backoff with full jitter for the given 1-based attempt number."""
    return random.uniform(0, min(cap, base * 2 ** (attempt - 1)))


async def retry_async[T](
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int,
    base_delay: float,
    max_delay: float,
    sleep: Sleep = asyncio.sleep,
    label: str = "operation",
) -> T:
    """Run ``operation``, retrying retryable ProcessingErrors up to ``max_attempts`` in total.

    Non-retryable errors, and the last error once attempts run out, are re-raised.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return await operation()
        except ProcessingError as exc:
            if not exc.retryable or attempt == max_attempts:
                raise
            delay = backoff_delay(attempt, base=base_delay, cap=max_delay)
            if isinstance(exc, TransientFetchError) and exc.retry_after is not None:
                delay = max(delay, min(exc.retry_after, max_delay))
            logger.info(
                "%s failed (attempt %d/%d): %s; retrying in %.2fs",
                label,
                attempt,
                max_attempts,
                exc,
                delay,
            )
            await sleep(delay)
    raise AssertionError("unreachable")
