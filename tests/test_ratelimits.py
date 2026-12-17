import time

import pytest
import requests

from providers.adapters import ProviderRequestError, provider_error_from_response
from providers.openai import OpenAICompatibleAdapter, strip_reasoning
from providers.ratelimits import (
    RateLimitTracker,
    describe_error_body,
    parse_duration,
    parse_rate_limit_headers,
)
from providers.registry import ProviderRegistry
from providers.security import SafeSession
from providers.shared import SharedProviders
from test_providers import app, client, post_json  # noqa: F401  (pytest fixtures)

MODEL = "shared:openrouter:free/model"


class FakeAdapter:
    """Returns queued results/errors from chat_completion, recording budgets."""

    def __init__(self, *outcomes, limits=None):
        self.outcomes = list(outcomes)
        self.budgets = []
        self.last_rate_limit = limits

    def list_models(self):
        return [{"id": "free/model", "display_name": "Free", "pricing": {"prompt": "0", "completion": "0"}}]

    def chat_completion(self, messages, model_id=None, max_tokens=None):
        self.budgets.append(max_tokens)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(ProviderRegistry, "_sleep", lambda self, seconds: slept.append(seconds))
    return slept


def use(monkeypatch, adapter):
    monkeypatch.setenv("OPENROUTER_API_KEY", "server-secret")
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: adapter)


def chat(client, max_tokens=None):
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
    if max_tokens:
        body["max_tokens"] = max_tokens
    return post_json(client, "/api/chat", body)


def test_parses_groq_style_headers_and_durations():
    now = 1_800_000_000.0
    snapshot = parse_rate_limit_headers({
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-requests": "998",
        "x-ratelimit-reset-requests": "2m59.56s",
        "x-ratelimit-limit-tokens": "6000",
        "x-ratelimit-remaining-tokens": "5400",
        "x-ratelimit-reset-tokens": "120ms",
    }, now)
    assert snapshot["requests"] == {"limit": 1000, "remaining": 998, "reset_at": pytest.approx(now + 179.56)}
    assert snapshot["tokens"]["remaining"] == 5400
    assert snapshot["tokens"]["reset_at"] == pytest.approx(now + 0.12)
    assert parse_duration("1h2m") == 3720
    assert parse_duration("soon") is None
    # OpenRouter reports the reset as epoch milliseconds.
    openrouter = parse_rate_limit_headers({"X-RateLimit-Limit": "20", "X-RateLimit-Remaining": "0",
                                           "X-RateLimit-Reset": str(int((now + 30) * 1000))}, now)
    assert openrouter["requests"]["remaining"] == 0
    assert openrouter["requests"]["reset_at"] == pytest.approx(now + 30)


def test_error_bodies_give_reason_retry_and_daily_flag():
    gemini = b'''[{"error": {"code": 429, "message": "You exceeded your current quota.",
      "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                   "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
                  {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}}]'''
    message, retry, daily = describe_error_body(gemini)
    assert (message, retry, daily) == ("You exceeded your current quota.", 37, True)
    groq = (b'{"error": {"message": "Rate limit reached for model `llama-3.1-8b-instant` in organization '
            b'`org_01abc` on tokens per minute (TPM): Limit 6000, Used 5800. Please try again in 7.66s."}}')
    message, retry, daily = describe_error_body(groq)
    assert retry == pytest.approx(7.66)
    assert not daily
    assert "org_01abc" not in message and "Limit 6000" in message
    message, _, _ = describe_error_body(b'{"error": {"message": "bad key sk-abcdefghijklmnopqrstuv"}}')
    assert "sk-abc" not in message


class FakeResponse:
    def __init__(self, status, body=b"", headers=None):
        self.status_code = status
        self.body = body
        self.headers = headers or {}

    def iter_content(self, chunk_size=4096):
        yield self.body

    def close(self):
        pass


def test_provider_error_from_response_uses_body_retry_hint():
    error = provider_error_from_response(FakeResponse(
        429, b'{"error": {"message": "Please try again in 2.5s."}}', {"x-ratelimit-remaining-tokens": "0"},
    ))
    assert error.rate_limited and error.retry_after_seconds == 3
    assert error.detail == "Please try again in 2.5s."
    assert error.rate_limit["tokens"]["remaining"] == 0


def test_short_rate_limit_is_waited_out_and_retried(client, monkeypatch, no_sleep):
    adapter = FakeAdapter(ProviderRequestError("slow", 429, 4, detail="Please try again in 4s."),
                          {"content": "Hello", "usage": {}})
    use(monkeypatch, adapter)
    response = chat(client)
    assert response.status_code == 200
    assert response.get_json()["content"] == "Hello"
    assert no_sleep == [4]


