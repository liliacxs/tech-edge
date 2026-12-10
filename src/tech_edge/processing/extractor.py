from dataclasses import dataclass
from datetime import date

import trafilatura
from trafilatura.settings import Document

from tech_edge.processing.errors import ExtractionError

# Below this, the "article" is almost certainly a stub: an error page, a cookie wall or
# a paywall teaser rather than real content.
MIN_ARTICLE_CHARS = 200


@dataclass(frozen=True, slots=True)
class ExtractedArticle:
    url: str
    title: str | None
    text: str
    canonical_url: str | None
    published_date: date | None
    truncated: bool


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Cut text to at most ``max_chars``, preferring a word boundary near the end."""
    if len(text) <= max_chars:
        return text, False
    cut = text[:max_chars]
    boundary = max(cut.rfind(" "), cut.rfind("\n"))
    if boundary >= max_chars * 0.8:
        cut = cut[:boundary]
    return cut.rstrip(), True


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def extract_article(
    html: bytes, url: str, *, max_chars: int, min_chars: int = MIN_ARTICLE_CHARS
) -> ExtractedArticle:
    """Extract the main article from raw HTML. CPU-bound: call it from a worker thread."""
    if not html.strip():
        raise ExtractionError("empty response body")
    try:
        document = trafilatura.bare_extraction(
            html,
            url=url,
            with_metadata=True,
            include_comments=False,
            include_tables=False,
            include_images=False,
            include_links=False,
        )
    except Exception as exc:  # the parser can fail in many ways on malformed markup
        raise ExtractionError(f"could not parse HTML: {type(exc).__name__}") from exc

    if not isinstance(document, Document):
        raise ExtractionError("no readable article content found")
    full_text = (document.text or "").strip()
    if not full_text:
        raise ExtractionError("no readable article content found")
    if len(full_text) < min_chars:
        raise ExtractionError(
            f"only {len(full_text)} characters of text found; likely not an article"
        )

    text, truncated = truncate_text(full_text, max_chars)
    return ExtractedArticle(
        url=url,
        title=(document.title or "").strip() or None,
        text=text,
        # trafilatura reads <link rel="canonical"> or og:url and falls back to the given URL.
        canonical_url=document.url or None,
        published_date=_parse_date(document.date),
        truncated=truncated,
    )
