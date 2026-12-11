from typing import Protocol

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.processing.extractor import ExtractedArticle


class ArticleAnalyser(Protocol):
    """Turns extracted article content into a validated analysis.

    The mock and every LLM-backed analyser implement this, so the pipeline never
    knows which one it is using. Raise ProcessingError subclasses on failure.
    """

    async def analyse(self, article: ExtractedArticle) -> ArticleAnalysis: ...
