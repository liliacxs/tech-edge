"""Errors raised while processing a single URL.

Each error carries a stable ``code`` for clients and a ``retryable`` flag that drives
the retry policy. Transient errors are retried; everything else fails the job at once.
"""


class ProcessingError(Exception):
    code = "processing_error"
    retryable = False


class TransientFetchError(ProcessingError):
    """Timeouts, connection failures, 429 and 5xx responses: worth another attempt."""

    code = "fetch_transient"
    retryable = True

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class FetchError(ProcessingError):
    """The page could not be fetched and retrying will not help."""

    code = "fetch_failed"


class AccessDeniedError(FetchError):
    """401, 402, 403 or 451: usually a login wall or paywall."""

    code = "access_denied"


class UnsupportedContentTypeError(FetchError):
    code = "unsupported_content_type"


class ResponseTooLargeError(FetchError):
    code = "response_too_large"


class ExtractionError(ProcessingError):
    """The page was fetched but no readable article could be extracted."""

    code = "extraction_failed"
