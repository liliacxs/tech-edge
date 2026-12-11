from datetime import date

from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.processing.extractor import ExtractedArticle

VALID_ANALYSIS = {
    "summary": "Nvidia unveiled a faster AI chip.",
    "category": "AI & Machine Learning",
    "sentiment": "positive",
    "companies": ["Nvidia"],
    "technologies": ["Semiconductors"],
    "key_takeaways": ["AI hardware keeps getting faster."],
}


def make_analysis(**overrides: object) -> ArticleAnalysis:
    return ArticleAnalysis.model_validate(VALID_ANALYSIS | overrides)


def make_content(text: str = "Some article text.", title: str = "Title") -> ExtractedArticle:
    return ExtractedArticle(
        url="https://example.com/a",
        title=title,
        text=text,
        canonical_url="https://example.com/a",
        published_date=date(2026, 12, 1),
        truncated=False,
    )
