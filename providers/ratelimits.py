"""Per-model rate-limit awareness.

Providers report how much quota is left in response headers (Groq/OpenAI
`x-ratelimit-*`, Anthropic `anthropic-ratelimit-*`, OpenRouter
`X-RateLimit-*`) and explain refusals in the error body (Gemini `RetryInfo`,
Groq "Please try again in 7.6s"). This module turns those into one snapshot
per model, kept in Redis when available, so the router can wait out a short
limit instead of failing and the UI can show what is left.
"""
import json
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_RETRY_IN_TEXT = re.compile(r"(?:try again|retry) in\s+((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)", re.IGNORECASE)
_SECRETISH = re.compile(r"\b(?:sk|pk|rk|gsk|AIza)[-_A-Za-z0-9]{12,}\b")
_ORG_ID = re.compile(r"\borg_[A-Za-z0-9]+\b")

_HEADER_NAMES = {
    "requests": {
        "limit": ("x-ratelimit-limit-requests", "anthropic-ratelimit-requests-limit", "x-ratelimit-limit"),
        "remaining": ("x-ratelimit-remaining-requests", "anthropic-ratelimit-requests-remaining", "x-ratelimit-remaining"),
        "reset": ("x-ratelimit-reset-requests", "anthropic-ratelimit-requests-reset", "x-ratelimit-reset"),
    },
    "tokens": {
        "limit": ("x-ratelimit-limit-tokens", "anthropic-ratelimit-tokens-limit"),
        "remaining": ("x-ratelimit-remaining-tokens", "anthropic-ratelimit-tokens-remaining"),
        "reset": ("x-ratelimit-reset-tokens", "anthropic-ratelimit-tokens-reset"),
    },
}


def parse_duration(value):
    """'1m2.5s' -> 62.5, '120ms' -> 0.12, '7' -> 7.0; None when unparseable."""
    if value is None:
        return None
    text = str(value).strip().lower()
    try:
        return max(float(text), 0.0)
    except ValueError:
        pass
    parts = _DURATION_PART.findall(text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None
    factor = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    return sum(float(number) * factor[unit] for number, unit in parts)


def _reset_in(value, now):
    """Seconds until a reset header value: duration, epoch (s or ms) or date."""
    if value is None:
        return None
    text = str(value).strip()
    seconds = parse_duration(text)
    if seconds is not None:
        if seconds > 1e11:  # epoch milliseconds (OpenRouter)
            return max(seconds / 1000 - now, 0.0)
        if seconds > 1e9:  # epoch seconds
            return max(seconds - now, 0.0)
        return seconds
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(when.timestamp() - now, 0.0)


def _int_header(value):
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return int(number) if math.isfinite(number) and number >= 0 else None


def parse_rate_limit_headers(headers, now=None):
    """Return {"requests": {...}, "tokens": {...}} with absolute reset times."""
    if not headers:
        return None
    now = time.time() if now is None else now
    lowered = {str(key).lower(): value for key, value in headers.items()}
    snapshot = {}
    for bucket, names in _HEADER_NAMES.items():
        limit = next((_int_header(lowered[n]) for n in names["limit"] if n in lowered), None)
        remaining = next((_int_header(lowered[n]) for n in names["remaining"] if n in lowered), None)
        reset = next((_reset_in(lowered[n], now) for n in names["reset"] if n in lowered), None)
        if limit is None and remaining is None:
            continue
        snapshot[bucket] = {
            "limit": limit,
            "remaining": remaining,
            "reset_at": now + reset if reset is not None else None,
        }
    return snapshot or None


def clean_provider_message(text, limit=280):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    text = _SECRETISH.sub("[redacted]", text)
    text = _ORG_ID.sub("your organization", text)
    return text[:limit].rstrip() + ("…" if len(text) > limit else "")


def describe_error_body(body):
    """Extract (message, retry_after_seconds, daily_quota) from an error body."""
    if not body:
        return None, None, False
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return clean_provider_message(body.decode("utf-8", "replace") if isinstance(body, bytes) else body), None, False
    if isinstance(data, list) and data:
        data = data[0]
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, str):
        error = {"message": error}
    if not isinstance(error, dict):
        error = data if isinstance(data, dict) else {}
    message = error.get("message") or ""
    raw = (error.get("metadata") or {}).get("raw") if isinstance(error.get("metadata"), dict) else None
    if raw and isinstance(raw, str):
        message = f"{message} ({raw})" if message else raw
    retry_after = None
    daily = False
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("retryDelay"):
            retry_after = parse_duration(detail["retryDelay"])
        for violation in detail.get("violations") or []:
            quota_id = str(violation.get("quotaId") or violation.get("quotaMetric") or "")
            if "perday" in quota_id.lower():
                daily = True
    match = _RETRY_IN_TEXT.search(message)
    if retry_after is None and match:
        retry_after = parse_duration(match.group(1).lower())
    lowered = message.lower()
    if any(marker in lowered for marker in ("per day", "requests per day", "(rpd)", "(tpd)", "daily", "free-models-per-day")):
        daily = True
    return clean_provider_message(message) or None, retry_after, daily


