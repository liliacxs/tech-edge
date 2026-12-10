import pytest

from tech_edge.processing.errors import FetchError, TransientFetchError
from tech_edge.processing.retry import retry_async

pytestmark = pytest.mark.anyio


class Recorder:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


def failing_then(results: list[Exception | str]):  # type: ignore[no-untyped-def]
    calls = iter(results)

    async def operation() -> str:
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return result

    return operation


async def test_retries_transient_errors_then_succeeds() -> None:
    recorder = Recorder()
    op = failing_then([TransientFetchError("503"), TransientFetchError("503"), "ok"])
    result = await retry_async(op, max_attempts=3, base_delay=1, max_delay=10, sleep=recorder.sleep)
    assert result == "ok"
    assert len(recorder.sleeps) == 2
    assert recorder.sleeps[0] <= 1 and recorder.sleeps[1] <= 2


async def test_gives_up_after_max_attempts() -> None:
    recorder = Recorder()
    op = failing_then(
        [TransientFetchError("a"), TransientFetchError("b"), TransientFetchError("c")]
    )
    with pytest.raises(TransientFetchError, match="c"):
        await retry_async(op, max_attempts=3, base_delay=1, max_delay=10, sleep=recorder.sleep)
    assert len(recorder.sleeps) == 2


async def test_does_not_retry_permanent_errors() -> None:
    recorder = Recorder()
    op = failing_then([FetchError("HTTP 404"), "unused"])
    with pytest.raises(FetchError):
        await retry_async(op, max_attempts=3, base_delay=1, max_delay=10, sleep=recorder.sleep)
    assert recorder.sleeps == []


async def test_honours_retry_after_up_to_max_delay() -> None:
    recorder = Recorder()
    op = failing_then([TransientFetchError("429", retry_after=60), "ok"])
    await retry_async(op, max_attempts=3, base_delay=0, max_delay=5, sleep=recorder.sleep)
    assert recorder.sleeps == [5]
