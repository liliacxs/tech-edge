from tech_edge.analysis.models import ArticleAnalysis
from tech_edge.domain import Article, JobError
from tech_edge.processing.extractor import ExtractedArticle
from tech_edge.schemas import ArticleDetailOut, ArticleOut, AttemptOut, ErrorOut


def error_out(error: JobError | None) -> ErrorOut | None:
    return ErrorOut(code=error.code, message=error.message) if error else None


def article_out(
    article: Article, content: ExtractedArticle | None, analysis: ArticleAnalysis | None
) -> ArticleOut:
    return ArticleOut(
        id=article.id,
        url=article.url,
        title=content.title if content else None,
        status=article.status,
        analysis=analysis,
        error=error_out(article.error),
        attempt_count=len(article.attempts),
    )


def article_detail_out(
    article: Article, content: ExtractedArticle | None, analysis: ArticleAnalysis | None
) -> ArticleDetailOut:
    return ArticleDetailOut(
        **article_out(article, content, analysis).model_dump(),
        batch_id=article.batch_id,
        attempts=[
            AttemptOut(
                number=attempt.number,
                status=attempt.status,
                started_at=attempt.started_at,
                finished_at=attempt.finished_at,
                error=error_out(attempt.error),
            )
            for attempt in article.attempts
        ],
    )
