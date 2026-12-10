from datetime import date

import pytest

from tech_edge.processing.errors import ExtractionError
from tech_edge.processing.extractor import extract_article, truncate_text

BODY = "Researchers announced a new battery chemistry this week. " * 20
PAGE = f"""<!doctype html><html><head>
<title>Battery breakthrough | Example News</title>
<link rel="canonical" href="https://example.com/battery">
<meta property="article:published_time" content="2026-11-02T10:00:00Z">
</head><body>
<nav><a href="/">Home</a> <a href="/about">About us</a> <a href="/subscribe">Subscribe</a></nav>
<div class="ad">Buy cheap widgets now</div>
<article><h1>Battery breakthrough</h1><p>{BODY}</p></article>
<footer>Copyright Example News. Privacy policy.</footer>
</body></html>""".encode()


def test_extracts_main_content_and_metadata() -> None:
    article = extract_article(PAGE, "https://example.com/battery?utm_source=x", max_chars=10_000)
    assert article.title is not None and "Battery breakthrough" in article.title
    assert "new battery chemistry" in article.text
    assert "Buy cheap widgets" not in article.text
    assert "Privacy policy" not in article.text
    assert article.canonical_url == "https://example.com/battery"
    assert article.published_date == date(2026, 11, 2)
    assert not article.truncated


def test_truncates_long_text() -> None:
    article = extract_article(PAGE, "https://example.com/battery", max_chars=200)
    assert len(article.text) <= 200
    assert article.truncated


@pytest.mark.parametrize(
    "html",
    [b"", b"   ", b"<html><body><nav>Home</nav></body></html>", b"\x00\xff\xfe garbage <<<>>>"],
)
def test_unextractable_pages_raise(html: bytes) -> None:
    with pytest.raises(ExtractionError):
        extract_article(html, "https://example.com/x", max_chars=1000)


def test_truncate_prefers_word_boundary() -> None:
    text, truncated = truncate_text("aaaa bbbb cccc dddd eeee", 22)
    assert (text, truncated) == ("aaaa bbbb cccc dddd", True)
    assert truncate_text("short", 15) == ("short", False)
