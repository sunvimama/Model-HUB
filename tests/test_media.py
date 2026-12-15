import json
import re

import pytest

from app import create_app
from models import MediaCredential, MediaUsageRecord, SharedUsageRecord, User, db
from providers.media import MODEL_DEFINITIONS


TEST_KEY = "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw="
CLOUDFLARE_ACCOUNT_ID = "a" * 32


@pytest.fixture
def app(tmp_path, monkeypatch):
    for name in (
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_BILLING_STATUS",
        "GEMINI_API_KEY",
        "GEMINI_IMAGE_BILLING_STATUS",
        "GEMINI_VIDEO_BILLING_STATUS",
        "BIGMODEL_API_KEY",
        "BIGMODEL_BILLING_STATUS",
    ):
        monkeypatch.delenv(name, raising=False)
    return create_app({
        "TESTING": True,
        "CREDENTIAL_MASTER_KEY": TEST_KEY,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'media-test.db'}",
        "MEDIA_MAX_RESPONSE_BYTES": 1024,
        "APP_OWNER_EMAIL": "",
    })


@pytest.fixture
def client(app):
    test_client = app.test_client()
    register(test_client, "media-one@example.test")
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
    return client.post(path, json=payload, headers={"X-CSRF-Token": csrf(client)})


def add_credential(client, provider_id, **overrides):
    data = {
        "provider_id": provider_id,
        "label": "Personal media key",
        "api_key": "personal-media-secret",
        "billing_status": "unknown",
    }
    if provider_id == "cloudflare":
        data["account_id"] = CLOUDFLARE_ACCOUNT_ID
    data.update(overrides)
    return post_json(client, "/api/media/credentials", data)


class FakeResponse:
    def __init__(self, value, status_code=200, content_type="application/json"):
        self.status_code = status_code
        self.body = json.dumps(value).encode("utf-8")
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(self.body)),
        }

    def iter_content(self, chunk_size):
        for start in range(0, len(self.body), chunk_size):
            yield self.body[start:start + chunk_size]


class FakeSession:
    def __init__(self, post_response=None, get_response=None):
        self.post_response = post_response
        self.get_response = get_response
        self.post_call = None
        self.get_call = None

    def post(self, url, **kwargs):
        self.post_call = (url, kwargs)
        return self.post_response

    def get(self, url, **kwargs):
        self.get_call = (url, kwargs)
        return self.get_response


def test_personal_media_key_is_encrypted_and_user_scoped(app, client):
    response = add_credential(
        client,
        "cloudflare",
        api_key="personal-media-secret",
        billing_status="paid",
    )
    assert response.status_code == 201
    assert "personal-media-secret" not in response.get_data(as_text=True)
    assert response.get_json()["api_key_masked"] == "********"

    with app.app_context():
        credential = db.session.get(MediaCredential, response.get_json()["id"])
        assert credential.encrypted_api_key != "personal-media-secret"
        assert "personal-media-secret" not in credential.encrypted_api_key
        owner_id = credential.user_id

    owner_models = client.get("/api/media/models").get_json()["models"]
    assert any(model["source"] == "personal" for model in owner_models)

    other = app.test_client()
    register(other, "media-two@example.test")
    assert other.get("/api/media/models").get_json()["models"] == []
    with app.app_context():
        assert db.session.get(User, owner_id) is not None


def test_paid_or_unknown_media_models_require_confirmation_and_track_usage(app, client, monkeypatch):
    add_credential(client, "cloudflare")
    model = next(
        item for item in client.get("/api/media/models").get_json()["models"]
        if item["source"] == "personal"
    )
    from providers.media import MediaService
    monkeypatch.setattr(MediaService, "_generate_cloudflare_image", lambda self, key, config, prompt: {
        "status": "completed",
        "media_type": "image",
        "mime_type": "image/jpeg",
        "data": "aW1hZ2U=",
    })

    payload = {"model": model["id"], "prompt": "A test image"}
    refused = post_json(client, "/api/media/generate", payload)
    assert refused.status_code == 402
    assert refused.get_json()["kind"] == "billing_confirmation_required"
    malformed_confirmation = post_json(client, "/api/media/generate", {
        **payload,
        "billing_acknowledged": "false",
    })
    assert malformed_confirmation.status_code == 402

    accepted = post_json(client, "/api/media/generate", {**payload, "billing_acknowledged": True})
    assert accepted.status_code == 200
    assert accepted.get_json()["data"] == "aW1hZ2U="
    with app.app_context():
        row = MediaUsageRecord.query.filter_by(provider_id="cloudflare").one()
        assert row.requests == 1
        assert row.user_id == User.query.filter_by(email="media-one@example.test").one().id


