import hashlib
import re
import sqlite3
from datetime import timedelta

import app as app_module
import pytest

from app import create_app
from models import EmailVerificationToken, PasswordResetToken, User, db, utcnow


@pytest.fixture
def auth_app(tmp_path):
    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test-auth-secret",
        "CREDENTIAL_MASTER_KEY": "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw=",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'auth.db'}",
        "PUBLIC_BASE_URL": "https://hub.example.test",
        "MAIL_SERVER": "smtp.example.test",
        "MAIL_PORT": 587,
        "MAIL_USE_TLS": True,
        "MAIL_USERNAME": "noreply@example.test",
        "MAIL_PASSWORD": "smtp-test-password",
        "MAIL_DEFAULT_SENDER": "noreply@example.test",
        "MAIL_TIMEOUT": 2,
        "PASSWORD_RESET_TOKEN_TTL_MINUTES": 30,
        "REQUIRE_EMAIL_VERIFICATION": False,
        "RATELIMIT_ENABLED": False,
    })


def csrf_token(client):
    with client.session_transaction() as session:
        return session["csrf_token"]


def register(client, email="person@example.test", password="old-password-123"):
    client.get("/register")
    return client.post("/register", data={
        "csrf_token": csrf_token(client),
        "email": email,
        "password": password,
    })


class FakeSMTP:
    def __init__(self, messages):
        self.messages = messages

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def ehlo(self):
        return None

    def starttls(self, context):
        return None

    def login(self, username, password):
        return None

    def send_message(self, message):
        self.messages.append(message)


def request_reset(client, email):
    return client.post("/forgot-password", data={
        "csrf_token": csrf_token(client),
        "email": email,
    })


