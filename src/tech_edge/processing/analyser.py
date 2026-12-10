from typing import Protocol

from tech_edge.processing.extractor import ExtractedArticle


class ArticleAnalyser(Protocol):
    """The LLM analysis interface. Implementations receive already-truncated text."""

    async def analyse(self, article: ExtractedArticle) -> None: ...


class StdoutPreviewAnalyser:
    """Placeholder until the LLM integration exists: prints a preview of each article."""

    def __init__(self, preview_words: int = 100) -> None:
        self._preview_words = preview_words

    async def analyse(self, article: ExtractedArticle) -> None:
        preview = " ".join(article.text.split()[: self._preview_words])
        print(
            f"\n=== {article.title or '(untitled)'}\n"
            f"url={article.url} canonical={article.canonical_url} "
            f"published={article.published_date} truncated={article.truncated}\n"
            f"{preview}\n",
            flush=True,
        )