def estimate_tokens(messages, max_tokens=None):
    chars = 0
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    chars += len(block["text"])
                elif isinstance(block, dict):
                    chars += 1000  # images cost tokens too; rough
    return int(chars / 4) + 8 * len(messages or []) + int(max_tokens or 0)


class RateLimitTracker:
    """Latest known quota per registry model id (Redis hash + memory)."""

    HASH = "model-hub:limits"
    STALE_AFTER = 26 * 3600

    def __init__(self, app, redis_client=None):
        self.app = app
        self.local = {}
        self._redis = redis_client

    def _load(self, model_key):
        if self._redis is not None:
            try:
                raw = self._redis.hget(self.HASH, model_key)
                if raw:
                    return json.loads(raw)
                return None
            except Exception:
                self.app.logger.warning("Rate-limit tracker read failed")
        return self.local.get(model_key)

    def _store(self, model_key, snapshot):
        self.local[model_key] = snapshot
        if self._redis is not None:
            try:
                self._redis.hset(self.HASH, model_key, json.dumps(snapshot))
                self._redis.expire(self.HASH, self.STALE_AFTER)
            except Exception:
                self.app.logger.warning("Rate-limit tracker write failed")

    def get(self, model_key):
        snapshot = self._load(model_key)
        if not snapshot or time.time() - snapshot.get("updated_at", 0) > self.STALE_AFTER:
            return None
        return snapshot

    def all(self):
        items = {}
        if self._redis is not None:
            try:
                for key, raw in (self._redis.hgetall(self.HASH) or {}).items():
                    key = key.decode() if isinstance(key, bytes) else key
                    items[key] = json.loads(raw)
            except Exception:
                self.app.logger.warning("Rate-limit tracker read failed")
                items = dict(self.local)
        else:
            items = dict(self.local)
        cutoff = time.time() - self.STALE_AFTER
        return {key: value for key, value in items.items() if value.get("updated_at", 0) >= cutoff}

    def record_success(self, model_key, headers_snapshot):
        snapshot = self._load(model_key) or {}
        if headers_snapshot:
            snapshot.update(headers_snapshot)
        snapshot["cooldown_until"] = None
        snapshot["daily_exhausted"] = False
        snapshot["last_error"] = None
        snapshot["updated_at"] = time.time()
        self._store(model_key, snapshot)

    def record_failure(self, model_key, error):
        snapshot = self._load(model_key) or {}
        if getattr(error, "rate_limit", None):
            snapshot.update(error.rate_limit)
        now = time.time()
        if getattr(error, "rate_limited", False):
            retry = error.retry_after_seconds or (3600 if error.daily else 60)
            snapshot["cooldown_until"] = now + retry
            snapshot["daily_exhausted"] = bool(error.daily)
        snapshot["last_error"] = getattr(error, "detail", None) or str(error)
        snapshot["updated_at"] = now
        self._store(model_key, snapshot)

    @staticmethod
    def wait_needed(snapshot, estimated_tokens, now=None):
        """Seconds to wait before a request of this size is likely to pass."""
        if not snapshot:
            return 0.0
        now = time.time() if now is None else now
        waits = []
        cooldown = snapshot.get("cooldown_until")
        if cooldown and cooldown > now:
            waits.append(cooldown - now)
        requests = snapshot.get("requests") or {}
        if requests.get("remaining") == 0 and (requests.get("reset_at") or 0) > now:
            waits.append(requests["reset_at"] - now)
        tokens = snapshot.get("tokens") or {}
        remaining = tokens.get("remaining")
        limit = tokens.get("limit")
        if (
            remaining is not None
            and remaining < estimated_tokens
            and (limit is None or estimated_tokens <= limit)
            and (tokens.get("reset_at") or 0) > now
        ):
            waits.append(tokens["reset_at"] - now)
        return max(waits) if waits else 0.0

    @staticmethod
    def public_view(snapshot, now=None):
        """What the browser sees: remaining counts and seconds until reset."""
        now = time.time() if now is None else now
        view = {"updated_seconds_ago": round(now - snapshot.get("updated_at", now))}
        for bucket in ("requests", "tokens"):
            data = snapshot.get(bucket)
            if not data:
                continue
            reset_at = data.get("reset_at")
            reset_in = max(reset_at - now, 0) if reset_at else None
            remaining = data.get("remaining")
            if reset_at and reset_at <= now and data.get("limit") is not None:
                remaining = data["limit"]  # the window has rolled over since
            view[bucket] = {
                "limit": data.get("limit"),
                "remaining": remaining,
                "reset_in_seconds": math.ceil(reset_in) if reset_in else 0,
            }
        cooldown = snapshot.get("cooldown_until")
        view["cooldown_seconds"] = math.ceil(cooldown - now) if cooldown and cooldown > now else 0
        view["daily_exhausted"] = bool(snapshot.get("daily_exhausted")) and view["cooldown_seconds"] > 0
        view["last_error"] = snapshot.get("last_error") if view["cooldown_seconds"] else None
        return view
