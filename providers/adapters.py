from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math


class UnsupportedFormatError(ValueError):
    pass


class ProviderRequestError(RuntimeError):
    def __init__(
        self,
        message,
        status_code=None,
        retry_after_seconds=None,
        detail=None,
        rate_limit=None,
        daily=False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.detail = detail  # the provider's own (sanitised) explanation
        self.rate_limit = rate_limit  # parsed rate-limit headers, if any
        self.daily = daily  # a daily quota, not a per-minute one

    @property
    def rate_limited(self):
        return self.status_code == 429

    @property
    def too_large(self):
        return self.status_code == 413


ERROR_BODY_LIMIT = 16384


def provider_error_from_response(response):
    """Build a ProviderRequestError from a failed (>= 300) response and close it."""
    from .ratelimits import describe_error_body, parse_rate_limit_headers

    status = response.status_code
    body = b""
    if status >= 400:
        try:
            for chunk in response.iter_content(chunk_size=4096):
                body += chunk or b""
                if len(body) >= ERROR_BODY_LIMIT:
                    break
        except Exception:
            body = b""
    response.close()
    if 300 <= status < 400:
        return ProviderRequestError("Provider redirects are not supported", status)
    detail, body_retry, daily = describe_error_body(body[:ERROR_BODY_LIMIT])
    retry_after = parse_retry_after(response.headers)
    if retry_after is None and body_retry is not None:
        retry_after = min(max(math.ceil(body_retry), 1), 86400)
    if status == 413 and detail and "per minute" in detail.lower():
        # Groq: the prompt alone exceeds the model's tokens-per-minute cap.
        daily = False
    return ProviderRequestError(
        "Provider rate limit reached" if status == 429 else "Provider rejected the request",
        status,
        retry_after if status in {429, 503} else None,
        detail=detail,
        rate_limit=parse_rate_limit_headers(response.headers),
        daily=daily,
    )


def raise_for_provider_status(response):
    if response.status_code >= 300:
        raise provider_error_from_response(response)


def parse_retry_after(headers):
    value = headers.get("Retry-After")
    if not value:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return min(max(math.ceil(seconds), 1), 86400)


class ProviderAdapter(ABC):
    @abstractmethod
    def list_models(self):
        pass

    @abstractmethod
    def test_connection(self):
        pass

    @abstractmethod
    def chat_completion(self, messages, model_id=None, stream=False, max_tokens=None):
        pass

    @abstractmethod
    def stream_completion(self, messages, model_id=None):
        pass

    @abstractmethod
    def get_model_capabilities(self, model_id=None):
        pass

    @abstractmethod
    def get_usage_information(self):
        pass