def test_long_rate_limit_fails_fast_and_then_skips_the_provider(client, monkeypatch, no_sleep):
    adapter = FakeAdapter(ProviderRequestError("slow", 429, 600, detail="Requests per day exceeded", daily=True))
    use(monkeypatch, adapter)
    first = chat(client)
    assert first.status_code == 429
    data = first.get_json()
    assert data["kind"] == "provider_rate_limit"
    assert "daily quota" in data["error"] and "Requests per day exceeded" in data["error"]
    # The next request is refused locally, without spending another provider call.
    second = chat(client)
    assert second.status_code == 429
    assert "resets in about" in second.get_json()["error"]
    assert adapter.outcomes == [] and len(adapter.budgets) == 1
    assert no_sleep == []


def test_empty_reply_from_thinking_model_is_retried_with_more_room(client, monkeypatch, no_sleep):
    adapter = FakeAdapter({"content": "", "usage": {"completion_tokens": 32}},
                          {"content": "ENDORSE", "usage": {"completion_tokens": 40}})
    use(monkeypatch, adapter)
    response = chat(client, max_tokens=32)
    assert response.status_code == 200
    assert response.get_json()["content"] == "ENDORSE"
    assert adapter.budgets == [32, 1056]


def test_request_too_large_is_explained(client, monkeypatch, no_sleep):
    adapter = FakeAdapter(ProviderRequestError(
        "rejected", 413, detail="Request too large for model on tokens per minute (TPM): Limit 6000, Requested 9000",
    ))
    use(monkeypatch, adapter)
    response = chat(client)
    assert response.status_code == 413
    data = response.get_json()
    assert data["kind"] == "provider_request_too_large"
    assert "Limit 6000" in data["error"]


def test_limits_api_reports_remaining_quota(client, monkeypatch, no_sleep):
    now = time.time()
    adapter = FakeAdapter({"content": "ok", "usage": {}}, limits={
        "requests": {"limit": 1000, "remaining": 990, "reset_at": now + 60},
        "tokens": {"limit": 6000, "remaining": 5000, "reset_at": now + 5},
    })
    use(monkeypatch, adapter)
    assert chat(client).status_code == 200
    limits = client.get("/api/limits").get_json()["models"][MODEL]
    assert limits["requests"]["remaining"] == 990
    assert limits["tokens"] == {"limit": 6000, "remaining": 5000, "reset_in_seconds": 5}
    assert limits["cooldown_seconds"] == 0


def test_wait_needed_covers_tokens_requests_and_cooldowns():
    now = 100.0
    assert RateLimitTracker.wait_needed(None, 50, now) == 0
    assert RateLimitTracker.wait_needed({"cooldown_until": now + 9}, 0, now) == 9
    assert RateLimitTracker.wait_needed({"requests": {"remaining": 0, "reset_at": now + 30}}, 0, now) == 30
    tokens = {"tokens": {"limit": 6000, "remaining": 100, "reset_at": now + 4}}
    assert RateLimitTracker.wait_needed(tokens, 500, now) == 4
    assert RateLimitTracker.wait_needed(tokens, 50, now) == 0
    # Bigger than the whole window: waiting would not help.
    assert RateLimitTracker.wait_needed(tokens, 9000, now) == 0


def test_reasoning_hints_and_think_blocks():
    assert OpenAICompatibleAdapter.reasoning_hint("models/gemini-2.5-flash", 32) == "none"
    assert OpenAICompatibleAdapter.reasoning_hint("openai/gpt-oss-120b", 240) == "low"
    assert OpenAICompatibleAdapter.reasoning_hint("llama-3.3-70b-versatile", 240) is None
    assert OpenAICompatibleAdapter.reasoning_hint("models/gemini-2.5-flash", None) is None
    assert strip_reasoning("<think>hmm</think>\nAnswer") == "Answer"
    assert strip_reasoning("<think>never finished") == ""
    assert strip_reasoning("plain") == "plain"


def test_slow_replies_get_a_long_read_timeout(app, monkeypatch):
    captured = {}

    def fake_request(self, method, url, **kwargs):
        captured.update(kwargs)
        raise requests.Timeout()

    monkeypatch.setattr(requests.Session, "request", fake_request)
    with pytest.raises(requests.Timeout):
        SafeSession(app).post("https://example.com/v1/chat/completions")
    connect, read = captured["timeout"]
    assert connect == 10 and read >= 60


def test_timeout_is_reported_as_slow_provider(client, monkeypatch, no_sleep):
    use(monkeypatch, FakeAdapter(requests.ReadTimeout()))
    response = chat(client)
    assert response.status_code == 502
    assert "did not answer in time" in response.get_json()["error"]
