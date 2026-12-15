import re

import pytest

from app import create_app
from models import CustomProvider, SharedUsageRecord, User, db
from providers.adapters import ProviderRequestError, parse_retry_after
from providers.anthropic import AnthropicCompatibleAdapter
from providers.gemini import GeminiCompatibleAdapter
from providers.registry import ProviderRegistry
from providers.shared import PROVIDER_SPECS, SharedProviders
from providers.store import ProviderStore


TEST_KEY = "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw="


@pytest.fixture
def app(tmp_path, monkeypatch):
    for spec in PROVIDER_SPECS.values():
        monkeypatch.delenv(spec["key_env"], raising=False)
        monkeypatch.delenv(spec["billing_env"], raising=False)
    application = create_app({
        "TESTING": True,
        "CREDENTIAL_MASTER_KEY": TEST_KEY,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'test.db'}",
        "SHARED_DAILY_REQUEST_LIMIT": 100,
        "APP_OWNER_EMAIL": "",
    })
    return application


@pytest.fixture
def client(app):
    test_client = app.test_client()
    register(test_client, "one@example.test")
    return test_client


def csrf(client):
    with client.session_transaction() as session:
        return session["csrf_token"]


def register(client, email):
    page = client.get("/register")
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)).group(1)
    return client.post("/register", data={
        "email": email,
        "password": "correct horse battery",
        "csrf_token": token,
    }, follow_redirects=True)


def mark_email_verified(app, email):
    with app.app_context():
        user = User.query.filter(db.func.lower(User.email) == email.lower()).one()
        user.email_verified = True
        db.session.commit()


def post_json(client, path, payload):
    return client.post(
        path,
        json=payload,
        headers={"X-CSRF-Token": csrf(client)},
    )


def provider_payload(**overrides):
    data = {
        "name": "Test Provider",
        "base_url": "https://api.openai.com/v1",
        "api_key": "sk-secret-value",
        "api_format": "openai",
        "billing_status": "free",
        "billing_acknowledged": True,
        "models": [],
    }
    data.update(overrides)
    return data


def test_application_loads_without_custom_or_shared_providers(client):
    response = client.get("/api/models")
    assert response.status_code == 200
    assert response.get_json()["models"] == []


def test_api_requires_login(app):
    response = app.test_client().get("/api/providers")
    assert response.status_code == 401


def test_production_mode_rejects_non_persistent_sqlite_database(tmp_path):
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        create_app({
            "APP_ENV": "production",
            "SECRET_KEY": "x" * 64,
            "CREDENTIAL_MASTER_KEY": TEST_KEY,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'production.db'}",
        })


def test_login_logout_and_protected_pages(client):
    assert client.get("/").status_code == 200
    logout_response = client.post(
        "/logout",
        data={"csrf_token": csrf(client)},
        follow_redirects=True,
    )
    assert logout_response.status_code == 200
    assert client.get("/api/providers").status_code == 401

    login_page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.get_data(as_text=True)).group(1)
    login_response = client.post("/login", data={
        "email": "one@example.test",
        "password": "correct horse battery",
        "csrf_token": token,
    }, follow_redirects=True)
    assert login_response.status_code == 200
    assert client.get("/api/providers").status_code == 200


def test_create_provider_encrypts_key_and_never_returns_it(client, app):
    response = post_json(client, "/api/providers", provider_payload(
        custom_headers={"X-Private-Auth": "header-secret-value"},
    ))
    assert response.status_code == 201
    data = response.get_json()
    assert "sk-secret-value" not in response.get_data(as_text=True)
    assert "header-secret-value" not in response.get_data(as_text=True)
    assert data["api_key_masked"] == "********"

    with app.app_context():
        provider = db.session.get(CustomProvider, data["id"])
        assert provider.encrypted_api_key != "sk-secret-value"
        assert "header-secret-value" not in str(provider.custom_headers)
        assert "__encrypted_custom_headers__" in provider.custom_headers

    detail = client.get("/api/providers").get_json()[0]
    assert "api_key" not in detail


def test_users_cannot_access_each_others_providers(client, app):
    created = post_json(client, "/api/providers", provider_payload()).get_json()
    other = app.test_client()
    register(other, "two@example.test")
    assert other.get("/api/providers").get_json() == []
    deleted = other.delete(
        f"/api/providers/{created['id']}",
        headers={"X-CSRF-Token": csrf(other)},
    )
    assert deleted.status_code == 404