def test_forgot_password_sends_hashed_single_use_token_and_invalidates_sessions(auth_app, monkeypatch):
    messages = []
    monkeypatch.setattr(
        app_module.smtplib,
        "SMTP",
        lambda *args, **kwargs: FakeSMTP(messages),
    )
    client = auth_app.test_client()
    register(client)
    old_session = auth_app.test_client()
    old_session.get("/login")
    old_session.post("/login", data={
        "csrf_token": csrf_token(old_session),
        "email": "person@example.test",
        "password": "old-password-123",
    })

    response = request_reset(client, "person@example.test")
    assert b"If an account exists for that email" in response.data
    assert len(messages) == 1
    match = re.search(
        r"https://hub\.example\.test/reset-password#token=([A-Za-z0-9_-]+)",
        messages[0].get_content(),
    )
    assert match
    raw_token = match.group(1)

    with auth_app.app_context():
        reset_record = PasswordResetToken.query.one()
        assert reset_record.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
        assert raw_token not in reset_record.token_hash

    reset_client = auth_app.test_client()
    reset_client.get("/reset-password")
    response = reset_client.post("/reset-password", data={
        "csrf_token": csrf_token(reset_client),
        "token": raw_token,
        "password": "new-password-123",
        "password_confirm": "new-password-123",
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login?reset=1")

    with auth_app.app_context():
        user = User.query.filter_by(email="person@example.test").one()
        assert user.check_password("new-password-123")
        assert not user.check_password("old-password-123")
        assert user.auth_version == 1
        assert PasswordResetToken.query.count() == 0

    assert old_session.get("/").status_code == 302
    replay = reset_client.post("/reset-password", data={
        "csrf_token": csrf_token(reset_client),
        "token": raw_token,
        "password": "another-password-123",
        "password_confirm": "another-password-123",
    })
    assert b"invalid or has expired" in replay.data


def test_unknown_email_gets_same_forgot_password_response(auth_app, monkeypatch):
    messages = []
    monkeypatch.setattr(
        app_module.smtplib,
        "SMTP",
        lambda *args, **kwargs: FakeSMTP(messages),
    )
    client = auth_app.test_client()
    register(client)
    known = request_reset(client, "person@example.test")
    unknown = request_reset(client, "missing@example.test")

    generic_message = b"If an account exists for that email, a reset link will be sent."
    assert generic_message in known.data
    assert generic_message in unknown.data
    assert b"person@example.test" not in known.data
    assert b"missing@example.test" not in unknown.data
    assert len(messages) == 1


def test_registration_requires_hashed_email_verification_before_login(auth_app, monkeypatch):
    auth_app.config["REQUIRE_EMAIL_VERIFICATION"] = True
    messages = []
    monkeypatch.setattr(
        app_module.smtplib,
        "SMTP",
        lambda *args, **kwargs: FakeSMTP(messages),
    )
    client = auth_app.test_client()
    response = register(client)
    assert response.status_code == 200
    assert b"If an account at this address needs verification" in response.data
    assert len(messages) == 1
    match = re.search(
        r"https://hub\.example\.test/verify-email\?token=([A-Za-z0-9_-]+)",
        messages[0].get_content(),
    )
    assert match
    token = match.group(1)

    with auth_app.app_context():
        user = User.query.filter_by(email="person@example.test").one()
        record = EmailVerificationToken.query.one()
        assert user.email_verified is False
        assert record.token_hash == hashlib.sha256(token.encode()).hexdigest()
        assert token not in record.token_hash

    client.get("/login")
    response = client.post("/login", data={
        "csrf_token": csrf_token(client),
        "email": "person@example.test",
        "password": "old-password-123",
    })
    assert b"email address has not been verified" in response.data

    confirmation = client.get(f"/verify-email?token={token}")
    assert b"Verify email" in confirmation.data
    with auth_app.app_context():
        assert User.query.filter_by(email="person@example.test").one().email_verified is False

    response = client.post("/verify-email", data={
        "csrf_token": csrf_token(client),
        "token": token,
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login?verified=1")
    with auth_app.app_context():
        assert User.query.filter_by(email="person@example.test").one().email_verified is True
        assert EmailVerificationToken.query.count() == 0

    response = client.post("/login", data={
        "csrf_token": csrf_token(client),
        "email": "person@example.test",
        "password": "old-password-123",
    })
    assert response.status_code == 302


def test_production_requires_explicit_persistent_secrets(tmp_path):
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app({
            "APP_ENV": "production",
            "CREDENTIAL_MASTER_KEY": "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw=",
            "SQLALCHEMY_DATABASE_URI": f"postgresql://user:pass@localhost/db",
        })


def test_production_requires_redis_rate_limit_storage():
    with pytest.raises(RuntimeError, match="Redis"):
        create_app({
            "APP_ENV": "production",
            "SECRET_KEY": "s" * 64,
            "CREDENTIAL_MASTER_KEY": "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw=",
            "SQLALCHEMY_DATABASE_URI": "postgresql://user:pass@localhost/db",
            "PUBLIC_BASE_URL": "https://hub.example.test",
            "MAIL_SERVER": "smtp.example.test",
            "MAIL_DEFAULT_SENDER": "noreply@example.test",
            "MAIL_USE_TLS": True,
            "REQUIRE_EMAIL_VERIFICATION": True,
            "RATELIMIT_STORAGE_URI": "memory://",
        })


def test_forgot_password_explains_when_email_delivery_is_not_configured(auth_app):
    auth_app.config["MAIL_SERVER"] = ""
    client = auth_app.test_client()

    response = client.get("/forgot-password")

    assert b"Password recovery email is not configured yet" in response.data


def test_expired_password_reset_token_is_rejected(auth_app):
    client = auth_app.test_client()
    register(client)
    token = "expired-reset-token"
    with auth_app.app_context():
        user = User.query.filter_by(email="person@example.test").one()
        db.session.add(PasswordResetToken(
            user_id=user.id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=utcnow() - timedelta(seconds=1),
        ))
        db.session.commit()

    response = client.post("/reset-password", data={
        "csrf_token": csrf_token(client),
        "token": token,
        "password": "new-password-123",
        "password_confirm": "new-password-123",
    })

    assert b"This reset link is invalid or has expired" in response.data


def test_existing_user_table_gets_auth_version_migration(tmp_path):
    database_path = tmp_path / "legacy-auth.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE users ("
            "id VARCHAR(36) PRIMARY KEY, "
            "email VARCHAR(320) NOT NULL UNIQUE, "
            "password_hash VARCHAR(256) NOT NULL, "
            "created_at DATETIME NOT NULL)"
        )
        connection.execute(
            "INSERT INTO users (id, email, password_hash, created_at) "
            "VALUES ('legacy-user', 'legacy@example.test', 'hash', '2026-01-01 00:00:00')"
        )

    migrated_app = create_app({
        "TESTING": True,
        "CREDENTIAL_MASTER_KEY": "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw=",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{database_path}",
        "RATELIMIT_ENABLED": False,
    })

    with migrated_app.app_context():
        user = User.query.filter_by(email="legacy@example.test").one()
        assert user.auth_version == 0


def test_file_backed_database_keeps_accounts_across_app_restarts(tmp_path):
    database_uri = f"sqlite:///{tmp_path / 'persistent.db'}"
    config = {
        "TESTING": True,
        "SECRET_KEY": "test-auth-secret",
        "CREDENTIAL_MASTER_KEY": "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw=",
        "SQLALCHEMY_DATABASE_URI": database_uri,
        "RATELIMIT_ENABLED": False,
    }
    first_app = create_app(config)
    register(first_app.test_client(), email="persistent@example.test")
    restarted_app = create_app(config)
    client = restarted_app.test_client()
    client.get("/login")

    response = client.post("/login", data={
        "csrf_token": csrf_token(client),
        "email": "persistent@example.test",
        "password": "old-password-123",
    })

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")
