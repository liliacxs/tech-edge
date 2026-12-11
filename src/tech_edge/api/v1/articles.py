from fastapi import APIRouter, HTTPException, status

from tech_edge.api.deps import ProcessorDep, RepositoryDep
from tech_edge.api.ids import IdPath, parse_id
from tech_edge.api.mappers import article_detail_out
from tech_edge.schemas import ArticleDetailOut
from tech_edge.storage.repository import ArticleNotRetryableError, NotFoundError

router = APIRouter(prefix="/articles", tags=["articles"])


@router.post(
    "/{article_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Article not found"},
        status.HTTP_409_CONFLICT: {"description": "Article is not in a failed state"},
    },
)
async def retry_article(
    article_id: IdPath, repository: RepositoryDep, processor: ProcessorDep
) -> ArticleDetailOut:
    """Requeue one failed article. The same record is reused and its attempt count kept."""
    parsed = parse_id(article_id)
    if parsed is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Article not found")
    try:
        article = await repository.reset_for_retry(parsed)
    except NotFoundError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Article not found") from None
    except ArticleNotRetryableError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    processor.submit([article.id])
    return article_detail_out(article, None)