@pytest.mark.parametrize("billing_status", ["paid", "unknown"])
def test_non_owner_cannot_generate_with_app_shared_paid_media_models(
    app, client, monkeypatch, billing_status,
):
    from providers.media import MediaService

    app.config["APP_OWNER_EMAIL"] = "owner@example.test"
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "server-side-cloudflare-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", CLOUDFLARE_ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_BILLING_STATUS", billing_status)
    calls = []
    monkeypatch.setattr(MediaService, "_generate_cloudflare_image", lambda self, key, config, prompt: (
        calls.append(prompt) or {
            "status": "completed",
            "media_type": "image",
            "mime_type": "image/jpeg",
            "data": "aW1hZ2U=",
        }
    ))
    model = next(
        item for item in client.get("/api/media/models").get_json()["models"]
        if item["source"] == "shared" and item["provider_id"] == "cloudflare"
    )
    payload = {
        "model": model["id"],
        "prompt": "A test image",
        "billing_acknowledged": True,
    }

    blocked = post_json(client, "/api/media/generate", payload)
    assert blocked.status_code == 402
    assert blocked.get_json()["kind"] == "app_paid_model_restricted"
    assert blocked.get_json()["redirect_url"] == "/payment-required"
    assert calls == []

    app.config["APP_OWNER_EMAIL"] = "MEDIA-ONE@example.test"
    unverified_owner = post_json(client, "/api/media/generate", payload)
    assert unverified_owner.status_code == 402
    assert calls == []
    mark_email_verified(app, "media-one@example.test")
    owner_result = post_json(client, "/api/media/generate", payload)
    assert owner_result.status_code == 200
    assert calls == ["A test image"]


def test_shared_cloudflare_adapter_uses_fixed_endpoint_and_server_key(client, monkeypatch):
    import providers.media as media_module

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "server-side-cloudflare-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", CLOUDFLARE_ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_BILLING_STATUS", "free")
    fake_session = FakeSession(FakeResponse({"result": {"image": "aW1hZ2U="}}))
    monkeypatch.setattr(media_module, "SafeSession", lambda app: fake_session)
    model_id = (
        "shared:cloudflare:image:"
        + MODEL_DEFINITIONS["cloudflare"][0]["model_id"]
    )

    response = post_json(client, "/api/media/generate", {
        "model": model_id,
        "prompt": "A lighthouse at dusk",
        "billing_acknowledged": False,
    })
    assert response.status_code == 200
    assert "server-side-cloudflare-key" not in response.get_data(as_text=True)
    url, options = fake_session.post_call
    assert url.endswith(f"/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/run/{MODEL_DEFINITIONS['cloudflare'][0]['model_id']}")
    assert options["headers"]["Authorization"] == "Bearer server-side-cloudflare-key"
    assert options["json"] == {"prompt": "A lighthouse at dusk"}
    with client.application.app_context():
        assert SharedUsageRecord.query.filter_by(provider_id="cloudflare", requests=1).count() == 1


def test_gemini_image_uses_interactions_api_and_extracts_image(client, monkeypatch):
    import providers.media as media_module

    assert add_credential(client, "gemini", billing_status="free").status_code == 201
    model = next(
        item for item in client.get("/api/media/models").get_json()["models"]
        if item["provider_id"] == "gemini" and item["type"] == "image"
    )
    fake_session = FakeSession(FakeResponse({
        "steps": [{
            "type": "model_output",
            "content": [{"type": "image", "mime_type": "image/png", "data": "aW1hZ2U="}],
        }],
    }))
    monkeypatch.setattr(media_module, "SafeSession", lambda app: fake_session)

    response = post_json(client, "/api/media/generate", {
        "model": model["id"],
        "prompt": "A small blue house",
        "billing_acknowledged": False,
    })
    assert response.status_code == 200
    assert response.get_json()["mime_type"] == "image/png"
    url, options = fake_session.post_call
    assert url == "https://generativelanguage.googleapis.com/v1beta/interactions"
    assert options["json"] == {
        "model": "gemini-2.5-flash-image",
        "input": "A small blue house",
        "store": False,
    }
    assert options["headers"]["x-goog-api-key"] == "personal-media-secret"


