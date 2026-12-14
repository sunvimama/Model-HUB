import uuid
from datetime import datetime, timezone
from werkzeug.security import check_password_hash, generate_password_hash
from sqlalchemy import inspect

from flask_sqlalchemy import SQLAlchemy


db = SQLAlchemy()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email = db.Column(db.String(320), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    auth_version = db.Column(db.Integer, nullable=False, default=0)
    email_verified = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class PasswordResetToken(db.Model):
    __tablename__ = "password_reset_tokens"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class EmailVerificationToken(db.Model):
    __tablename__ = "email_verification_tokens"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class CustomProvider(db.Model):
    __tablename__ = "custom_providers"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(128), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    base_url = db.Column(db.Text, nullable=False)
    api_format = db.Column(db.String(50), nullable=False)
    encrypted_api_key = db.Column(db.Text, nullable=True)
    custom_headers = db.Column(db.JSON, nullable=False, default=dict)
    models = db.Column(db.JSON, nullable=False, default=list)
    description = db.Column(db.Text, nullable=True)
    input_modalities = db.Column(db.JSON, nullable=False, default=list)
    output_modalities = db.Column(db.JSON, nullable=False, default=list)
    context_window = db.Column(db.Integer, nullable=True)
    streaming_support = db.Column(db.Boolean, nullable=False, default=True)
    pricing = db.Column(db.JSON, nullable=False, default=dict)
    billing_status = db.Column(db.String(20), nullable=False, default="unknown")
    billing_acknowledged = db.Column(db.Boolean, nullable=False, default=False)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    request_mapping = db.Column(db.JSON, nullable=True)
    response_mapping = db.Column(db.JSON, nullable=True)
    connection_status = db.Column(db.String(30), nullable=False, default="untested")
    last_successful_connection = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    def to_dict(self, include_internal=False):
        headers_stored = bool(self.custom_headers)
        return {
            "id": self.id,
            "name": self.name,
            "base_url": self.base_url,
            "api_format": self.api_format,
            "custom_headers": {"configured": headers_stored},
            "models": self.models,
            "description": self.description,
            "input_modalities": self.input_modalities,
            "output_modalities": self.output_modalities,
            "context_window": self.context_window,
            "streaming_support": self.streaming_support,
            "pricing": self.pricing,
            "billing_status": self.billing_status,
            "billing_acknowledged": self.billing_acknowledged,
            "enabled": self.enabled,
            "request_mapping": self.request_mapping,
            "response_mapping": self.response_mapping,
            "connection_status": self.connection_status,
            "last_successful_connection": self.last_successful_connection.isoformat() if self.last_successful_connection else None,
            "last_error": self.last_error,
            "api_key_masked": "********" if self.encrypted_api_key else None,
        }


class UsageRecord(db.Model):
    __tablename__ = "custom_provider_usage"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(128), nullable=False, index=True)
    provider_id = db.Column(db.String(36), db.ForeignKey("custom_providers.id", ondelete="CASCADE"), nullable=False)
    model_id = db.Column(db.String(200), nullable=True)
    requests = db.Column(db.Integer, nullable=False, default=0)
    input_tokens = db.Column(db.Integer, nullable=False, default=0)
    output_tokens = db.Column(db.Integer, nullable=False, default=0)
    estimated_cost = db.Column(db.Float, nullable=False, default=0.0)
    errors = db.Column(db.Integer, nullable=False, default=0)
    rate_limits = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class SharedUsageRecord(db.Model):
    __tablename__ = "shared_provider_usage"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    provider_id = db.Column(db.String(100), nullable=False, index=True)
    model_id = db.Column(db.String(200), nullable=False)
    requests = db.Column(db.Integer, nullable=False, default=1)
    input_tokens = db.Column(db.Integer, nullable=False, default=0)
    output_tokens = db.Column(db.Integer, nullable=False, default=0)
    estimated_cost = db.Column(db.Float, nullable=True)
    error = db.Column(db.Boolean, nullable=False, default=False)
    rate_limited = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


class MediaCredential(db.Model):
    __tablename__ = "media_credentials"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    provider_id = db.Column(db.String(50), nullable=False, index=True)
    label = db.Column(db.String(100), nullable=False)
    encrypted_api_key = db.Column(db.Text, nullable=False)
    encrypted_config = db.Column(db.Text, nullable=True)
    billing_status = db.Column(db.String(20), nullable=False, default="unknown")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)


class MediaUsageRecord(db.Model):
    __tablename__ = "media_provider_usage"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    provider_id = db.Column(db.String(50), nullable=False, index=True)
    model_id = db.Column(db.String(100), nullable=False)
    requests = db.Column(db.Integer, nullable=False, default=0)
    errors = db.Column(db.Integer, nullable=False, default=0)
    rate_limits = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)


class MediaJob(db.Model):
    __tablename__ = "media_jobs"

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = db.Column(db.String(36), db.ForeignKey("users.id"), nullable=False, index=True)
    credential_id = db.Column(db.String(36), db.ForeignKey("media_credentials.id"), nullable=True)
    provider_id = db.Column(db.String(50), nullable=False)
    model_id = db.Column(db.String(100), nullable=False)
    source = db.Column(db.String(20), nullable=False)
    remote_task_id = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    result_url = db.Column(db.Text, nullable=True)
    error = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)


def init_models(app):
    with app.app_context():
        db.create_all()
        from providers.security import encrypt_credential
        import json

        for provider in CustomProvider.query.all():
            headers = provider.custom_headers or {}
            if headers and "__encrypted_custom_headers__" not in headers:
                provider.custom_headers = {
                    "__encrypted_custom_headers__": encrypt_credential(app, json.dumps(headers))
                }
        db.session.commit()
        user_columns = {column["name"] for column in inspect(db.engine).get_columns("users")}
        columns = {column["name"] for column in inspect(db.engine).get_columns("custom_provider_usage")}
        with db.engine.begin() as connection:
            if "auth_version" not in user_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 0"
                )
            if "email_verified" not in user_columns:
                connection.exec_driver_sql(
                    "ALTER TABLE users ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT TRUE"
                )
            if "errors" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE custom_provider_usage ADD COLUMN errors INTEGER NOT NULL DEFAULT 0"
                )
            if "rate_limits" not in columns:
                connection.exec_driver_sql(
                    "ALTER TABLE custom_provider_usage ADD COLUMN rate_limits INTEGER NOT NULL DEFAULT 0"
                )
