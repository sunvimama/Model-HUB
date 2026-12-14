from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math


class UnsupportedFormatError(ValueError):
    pass


class ProviderRequestError(RuntimeError):
    def __init__(self, message, status_code=None, retry_after_seconds=None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds

    @property
    def rate_limited(self):
        return self.status_code == 429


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