def test_media_response_size_is_limited_and_error_is_recorded(client, monkeypatch):
    import providers.media as media_module

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "server-side-cloudflare-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", CLOUDFLARE_ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_BILLING_STATUS", "free")
    fake_session = FakeSession(FakeResponse({"result": {"image": "x" * 2000}}))
    monkeypatch.setattr(media_module, "SafeSession", lambda app: fake_session)
    model_id = (
        "shared:cloudflare:image:"
        + MODEL_DEFINITIONS["cloudflare"][0]["model_id"]
    )

    response = post_json(client, "/api/media/generate", {
        "model": model_id,
        "prompt": "A test image",
    })
    assert response.status_code == 502
    assert "server-side-cloudflare-key" not in response.get_data(as_text=True)
    with client.application.app_context():
        usage = SharedUsageRecord.query.filter_by(provider_id="cloudflare", error=True).one()
        assert usage.requests == 0


def test_invalid_cloudflare_account_id_is_rejected(client):
    response = add_credential(client, "cloudflare", account_id="not-a-cloudflare-id")
    assert response.status_code == 400
    assert "Cloudflare account ID" in response.get_json()["error"]


def test_delete_media_credential_removes_its_models(client):
    created = add_credential(client, "gemini").get_json()
    assert client.get("/api/media/models").get_json()["models"]

    deleted = client.delete(
        f"/api/media/credentials/{created['id']}",
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert deleted.status_code == 200
    assert client.get("/api/media/models").get_json()["models"] == []


def test_media_rate_limit_is_reported_and_tracked(client, monkeypatch):
    import providers.media as media_module

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "server-side-cloudflare-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", CLOUDFLARE_ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_BILLING_STATUS", "free")
    fake_session = FakeSession(FakeResponse({"error": "rate limited"}, status_code=429))
    monkeypatch.setattr(media_module, "SafeSession", lambda app: fake_session)
    model_id = (
        "shared:cloudflare:image:"
        + MODEL_DEFINITIONS["cloudflare"][0]["model_id"]
    )

    response = post_json(client, "/api/media/generate", {
        "model": model_id,
        "prompt": "A test image",
    })
    assert response.status_code == 429
    with client.application.app_context():
        usage = SharedUsageRecord.query.filter_by(provider_id="cloudflare", error=True).one()
        assert usage.rate_limited is True


def test_media_timeout_returns_safe_error_and_tracks_failure(client, monkeypatch):
    import requests
    import providers.media as media_module

    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "server-side-cloudflare-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", CLOUDFLARE_ACCOUNT_ID)
    monkeypatch.setenv("CLOUDFLARE_BILLING_STATUS", "free")

    class TimeoutSession:
        def __init__(self, app):
            pass

        def post(self, url, **kwargs):
            raise requests.Timeout()

    monkeypatch.setattr(media_module, "SafeSession", TimeoutSession)
    model_id = (
        "shared:cloudflare:image:"
        + MODEL_DEFINITIONS["cloudflare"][0]["model_id"]
    )
    response = post_json(client, "/api/media/generate", {
        "model": model_id,
        "prompt": "A test image",
    })
    assert response.status_code == 502
    assert "server-side-cloudflare-key" not in response.get_data(as_text=True)
    with client.application.app_context():
        usage = SharedUsageRecord.query.filter_by(provider_id="cloudflare", error=True).one()
        assert usage.requests == 0


def test_bigmodel_video_job_is_polled_and_scoped_to_owner(app, client, monkeypatch):
    import providers.media as media_module

    assert add_credential(client, "bigmodel", billing_status="free").status_code == 201
    model = next(
        item for item in client.get("/api/media/models").get_json()["models"]
        if item["provider_id"] == "bigmodel"
    )
    fake_session = FakeSession(
        post_response=FakeResponse({"id": "task_123"}),
        get_response=FakeResponse({
            "task_status": "SUCCESS",
            "video_result": [{"url": "https://cdn.bigmodel.cn/generated.mp4"}],
        }),
    )
    monkeypatch.setattr(media_module, "SafeSession", lambda app: fake_session)

    generated = post_json(client, "/api/media/generate", {
        "model": model["id"],
        "prompt": "A short clip",
        "billing_acknowledged": False,
    })
    assert generated.status_code == 200
    assert generated.get_json()["status"] == "pending"

    other = app.test_client()
    register(other, "media-two@example.test")
    forbidden = other.get(f"/api/media/jobs/{generated.get_json()['job_id']}")
    assert forbidden.status_code == 404

    completed = client.get(f"/api/media/jobs/{generated.get_json()['job_id']}")
    assert completed.status_code == 200
    assert completed.get_json()["status"] == "completed"
    assert completed.get_json()["url"] == "https://cdn.bigmodel.cn/generated.mp4"
    assert fake_session.post_call[1]["json"] == {
        "model": "cogvideox-flash",
        "prompt": "A short clip",
        "quality": "speed",
    }
