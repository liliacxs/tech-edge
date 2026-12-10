import pytest

from tech_edge.processing.analyser import StdoutPreviewAnalyser
from tech_edge.processing.errors import AccessDeniedError, TransientFetchError
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.processing.fetcher import FetchedPage
from tech_edge.processing.processor import BatchProcessor, JobStatus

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


class RecordingAnalyser:
    def __init__(self) -> None:
        self.seen: list[ExtractedArticle] = []

    async def analyse(self, article: ExtractedArticle) -> None:
        self.seen.append(article)


async def no_sleep(_: float) -> None:
    return None


def make_processor(fetcher: FakeFetcher, analyser: RecordingAnalyser) -> BatchProcessor:
    return BatchProcessor(
        fetcher,  # type: ignore[arg-type]
        analyser,
        max_attempts=3,
        retry_base_delay=1,
        retry_max_delay=10,
        max_text_chars=5000,
        sleep=no_sleep,
    )


async def test_one_failure_does_not_stop_the_batch() -> None:
    fetcher = FakeFetcher(
        {
            "https://a.com/ok": [ARTICLE_HTML],
            "https://b.com/flaky": [TransientFetchError("503"), ARTICLE_HTML],
            "https://c.com/paywall": [AccessDeniedError("HTTP 402")],
            "https://d.com/down": [TransientFetchError("timeout")] * 3,
            "https://e.com/empty": [b"<html><body></body></html>"],
        }
    )
    analyser = RecordingAnalyser()
    outcomes = await make_processor(fetcher, analyser).process_batch("b1", list(fetcher.script))

    by_url = {o.url: o for o in outcomes}
    assert by_url["https://a.com/ok"].status is JobStatus.COMPLETED
    assert by_url["https://b.com/flaky"].status is JobStatus.COMPLETED
    assert by_url["https://c.com/paywall"].error_code == "access_denied"
    assert by_url["https://d.com/down"].error_code == "fetch_transient"
    assert by_url["https://e.com/empty"].error_code == "extraction_failed"
    assert fetcher.calls["https://b.com/flaky"] == 2
    assert fetcher.calls["https://c.com/paywall"] == 1
    assert fetcher.calls["https://d.com/down"] == 3
    assert len(analyser.seen) == 2


async def test_unexpected_errors_are_contained() -> None:
    fetcher = FakeFetcher(
        {"https://a.com/x": [RuntimeError("bug")], "https://b.com/y": [ARTICLE_HTML]}
    )
    outcomes = await make_processor(fetcher, RecordingAnalyser()).process_batch(
        "b2", list(fetcher.script)
    )
    assert [o.status for o in outcomes] == [JobStatus.FAILED, JobStatus.COMPLETED]
    assert outcomes[0].error_code == "internal_error"


async def test_stdout_analyser_prints_first_100_words(capsys: pytest.CaptureFixture[str]) -> None:
    text = " ".join(f"w{i}" for i in range(150))
    article = ExtractedArticle(
        url="https://a.com",
        title="T",
        text=text,
        canonical_url=None,
        published_date=None,
        truncated=False,
    )
    await StdoutPreviewAnalyser().analyse(article)
    out = capsys.readouterr().out
    assert "w99" in out and "w100" not in out
