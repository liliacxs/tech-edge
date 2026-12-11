from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, JobError
from tech_edge.schemas import ArticleDetailOut, ArticleOut, ErrorOut


def error_out(error: JobError | None) -> ErrorOut | None:
    return ErrorOut(code=error.code, message=error.message) if error else None


def article_out(article: Article, analysis: ArticleAnalysis | None) -> ArticleOut:
    return ArticleOut(
        id=article.id,
        url=article.url,
        canonical_url=article.canonical_url,
        title=article.title,
        status=article.status,
        analysis=analysis,
        error=error_out(article.error),
        attempt_count=article.attempts,
    )


def article_detail_out(article: Article, analysis: ArticleAnalysis | None) -> ArticleDetailOut:
    return ArticleDetailOut(
        **article_out(article, analysis).model_dump(),
        batch_id=article.batch_id,
        created_at=article.created_at,
        updated_at=article.updated_at,
    )