def test_unknown_pricing_can_be_saved_but_not_enabled_without_acknowledgement(client):
    response = post_json(
        client,
        "/api/providers",
        provider_payload(
            billing_status="unknown",
            billing_acknowledged=False,
            models=[{"id": "test-model", "display_name": "Test Model"}],
        ),
    )
    assert response.status_code == 201
    data = response.get_json()
    assert data["enabled"] is False
    refused = client.post(
        f"/api/providers/{data['id']}/enable",
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert refused.status_code == 400
    assert "acknowledgement" in refused.get_json()["error"]

    enabled = client.post(
        f"/api/providers/{data['id']}/enable",
        json={"billing_acknowledged": True},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert enabled.status_code == 200
    assert enabled.get_json()["enabled"] is True


def test_delete_provider_removes_record(client):
    created = post_json(client, "/api/providers", provider_payload()).get_json()
    response = client.delete(
        f"/api/providers/{created['id']}",
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 200
    assert client.get("/api/providers").get_json() == []


@pytest.mark.parametrize("url", [
    "http://example.com/v1",
    "https://127.0.0.1/v1",
    "https://localhost/v1",
])
def test_ssrf_urls_are_blocked(client, url):
    response = post_json(client, "/api/providers", provider_payload(base_url=url))
    assert response.status_code == 400


def test_unsupported_format_is_rejected(client):
    response = post_json(client, "/api/providers", provider_payload(api_format="custom"))
    assert response.status_code == 400
    assert "Unsupported" in response.get_json()["error"]


def test_csrf_required_for_mutations(client):
    response = client.post("/api/providers", json=provider_payload())
    assert response.status_code == 400
    assert response.get_json()["error"] == "Invalid or missing CSRF token"


def test_shared_provider_models_and_chat_use_server_key(app, client, monkeypatch):
    class FakeAdapter:
        def list_models(self):
            return [{"id": "test/model", "display_name": "Test Model", "pricing": {"prompt": "0", "completion": "0"}}]

        def chat_completion(self, messages, model_id=None):
            return {"content": "Shared answer", "usage": {"prompt_tokens": 2, "completion_tokens": 3}}

    monkeypatch.setenv("GROQ_API_KEY", "server-secret")
    monkeypatch.setenv("GROQ_BILLING_STATUS", "free")
    from providers.shared import SharedProviders
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter())

    response = client.get("/api/models")
    assert response.status_code == 200
    result = response.get_json()
    model = next(item for item in result["models"] if item["id"] == "shared:groq:test/model")
    assert model["billing_status"] == "free"
    assert "server-secret" not in response.get_data(as_text=True)

    chat_response = post_json(client, "/api/chat", {
        "model": model["id"],
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert chat_response.status_code == 200
    assert chat_response.get_json()["content"] == "Shared answer"

    with app.app_context():
        from models import SharedUsageRecord
        usage = SharedUsageRecord.query.filter_by(user_id=User.query.filter_by(email="one@example.test").first().id).one()
        assert usage.requests == 1
        assert usage.input_tokens == 2
        assert usage.output_tokens == 3


def test_personal_provider_rate_limit_has_distinct_error_kind(client, monkeypatch):
    class FakeAdapter:
        def chat_completion(self, messages, model_id=None):
            raise ProviderRequestError("rate limit", 429, retry_after_seconds=42)

    created = post_json(client, "/api/providers", provider_payload(
        models=[{"id": "test/model", "display_name": "Test Model"}],
    )).get_json()
    enabled = client.post(
        f"/api/providers/{created['id']}/enable",
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert enabled.status_code == 200
    monkeypatch.setattr(ProviderStore, "_adapter", lambda self, provider: FakeAdapter())

    response = post_json(client, "/api/chat", {
        "model": f"custom:{created['id']}:test/model",
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert response.status_code == 429
    assert response.get_json()["kind"] == "personal_provider_rate_limit"
    assert response.get_json()["retry_after_seconds"] == 42


def test_chat_forwards_bounded_output_token_limit(client, monkeypatch):
    observed = {}

    class FakeAdapter:
        def list_models(self):
            return [{"id": "test/model", "display_name": "Test Model"}]

        def chat_completion(self, messages, model_id=None, max_tokens=None):
            observed["max_tokens"] = max_tokens
            return {"content": "Short answer", "usage": {}}

    monkeypatch.setenv("GROQ_API_KEY", "server-secret")
    monkeypatch.setenv("GROQ_BILLING_STATUS", "free")
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter())
    valid = post_json(client, "/api/chat", {
        "model": "shared:groq:test/model",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 96,
    })
    assert valid.status_code == 200
    assert observed["max_tokens"] == 96

    invalid = post_json(client, "/api/chat", {
        "model": "shared:groq:test/model",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 2049,
    })
    assert invalid.status_code == 400


def test_anthropic_and_gemini_adapters_convert_image_content_blocks():
    content = [
        {"type": "text", "text": "Describe this image"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
    ]
    anthropic = AnthropicCompatibleAdapter._anthropic_content(content)
    assert anthropic[0] == {"type": "text", "text": "Describe this image"}
    assert anthropic[1]["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": "aGVsbG8=",
    }

    gemini = GeminiCompatibleAdapter._gemini_parts(content)
    assert gemini == [
        {"text": "Describe this image"},
        {"inlineData": {"mimeType": "image/png", "data": "aGVsbG8="}},
    ]


def test_retry_after_parses_seconds_and_ignores_invalid_values():
    assert parse_retry_after({"Retry-After": "17.2"}) == 18
    assert parse_retry_after({"Retry-After": "not-a-delay"}) is None


def test_model_pricing_overrides_provider_wide_free_label(app, monkeypatch):
    monkeypatch.setenv("GROQ_BILLING_STATUS", "free")
    shared = SharedProviders(app)

    assert shared.billing_status("groq", {
        "pricing": {"prompt": "0", "completion": "0"},
    }) == "free"
    assert shared.billing_status("groq", {
        "pricing": {"prompt": "0.000001", "completion": "0"},
    }) == "paid"


def test_free_router_does_not_use_paid_or_unknown_models(app, client, monkeypatch):
    class FakeAdapter:
        def list_models(self):
            return [{"id": "test/model", "display_name": "Test Model"}]

        def chat_completion(self, messages, model_id=None):
            raise AssertionError("unknown-priced models must not be auto-routed")

    monkeypatch.setenv("GROQ_API_KEY", "server-secret")
    monkeypatch.delenv("GROQ_BILLING_STATUS", raising=False)
    from providers.shared import SharedProviders
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter())
    result = client.get("/api/models").get_json()
    assert not any(item["id"] == "auto:free" for item in result["models"])


def test_paid_or_unknown_shared_models_require_request_confirmation(client, monkeypatch):
    class FakeAdapter:
        def list_models(self):
            return [{"id": "test/model", "display_name": "Test Model"}]

        def chat_completion(self, messages, model_id=None):
            return {"content": "Confirmed answer", "usage": {}}

    monkeypatch.setenv("GROQ_API_KEY", "server-secret")
    monkeypatch.setenv("GROQ_BILLING_STATUS", "unknown")
    client.application.config["APP_OWNER_EMAIL"] = "one@example.test"
    mark_email_verified(client.application, "one@example.test")
    from providers.shared import SharedProviders
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter())
    model_id = "shared:groq:test/model"
    payload = {"model": model_id, "messages": [{"role": "user", "content": "hello"}]}

    refused = post_json(client, "/api/chat", payload)
    assert refused.status_code == 402
    assert refused.get_json()["kind"] == "billing_confirmation_required"

    accepted = post_json(client, "/api/chat", {**payload, "billing_acknowledged": True})
    assert accepted.status_code == 200
    assert accepted.get_json()["content"] == "Confirmed answer"


@pytest.mark.parametrize("billing_status", ["paid", "unknown"])
def test_non_owner_cannot_use_app_shared_paid_or_unknown_models(
    app, client, monkeypatch, billing_status,
):
    class FakeAdapter:
        def list_models(self):
            return [{"id": "test/model", "display_name": "Test Model"}]

        def chat_completion(self, messages, model_id=None):
            raise AssertionError("restricted shared model must not be called")

    app.config["APP_OWNER_EMAIL"] = "owner@example.test"
    monkeypatch.setenv("GROQ_API_KEY", "server-secret")
    monkeypatch.setenv("GROQ_BILLING_STATUS", billing_status)
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter())
    response = post_json(client, "/api/chat", {
        "model": "shared:groq:test/model",
        "messages": [{"role": "user", "content": "hello"}],
        "billing_acknowledged": True,
    })
    assert response.status_code == 402
    assert response.get_json()["kind"] == "app_paid_model_restricted"
    assert response.get_json()["redirect_url"] == "/payment-required"


def test_app_owner_can_use_shared_paid_models_and_payment_page_has_no_checkout(
    app, client, monkeypatch,
):
    class FakeAdapter:
        def list_models(self):
            return [{"id": "test/model", "display_name": "Test Model"}]

        def chat_completion(self, messages, model_id=None):
            return {"content": "Owner answer", "usage": {}}

    app.config["APP_OWNER_EMAIL"] = "ONE@example.test"
    mark_email_verified(app, "one@example.test")
    monkeypatch.setenv("GROQ_API_KEY", "server-secret")
    monkeypatch.setenv("GROQ_BILLING_STATUS", "paid")
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter())
    response = post_json(client, "/api/chat", {
        "model": "shared:groq:test/model",
        "messages": [{"role": "user", "content": "hello"}],
        "billing_acknowledged": True,
    })
    assert response.status_code == 200
    assert response.get_json()["content"] == "Owner answer"

    page = client.get("/payment-required")
    assert page.status_code == 200
    assert b"PAYMENTS NOT ENABLED" in page.data
    assert b"No payment is being requested or collected" in page.data


def test_user_owned_paid_custom_models_remain_usable(app, client, monkeypatch):
    class FakeAdapter:
        def chat_completion(self, messages, model_id=None):
            return {"content": "Personal paid answer", "usage": {}}

    created = post_json(client, "/api/providers", provider_payload(
        billing_status="paid",
        models=[{"id": "personal/model", "display_name": "Personal Model"}],
    )).get_json()
    enabled = post_json(client, f"/api/providers/{created['id']}/enable", {
        "billing_acknowledged": True,
    })
    assert enabled.status_code == 200
    monkeypatch.setattr(ProviderStore, "_adapter", lambda self, provider: FakeAdapter())
    response = post_json(client, "/api/chat", {
        "model": f"custom:{created['id']}:personal/model",
        "messages": [{"role": "user", "content": "hello"}],
        "billing_acknowledged": True,
    })
    assert response.status_code == 200
    assert response.get_json()["content"] == "Personal paid answer"


def test_automatic_free_router_skips_rate_limited_provider(client, monkeypatch):
    class FakeAdapter:
        def __init__(self, provider_id):
            self.provider_id = provider_id

        def list_models(self):
            return [
                {"id": f"{self.provider_id}-model", "display_name": "Test Model"},
                {"id": f"{self.provider_id}-backup", "display_name": "Backup"},
            ]

        def chat_completion(self, messages, model_id=None):
            if self.provider_id == "groq":
                raise ProviderRequestError("rate limit", 429)
            return {"content": "OpenRouter answer", "usage": {}}

    for provider in ("GROQ", "OPENROUTER"):
        monkeypatch.setenv(f"{provider}_API_KEY", "server-secret")
        monkeypatch.setenv(f"{provider}_BILLING_STATUS", "free")
    from providers.shared import SharedProviders
    monkeypatch.setattr(SharedProviders, "adapter", lambda self, provider_id: FakeAdapter(provider_id))
    result = post_json(client, "/api/chat", {
        "model": "auto:free",
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert result.status_code == 200
    assert result.get_json()["content"] == "OpenRouter answer"


def test_usage_summary_shows_remaining_request_caps_and_reported_tokens(app, client):
    with app.app_context():
        app.config["SHARED_DAILY_REQUEST_LIMIT"] = 3
        app.config["SHARED_GLOBAL_DAILY_REQUEST_LIMIT"] = 5
        user = User.query.filter_by(email="one@example.test").one()
        db.session.add_all([
            SharedUsageRecord(
                user_id=user.id,
                provider_id="groq",
                model_id="model-a",
                requests=3,
                input_tokens=80,
                output_tokens=20,
            ),
            SharedUsageRecord(
                user_id=user.id,
                provider_id="groq",
                model_id="model-a",
                requests=0,
                error=True,
                rate_limited=True,
            ),
        ])
        db.session.commit()

    usage = client.get("/api/usage")
    assert usage.status_code == 200
    data = usage.get_json()
    assert data["shared"]["limits"]["account"] == {
        "used": 3,
        "limit": 3,
        "remaining": 0,
    }
    assert data["shared"]["limits"]["site"] == {
        "used": 3,
        "limit": 5,
        "remaining": 2,
    }
    assert data["shared"]["last_24_hours"]["total_tokens"] == 100
    assert data["shared"]["limits"]["tokens"]["remaining"] is None
    assert data["personal"]["requests"] == 0
