import hashlib
from datetime import timedelta

import pytest

from app import create_app
from models import PasswordResetToken, User, db, utcnow
from test_auth import csrf_token, register


def make_app(tmp_path, **overrides):
    config = {
        "TESTING": True,
        "SECRET_KEY": "test-hardening-secret",
        "CREDENTIAL_MASTER_KEY": "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw=",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'hardening.db'}",
        "REQUIRE_EMAIL_VERIFICATION": False,
        "RATELIMIT_ENABLED": False,
    }
    config.update(overrides)
    return create_app(config)


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def test_api_errors_are_json_not_html(app):
    client = app.test_client()
    register(client)
    missing = client.get("/api/does-not-exist")
    assert missing.status_code == 404
    assert missing.is_json and missing.get_json()["error"]


def test_api_rate_limit_returns_json_message(tmp_path):
    app = make_app(tmp_path, RATELIMIT_ENABLED=True)
    client = app.test_client()
    register(client)
    statuses = [client.get("/api/usage").status_code for _ in range(125)]
    assert 429 in statuses
    limited = client.get("/api/usage")
    assert limited.status_code == 429
    assert limited.is_json
    assert limited.get_json()["kind"] == "rate_limited"


def test_usage_polling_is_not_capped_by_the_30_per_minute_default(tmp_path):
    app = make_app(tmp_path, RATELIMIT_ENABLED=True)
    client = app.test_client()
    register(client)
    assert all(client.get("/api/usage").status_code == 200 for _ in range(60))


def test_security_headers_are_set(app):
    response = app.test_client().get("/login")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_stale_form_csrf_redirects_instead_of_raw_json(app):
    client = app.test_client()
    response = client.post("/login", data={"email": "a@example.test", "password": "x", "csrf_token": "stale"})
    assert response.status_code == 303
    assert response.headers["Location"].endswith("/login")


def test_reset_password_mismatch_keeps_the_token(app):
    client = app.test_client()
    register(client)
    raw_token = "reset-token-for-test"
    with app.app_context():
        user = User.query.filter_by(email="person@example.test").one()
        db.session.add(PasswordResetToken(
            user_id=user.id,
            token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
            expires_at=utcnow() + timedelta(minutes=30),
        ))
        db.session.commit()
    reset_client = app.test_client()
    reset_client.get("/reset-password")
    response = reset_client.post("/reset-password", data={
        "csrf_token": csrf_token(reset_client),
        "token": raw_token,
        "password": "new-password-123",
        "password_confirm": "different-password-123",
    })
    assert response.status_code == 200
    assert b"The passwords do not match." in response.data
    assert f'value="{raw_token}"'.encode() in response.data


def test_forgot_password_page_views_are_not_rate_limited(tmp_path):
    app = make_app(tmp_path, RATELIMIT_ENABLED=True)
    client = app.test_client()
    assert all(client.get("/forgot-password").status_code == 200 for _ in range(10))


def test_chat_rejects_non_string_model(app):
    client = app.test_client()
    register(client)
    response = client.post(
        "/api/chat",
        json={"model": ["x"], "messages": [{"role": "user", "content": "hi"}]},
        headers={"X-CSRF-Token": csrf_token(client)},
    )
    assert response.status_code == 400
