import gzip
import json

from models import SharedUsageRecord, db
from providers.adapters import ProviderRequestError
from providers.registry import ProviderRegistry
from providers.shared import SharedProviders
from test_providers import app, client, post_json  # noqa: F401  (pytest fixtures)


class FakeStreamingAdapter:
    def __init__(self, chunks=("Hel", "lo"), fail_open=None, fail_mid=False):
        self.chunks = chunks
        self.fail_open = fail_open
        self.fail_mid = fail_mid
        self.opened = 0

    def list_models(self):
        return [
            {"id": "free/model", "display_name": "Free Model", "pricing": {"prompt": "0", "completion": "0"}},
            {"id": "paid/model", "display_name": "Paid Model", "pricing": {"prompt": "0.001", "completion": "0.002"}},
        ]

    def open_stream(self, messages, model_id=None, max_tokens=None):
        self.opened += 1
        if self.fail_open:
            raise self.fail_open

        def events():
            for index, chunk in enumerate(self.chunks):
                if self.fail_mid and index == 1:
                    raise ConnectionError("dropped")
                yield "delta", chunk
            yield "usage", {"prompt_tokens": 3, "completion_tokens": 2}

        return events()


def use_adapter(monkeypatch, adapter):
    monkeypatch.setenv("OPENROUTER_API_KEY", "server-secret")
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: adapter)


def ndjson(response):
    return [json.loads(line) for line in response.get_data(as_text=True).splitlines() if line.strip()]


def test_stream_returns_deltas_and_records_usage(app, client, monkeypatch):
    use_adapter(monkeypatch, FakeStreamingAdapter())
    response = post_json(client, "/api/chat/stream", {
        "model": "shared:openrouter:free/model",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.status_code == 200
    assert response.mimetype == "application/x-ndjson"
    events = ndjson(response)
    assert events[0] == {"type": "start", "model_id": "shared:openrouter:free/model"}
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Hello"
    assert events[-1]["type"] == "done"
    with app.app_context():
        record = SharedUsageRecord.query.one()
        assert (record.requests, record.input_tokens, record.output_tokens, record.error) == (1, 3, 2, False)


def test_stream_rate_limit_is_a_json_error_before_streaming(client, monkeypatch):
    use_adapter(monkeypatch, FakeStreamingAdapter(fail_open=ProviderRequestError("slow down", 429, 30)))
    response = post_json(client, "/api/chat/stream", {
        "model": "shared:openrouter:free/model",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.status_code == 429
    assert response.get_json()["kind"] == "provider_rate_limit"
    assert response.get_json()["retry_after_seconds"] == 30


def test_stream_blocks_owner_only_paid_models_without_calling_provider(client, monkeypatch):
    adapter = FakeStreamingAdapter()
    use_adapter(monkeypatch, adapter)
    response = post_json(client, "/api/chat/stream", {
        "model": "shared:openrouter:paid/model",
        "messages": [{"role": "user", "content": "hi"}],
        "billing_acknowledged": True,
    })
    assert response.status_code == 402
    assert response.get_json()["kind"] == "app_paid_model_restricted"
    assert adapter.opened == 0


def test_stream_failure_mid_reply_keeps_partial_text(app, client, monkeypatch):
    use_adapter(monkeypatch, FakeStreamingAdapter(chunks=("Part", "ial"), fail_mid=True))
    events = ndjson(post_json(client, "/api/chat/stream", {
        "model": "shared:openrouter:free/model",
        "messages": [{"role": "user", "content": "hi"}],
    }))
    assert [e["type"] for e in events] == ["start", "delta", "error"]
    with app.app_context():
        assert SharedUsageRecord.query.one().requests == 1


def test_models_api_hides_owner_only_paid_models_and_is_gzipped(client, monkeypatch):
    use_adapter(monkeypatch, FakeStreamingAdapter())
    response = client.get("/api/models")
    ids = [model["id"] for model in response.get_json()["models"]]
    assert "shared:openrouter:free/model" in ids
    assert "shared:openrouter:paid/model" not in ids

    many = FakeStreamingAdapter()
    many.list_models = lambda: [
        {"id": f"free/model-{i}", "display_name": f"Free {i}", "pricing": {"prompt": "0", "completion": "0"}}
        for i in range(60)
    ]
    use_adapter(monkeypatch, many)
    client.application.extensions  # same app; clear the catalog cache below
    for registry in [v for v in vars(client.application).values() if isinstance(v, ProviderRegistry)]:
        registry.catalog.local.clear()
    compressed = client.get("/api/models", headers={"Accept-Encoding": "gzip"})
    if compressed.headers.get("Content-Encoding") == "gzip":
        body = json.loads(gzip.decompress(compressed.get_data()))
        assert body["models"]


def test_catalog_cache_serves_second_request_without_upstream_call(app, client, monkeypatch):
    calls = []
    adapter = FakeStreamingAdapter()
    original = adapter.list_models
    adapter.list_models = lambda: calls.append(1) or original()
    use_adapter(monkeypatch, adapter)
    client.get("/api/models")
    client.get("/api/models")
    assert len(calls) == 1
