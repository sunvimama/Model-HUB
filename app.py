import gzip
import hashlib
import json
import os
import re
import secrets
import smtplib
import ssl
from email.message import EmailMessage
from datetime import timedelta

from flask import (
    Flask, Response, current_app, g, jsonify, redirect, render_template, request, session,
    stream_with_context, url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv
from requests import RequestException
import requests
from sqlalchemy import cast, text
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from models import (
    EmailVerificationToken,
    MediaCredential,
    MediaUsageRecord,
    PasswordResetToken,
    SharedUsageRecord,
    UsageRecord,
    User,
    db,
    init_models,
    utcnow,
)
from providers.adapters import UnsupportedFormatError
from providers.adapters import ProviderRequestError
from providers.access import is_app_owner
from providers.media import MediaProviderError, MediaService
from providers.registry import ProviderRegistry, RoutingError
from providers.security import get_cipher
from providers.store import ProviderStore


load_dotenv()

EMAIL_PATTERN = re.compile(
    r"^[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"(?:[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?\.)+[A-Z]{2,63}$",
    re.IGNORECASE,
)


def _database_url():
    url = os.getenv("DATABASE_URL", "sqlite:///ai_hub.db")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _json_request():
    return request.path.startswith("/api/")


def _rate_limit_key():
    # Signed-in API traffic is limited per account, so people behind one
    # office or campus IP do not share a single bucket.
    user_id = session.get("user_id")
    return f"user:{user_id}" if user_id else get_remote_address()


def _login_email_rate_limit_key():
    email = (request.form.get("email") or "").strip().casefold()
    digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
    return f"login-email:{digest}"


def _password_reset_email_configured(app):
    if app.config["RESEND_API_KEY"] and app.config["MAIL_DEFAULT_SENDER"]:
        return True
    username = app.config["MAIL_USERNAME"]
    password = app.config["MAIL_PASSWORD"]
    return bool(
        app.config["MAIL_SERVER"]
        and app.config["MAIL_DEFAULT_SENDER"]
        and (bool(username) == bool(password))
    )


def _send_app_email(app, email, subject, content):
    if app.config["RESEND_API_KEY"]:
        try:
            response = requests.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {app.config['RESEND_API_KEY']}"},
                json={
                    "from": app.config["MAIL_DEFAULT_SENDER"],
                    "to": [email],
                    "subject": subject,
                    "text": content,
                },
                timeout=app.config["MAIL_TIMEOUT"],
            )
            response.raise_for_status()
        except RequestException as exc:
            raise smtplib.SMTPException("Email delivery failed") from exc
        return

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = app.config["MAIL_DEFAULT_SENDER"]
    message["To"] = email
    message.set_content(content)
    with smtplib.SMTP(
        app.config["MAIL_SERVER"],
        app.config["MAIL_PORT"],
        timeout=app.config["MAIL_TIMEOUT"],
    ) as smtp:
        if app.config["MAIL_USE_TLS"]:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if app.config["MAIL_USERNAME"]:
            smtp.login(app.config["MAIL_USERNAME"], app.config["MAIL_PASSWORD"])
        smtp.send_message(message)


def _send_password_reset_email(app, email, token):
    reset_url = app.config["PUBLIC_BASE_URL"] + url_for("reset_password") + f"#token={token}"
    _send_app_email(
        app,
        email,
        "Reset your AI Hub password",
        "A password reset was requested for your AI Hub account.\n\n"
        f"Use this link within {app.config['PASSWORD_RESET_TOKEN_TTL_MINUTES']} minutes:\n"
        f"{reset_url}\n\n"
        "If you did not request this, you can ignore this email.",
    )


def _send_verification_email(app, email, token):
    verify_url = app.config["PUBLIC_BASE_URL"] + url_for("verify_email", token=token)
    _send_app_email(
        app,
        email,
        "Verify your AI Hub email address",
        "Verify your email address to activate your AI Hub account.\n\n"
        f"Open this link within {app.config['EMAIL_VERIFICATION_TOKEN_TTL_MINUTES']} minutes:\n"
        f"{verify_url}\n\n"
        "If you did not create an account, you can ignore this email.",
    )


def _new_verification_token(user):
    EmailVerificationToken.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    token = secrets.token_urlsafe(32)
    record = EmailVerificationToken(
        user_id=user.id,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        expires_at=utcnow() + timedelta(
            minutes=current_app.config["EMAIL_VERIFICATION_TOKEN_TTL_MINUTES"]
        ),
    )
    db.session.add(record)
    db.session.commit()
    return token


def create_app(test_config=None):
    app = Flask(__name__)
    app_env = str(
        (test_config or {}).get("APP_ENV", os.getenv("APP_ENV", "development"))
    ).strip().lower()
    require_email_verification = os.getenv(
        "REQUIRE_EMAIL_VERIFICATION",
        "true" if app_env == "production" else "false",
    ).strip().lower() in {"1", "true", "yes", "on"}
    public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip()
    if not public_base_url and app_env == "production":
        external_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip().strip("/")
        if external_hostname:
            public_base_url = f"https://{external_hostname}"
    if not public_base_url:
        public_base_url = "http://127.0.0.1:5000"
    app.config.update(
        SECRET_KEY=os.getenv("SECRET_KEY") or (
            "" if app_env == "production" else secrets.token_urlsafe(48)
        ),
        APP_ENV=app_env,
        APP_OWNER_EMAIL=os.getenv("APP_OWNER_EMAIL", "").strip(),
        REQUIRE_EMAIL_VERIFICATION=require_email_verification,
        SQLALCHEMY_DATABASE_URI=_database_url(),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True, "pool_recycle": 300},
        CREDENTIAL_MASTER_KEY=os.getenv("CREDENTIAL_MASTER_KEY"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("APP_ENV") == "production",
        SHARED_DAILY_REQUEST_LIMIT=int(os.getenv("SHARED_DAILY_REQUEST_LIMIT", "100")),
        SHARED_GLOBAL_DAILY_REQUEST_LIMIT=int(os.getenv("SHARED_GLOBAL_DAILY_REQUEST_LIMIT", "1000")),
        SHARED_MODEL_CATALOG_TTL=int(os.getenv("SHARED_MODEL_CATALOG_TTL", "1800")),
        CUSTOM_PROVIDER_HTTP_TIMEOUT=float(os.getenv("CUSTOM_PROVIDER_HTTP_TIMEOUT", "10")),
        PROVIDER_READ_TIMEOUT=float(os.getenv("PROVIDER_READ_TIMEOUT", "120")),
        RATE_LIMIT_MAX_WAIT_SECONDS=float(os.getenv("RATE_LIMIT_MAX_WAIT_SECONDS", "20")),
        CUSTOM_PROVIDER_MAX_RESPONSE_BYTES=int(os.getenv("CUSTOM_PROVIDER_MAX_RESPONSE_BYTES", "5000000")),
        MEDIA_CONNECT_TIMEOUT=float(os.getenv("MEDIA_CONNECT_TIMEOUT", "5")),
        MEDIA_READ_TIMEOUT=float(os.getenv("MEDIA_READ_TIMEOUT", "180")),
        MEDIA_MAX_RESPONSE_BYTES=int(os.getenv("MEDIA_MAX_RESPONSE_BYTES", "25000000")),
        RATELIMIT_STORAGE_URI=os.getenv("RATELIMIT_STORAGE_URI", "memory://"),
        PUBLIC_BASE_URL=public_base_url.rstrip("/"),
        MAIL_SERVER=os.getenv("MAIL_SERVER", "").strip(),
        MAIL_PORT=int(os.getenv("MAIL_PORT", "587")),
        MAIL_USE_TLS=os.getenv("MAIL_USE_TLS", "true").strip().lower() in {"1", "true", "yes", "on"},
        MAIL_USERNAME=os.getenv("MAIL_USERNAME", "").strip(),
        MAIL_PASSWORD=os.getenv("MAIL_PASSWORD", ""),
        RESEND_API_KEY=os.getenv("RESEND_API_KEY", "").strip(),
        MAIL_DEFAULT_SENDER=os.getenv("MAIL_DEFAULT_SENDER", "").strip() or os.getenv("MAIL_USERNAME", "").strip(),
        MAIL_TIMEOUT=float(os.getenv("MAIL_TIMEOUT", "10")),
        PASSWORD_RESET_TOKEN_TTL_MINUTES=int(os.getenv("PASSWORD_RESET_TOKEN_TTL_MINUTES", "30")),
        EMAIL_VERIFICATION_TOKEN_TTL_MINUTES=int(os.getenv("EMAIL_VERIFICATION_TOKEN_TTL_MINUTES", "1440")),
        PROXY_FIX_HOPS=int(os.getenv(
            "PROXY_FIX_HOPS", "1" if app_env == "production" else "0"
        )),
        MAX_CONTENT_LENGTH=30 * 1024 * 1024,
        AUTO_CREATE_SCHEMA=os.getenv(
            "AUTO_CREATE_SCHEMA",
            "false" if app_env == "production" else "true",
        ).strip().lower() in {"1", "true", "yes", "on"},
    )
    if test_config:
        app.config.update(test_config)
    app.config["SESSION_COOKIE_SECURE"] = app.config.get("APP_ENV") == "production"
    if app.config.get("APP_ENV") == "production":
        required = ("SECRET_KEY", "CREDENTIAL_MASTER_KEY")
        missing = [key for key in required if not app.config.get(key)]
        if missing:
            raise RuntimeError("Production configuration missing: " + ", ".join(missing))
        if len(app.config["SECRET_KEY"]) < 32 or "replace-with" in app.config["SECRET_KEY"].lower():
            raise RuntimeError("Production SECRET_KEY must be a long, unique random value")
        try:
            get_cipher(app)
        except RuntimeError as exc:
            raise RuntimeError("Production CREDENTIAL_MASTER_KEY must be a valid Fernet key") from exc
        if not app.config["SQLALCHEMY_DATABASE_URI"].startswith((
            "postgresql://",
            "postgresql+psycopg://",
        )):
            raise RuntimeError("Production must use PostgreSQL with persistent storage")
        if not app.config["PUBLIC_BASE_URL"].startswith("https://"):
            raise RuntimeError("Production PUBLIC_BASE_URL must use HTTPS")
        email_delivery_configured = _password_reset_email_configured(app)
        if app.config["REQUIRE_EMAIL_VERIFICATION"] and not email_delivery_configured:
            raise RuntimeError("Email verification requires configured email delivery")
        if email_delivery_configured and not app.config["RESEND_API_KEY"] and not app.config["MAIL_USE_TLS"]:
            raise RuntimeError("Production SMTP email delivery requires STARTTLS")
        if app.config["APP_OWNER_EMAIL"] and not app.config["REQUIRE_EMAIL_VERIFICATION"]:
            raise RuntimeError("APP_OWNER_EMAIL requires email verification to prevent account impersonation")
        if not app.config["RATELIMIT_STORAGE_URI"].startswith(("redis://", "rediss://")):
            raise RuntimeError("Production rate limiting requires shared Redis storage")
    if app.config["PROXY_FIX_HOPS"] < 0:
        raise RuntimeError("PROXY_FIX_HOPS cannot be negative")
    if app.config["PROXY_FIX_HOPS"]:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=app.config["PROXY_FIX_HOPS"],
            x_proto=app.config["PROXY_FIX_HOPS"],
            x_host=app.config["PROXY_FIX_HOPS"],
        )

    db.init_app(app)
    if app.config["AUTO_CREATE_SCHEMA"]:
        init_models(app)

    limiter = Limiter(
        key_func=_rate_limit_key,
        app=app,
        default_limits=["200 per hour", "30 per minute"],
        storage_uri=app.config["RATELIMIT_STORAGE_URI"],
    )
    app.extensions["aihub_limiter"] = limiter

    registry = ProviderRegistry(app)
    store = ProviderStore(app)
    media = MediaService(app)

    @app.context_processor
    def inject_template_state():
        return {
            "csrf_token": session.get("csrf_token", ""),
            "current_user": getattr(g, "current_user", None),
            "is_app_owner": is_app_owner(app, getattr(g, "current_user", None)),
        }

    @app.before_request
    def authenticate_and_check_csrf():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
            if not submitted or not secrets.compare_digest(submitted, session["csrf_token"]):
                if _json_request():
                    return jsonify({
                        "error": "Your session expired. Reload the page and try again.",
                        "kind": "csrf",
                    }), 400
                # A stale form (for example after a restart); reload it with a fresh token.
                return redirect(request.full_path.rstrip("?"), code=303)

        if request.endpoint in {
            "login", "register", "forgot_password", "reset_password",
            "verify_email", "resend_verification", "static", "health", "live",
        }:
            return None
        user_id = session.get("user_id")
        user = db.session.get(User, user_id) if user_id else None
        if not user or session.get("auth_version") != user.auth_version:
            session.pop("user_id", None)
            session.pop("auth_version", None)
            if _json_request():
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("login"))
        g.current_user = user
        return None

    @app.route("/health")
    @app.route("/health/ready")
    def health():
        try:
            db.session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.error("Readiness database check failed")
            return jsonify({"status": "unavailable"}), 503
        return jsonify({"status": "ok"})

    @app.route("/health/live")
    def live():
        return jsonify({"status": "ok"})

    @app.route("/payment-required")
    def payment_required():
        return render_template("payment_required.html")

    @app.route("/register", methods=["GET", "POST"])
    @limiter.limit("5 per hour", methods=["POST"])
    def register():
        error = None
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            password = request.form.get("password") or ""
            if len(email) > 320 or not EMAIL_PATTERN.fullmatch(email):
                error = "Enter a valid email address."
            elif len(password) < 12:
                error = "Password must be at least 12 characters."
            elif len(password) > 1024:
                error = "Password must be no more than 1024 characters."
            else:
                user = User.query.filter_by(email=email).first()
                if app.config["REQUIRE_EMAIL_VERIFICATION"]:
                    if not user:
                        user = User(email=email, email_verified=False)
                        user.set_password(password)
                        db.session.add(user)
                        db.session.commit()
                        token = _new_verification_token(user)
                        try:
                            _send_verification_email(app, email, token)
                        except (OSError, smtplib.SMTPException, ValueError):
                            app.logger.error("Email verification delivery failed")
                            return render_template(
                                "verification_pending.html",
                                email=email,
                                delivery_failed=True,
                            )
                    return render_template(
                        "verification_pending.html",
                        email=email,
                        delivery_failed=False,
                    )
                if user:
                    error = "An account with that email already exists."
                else:
                    user = User(email=email, email_verified=False)
                    user.set_password(password)
                    db.session.add(user)
                    db.session.commit()
                    session.clear()
                    session["user_id"] = user.id
                    session["auth_version"] = user.auth_version
                    session["csrf_token"] = secrets.token_urlsafe(32)
                    return redirect(url_for("index"))
        return render_template(
            "auth.html",
            mode="register",
            error=error,
            require_email_verification=app.config["REQUIRE_EMAIL_VERIFICATION"],
        )

    @app.route("/login", methods=["GET", "POST"])
    @limiter.limit("10 per minute", methods=["POST"])
    @limiter.limit("20 per hour", key_func=_login_email_rate_limit_key, methods=["POST"])
    def login():
        error = None
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            user = User.query.filter_by(email=email).first()
            password_matches = bool(user and user.check_password(request.form.get("password") or ""))
            if not password_matches or (
                app.config["REQUIRE_EMAIL_VERIFICATION"] and user and not user.email_verified
            ):
                error = "Email or password is incorrect, or the email address has not been verified."
            else:
                session.clear()
                session["user_id"] = user.id
                session["auth_version"] = user.auth_version
                session["csrf_token"] = secrets.token_urlsafe(32)
                return redirect(url_for("index"))
        return render_template(
            "auth.html",
            mode="login",
            error=error,
            password_reset_success=request.args.get("reset") == "1",
        )

    @app.route("/verify-email", methods=["GET", "POST"])
    @limiter.limit("10 per hour", methods=["POST"])
    def verify_email():
        token = request.args.get("token", "") if request.method == "GET" else request.form.get("token", "")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest() if len(token) <= 200 else ""
        record = EmailVerificationToken.query.filter_by(token_hash=token_hash).first() if token_hash else None
        if not record or record.expires_at <= utcnow():
            return render_template("verify_email.html", invalid=True)
        if request.method == "GET":
            return render_template("verify_email.html", token=token, invalid=False)
        user = db.session.get(User, record.user_id)
        if not user:
            return render_template("verify_email.html", invalid=True)
        user.email_verified = True
        EmailVerificationToken.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        db.session.commit()
        return redirect(url_for("login", verified=1))

    @app.route("/resend-verification", methods=["GET", "POST"])
    @limiter.limit("3 per hour", methods=["POST"])
    def resend_verification():
        delivery_failed = False
        email = ""
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            user = User.query.filter_by(email=email, email_verified=False).first()
            if user and EMAIL_PATTERN.fullmatch(email):
                token = _new_verification_token(user)
                try:
                    _send_verification_email(app, email, token)
                except (OSError, smtplib.SMTPException, ValueError):
                    app.logger.error("Email verification delivery failed")
                    delivery_failed = True
        return render_template(
            "verification_pending.html",
            email=email,
            delivery_failed=delivery_failed,
            generic_resend=True,
        )

    @app.route("/forgot-password", methods=["GET", "POST"])
    @limiter.limit("5 per hour", methods=["POST"])
    def forgot_password():
        message = None
        if request.method == "POST":
            message = "If an account exists for that email, a reset link will be sent."
            email = (request.form.get("email") or "").strip().lower()
            if email and _password_reset_email_configured(app):
                user = User.query.filter_by(email=email).first()
                if user:
                    token = secrets.token_urlsafe(32)
                    reset_record = PasswordResetToken(
                        user_id=user.id,
                        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                        expires_at=utcnow() + timedelta(minutes=app.config["PASSWORD_RESET_TOKEN_TTL_MINUTES"]),
                    )
                    PasswordResetToken.query.filter_by(user_id=user.id).delete(synchronize_session=False)
                    db.session.add(reset_record)
                    db.session.commit()
                    try:
                        _send_password_reset_email(app, user.email, token)
                    except (OSError, smtplib.SMTPException, ValueError) as exc:
                        app.logger.error("Password reset email delivery failed (%s)", type(exc).__name__)
                        db.session.delete(reset_record)
                        db.session.commit()
        return render_template(
            "forgot_password.html",
            message=message,
            email_delivery_available=_password_reset_email_configured(app),
        )

    @app.route("/reset-password", methods=["GET", "POST"])
    @limiter.limit("10 per hour", methods=["POST"])
    def reset_password():
        error = None
        invalid = False
        if request.method == "POST":
            token = request.form.get("token") or ""
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest() if len(token) <= 200 else ""
            reset_record = PasswordResetToken.query.filter_by(token_hash=token_hash).first() if token_hash else None
            if not reset_record or reset_record.expires_at <= utcnow():
                return render_template("reset_password.html", invalid=True, error=None)
            user = db.session.get(User, reset_record.user_id)
            if not user:
                return render_template("reset_password.html", invalid=True, error=None)
            password = request.form.get("password") or ""
            if len(password) < 12:
                error = "Password must be at least 12 characters."
            elif password != request.form.get("password_confirm"):
                error = "The passwords do not match."
            else:
                user.set_password(password)
                user.auth_version += 1
                PasswordResetToken.query.filter_by(user_id=user.id).delete(synchronize_session=False)
                db.session.commit()
                session.clear()
                session["csrf_token"] = secrets.token_urlsafe(32)
                return redirect(url_for("login", reset="1"))
        return render_template(
            "reset_password.html",
            invalid=invalid,
            error=error,
            token=request.form.get("token", "") if error else "",
        )

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/providers")
    def providers_page():
        providers = store.list_providers(g.current_user.id)
        media_credentials = media.credentials_for_user(g.current_user.id)
        return render_template("providers.html", providers=providers, media_credentials=media_credentials)

    @app.route("/api/providers", methods=["GET"])
    def get_providers():
        return jsonify([provider.to_dict() for provider in store.list_providers(g.current_user.id)])

    @app.route("/api/providers", methods=["POST"])
    def add_provider():
        data = request.get_json(silent=True) or {}
        try:
            provider = store.create_provider(g.current_user.id, data)
            return jsonify(provider.to_dict()), 201
        except UnsupportedFormatError as exc:
            return jsonify({"error": str(exc)}), 400
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/providers/<provider_id>", methods=["PUT", "PATCH"])
    def update_provider(provider_id):
        data = request.get_json(silent=True) or {}
        try:
            provider = store.update_provider(g.current_user.id, provider_id, data)
            if not provider:
                return jsonify({"error": "Provider not found"}), 404
            return jsonify(provider.to_dict())
        except UnsupportedFormatError as exc:
            return jsonify({"error": str(exc)}), 400
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/providers/<provider_id>", methods=["DELETE"])
    def delete_provider(provider_id):
        if not store.delete_provider(g.current_user.id, provider_id):
            return jsonify({"error": "Provider not found"}), 404
        return jsonify({"deleted": True})

    @app.route("/api/providers/<provider_id>/test", methods=["POST"])
    def test_provider(provider_id):
        provider = store.get_provider(g.current_user.id, provider_id)
        if not provider:
            return jsonify({"error": "Provider not found"}), 404
        try:
            return jsonify(store.test_provider(provider))
        except (ProviderRequestError, RequestException, ValueError):
            return jsonify({"ok": False, "error": "Connection failed. Check the provider endpoint and credentials."}), 502

    @app.route("/api/providers/<provider_id>/models/refresh", methods=["POST"])
    def refresh_models(provider_id):
        provider = store.get_provider(g.current_user.id, provider_id)
        if not provider:
            return jsonify({"error": "Provider not found"}), 404
        try:
            return jsonify(store.refresh_models(provider))
        except (ProviderRequestError, RequestException, ValueError):
            return jsonify({"error": "Model discovery failed. Check the provider endpoint and credentials."}), 502

    @app.route("/api/providers/discover", methods=["POST"])
    def discover():
        data = request.get_json(silent=True) or {}
        try:
            return jsonify(store.discover(data))
        except UnsupportedFormatError as exc:
            return jsonify({"error": str(exc)}), 400
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except (ProviderRequestError, RequestException):
            return jsonify({"error": "Connection failed. Check the provider endpoint and credentials."}), 502

    @app.route("/api/providers/<provider_id>/enable", methods=["POST"])
    def enable_provider(provider_id):
        provider = store.get_provider(g.current_user.id, provider_id)
        if not provider:
            return jsonify({"error": "Provider not found"}), 404
        data = request.get_json(silent=True) or {}
        if provider.billing_status != "free" and data.get("billing_acknowledged"):
            provider.billing_acknowledged = True
            db.session.commit()
        try:
            return jsonify(store.set_enabled(provider, True).to_dict())
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/providers/<provider_id>/disable", methods=["POST"])
    def disable_provider(provider_id):
        provider = store.get_provider(g.current_user.id, provider_id)
        if not provider:
            return jsonify({"error": "Provider not found"}), 404
        return jsonify(store.set_enabled(provider, False).to_dict())

    @app.route("/api/models")
    @limiter.limit("120 per minute")
    def models_api():
        models = registry.models_for_user(g.current_user.id)
        if not is_app_owner(app, g.current_user):
            # Owner-only paid shared models are unusable for everyone else; not
            # sending them cuts the payload by most of its size.
            models = [
                model for model in models
                if model["source"] != "shared" or model["billing_status"] == "free"
            ]
        return jsonify({"models": models, "provider_errors": registry.discovery_errors})

    @app.route("/api/media/models")
    def media_models_api():
        return jsonify({"models": media.catalog(g.current_user.id)})

    @app.route("/api/media/credentials", methods=["POST"])
    def add_media_credential():
        data = request.get_json(silent=True) or {}
        try:
            credential = media.create_credential(g.current_user.id, data)
            return jsonify({
                "id": credential.id,
                "provider_id": credential.provider_id,
                "label": credential.label,
                "billing_status": credential.billing_status,
                "api_key_masked": "********",
            }), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/media/credentials/<credential_id>", methods=["DELETE"])
    def delete_media_credential(credential_id):
        if not media.delete_credential(g.current_user.id, credential_id):
            return jsonify({"error": "Media credential not found"}), 404
        return jsonify({"deleted": True})

    @app.route("/api/media/generate", methods=["POST"])
    def generate_media():
        data = request.get_json(silent=True) or {}
        model_id = data.get("model")
        model = next((item for item in media.catalog(g.current_user.id) if item["id"] == model_id), None)
        if not model:
            return jsonify({"error": "Media model not found or not available to this account"}), 404
        if (
            model["source"] == "shared"
            and model["billing_status"] != "free"
            and not is_app_owner(app, g.current_user)
        ):
            return jsonify({
                "error": "Paid or unknown-priced models provided by this app are reserved for the app owner.",
                "kind": "app_paid_model_restricted",
                "redirect_url": url_for("payment_required"),
            }), 402
        if model["billing_status"] != "free" and data.get("billing_acknowledged") is not True:
            return jsonify({
                "error": "Please confirm that this provider may charge your account.",
                "kind": "billing_confirmation_required",
            }), 402
        if model["source"] == "shared":
            limits = registry.shared_usage_limits(g.current_user.id)
            if limits["account"]["remaining"] <= 0 or limits["site"]["remaining"] <= 0:
                return jsonify({
                    "error": "Shared request quota is exhausted. Select one of your personal media providers.",
                    "kind": "shared_quota",
                }), 429
        try:
            return jsonify(media.generate(g.current_user.id, model_id, data.get("prompt")))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except MediaProviderError as exc:
            db.session.rollback()
            media.record_error(g.current_user.id, model, rate_limited=exc.rate_limited)
            status = 429 if exc.rate_limited else 502
            return jsonify({"error": str(exc)}), status
        except RequestException:
            db.session.rollback()
            media.record_error(g.current_user.id, model)
            return jsonify({"error": "Media provider connection failed. Check its configuration and try again."}), 502

    @app.route("/api/media/jobs/<job_id>")
    @limiter.limit("120 per minute")
    def media_job_status(job_id):
        job = media.get_job(g.current_user.id, job_id)
        if not job:
            return jsonify({"error": "Media job not found"}), 404
        if job.source == "shared" and not is_app_owner(app, g.current_user):
            job_model = next((
                item for item in media.catalog(g.current_user.id)
                if item["source"] == "shared"
                and item["provider_id"] == job.provider_id
                and item["model_id"] == job.model_id
            ), None)
            if job_model and job_model["billing_status"] != "free":
                return jsonify({
                    "error": "Paid or unknown-priced models provided by this app are reserved for the app owner.",
                    "kind": "app_paid_model_restricted",
                    "redirect_url": url_for("payment_required"),
                }), 402
        try:
            return jsonify(media.poll_job(job))
        except MediaProviderError as exc:
            media.record_job_error(job, rate_limited=exc.rate_limited)
            return jsonify({"error": "Could not check the media generation status. Please retry."}), 502
        except RequestException:
            media.record_job_error(job)
            return jsonify({"error": "Could not check the media generation status. Please retry."}), 502

    @app.route("/api/limits")
    @limiter.limit("120 per minute")
    def limits_api():
        """Remaining provider quota per model, as last reported by each provider."""
        return jsonify({"models": registry.model_limits(g.current_user.id)})

    @app.route("/api/usage")
    @limiter.limit("120 per minute")
    def usage_api():
        since = utcnow() - timedelta(days=1)
        shared_values = db.session.query(
            db.func.coalesce(db.func.sum(SharedUsageRecord.requests), 0),
            db.func.coalesce(db.func.sum(SharedUsageRecord.input_tokens), 0),
            db.func.coalesce(db.func.sum(SharedUsageRecord.output_tokens), 0),
            db.func.coalesce(db.func.sum(SharedUsageRecord.estimated_cost), 0),
            db.func.coalesce(db.func.sum(cast(SharedUsageRecord.error, db.Integer)), 0),
            db.func.coalesce(db.func.sum(cast(SharedUsageRecord.rate_limited, db.Integer)), 0),
        ).filter(SharedUsageRecord.user_id == g.current_user.id).one()
        shared_24h_values = db.session.query(
            db.func.coalesce(db.func.sum(SharedUsageRecord.input_tokens), 0),
            db.func.coalesce(db.func.sum(SharedUsageRecord.output_tokens), 0),
        ).filter(
            SharedUsageRecord.user_id == g.current_user.id,
            SharedUsageRecord.created_at >= since,
        ).one()
        site_24h_tokens = db.session.query(
            db.func.coalesce(db.func.sum(SharedUsageRecord.input_tokens), 0)
            + db.func.coalesce(db.func.sum(SharedUsageRecord.output_tokens), 0)
        ).filter(SharedUsageRecord.created_at >= since).scalar()
        custom_values = db.session.query(
            db.func.coalesce(db.func.sum(UsageRecord.requests), 0),
            db.func.coalesce(db.func.sum(UsageRecord.input_tokens), 0),
            db.func.coalesce(db.func.sum(UsageRecord.output_tokens), 0),
            db.func.coalesce(db.func.sum(UsageRecord.errors), 0),
            db.func.coalesce(db.func.sum(UsageRecord.rate_limits), 0),
        ).filter(UsageRecord.user_id == g.current_user.id).one()
        media_values = db.session.query(
            db.func.coalesce(db.func.sum(MediaUsageRecord.requests), 0),
            db.func.coalesce(db.func.sum(MediaUsageRecord.errors), 0),
            db.func.coalesce(db.func.sum(MediaUsageRecord.rate_limits), 0),
        ).filter(MediaUsageRecord.user_id == g.current_user.id).one()
        shared_requests = int(shared_values[0]) + int(shared_values[4])
        custom_requests = int(custom_values[0]) + int(custom_values[3]) + int(media_values[0]) + int(media_values[1])
        return jsonify({
            "shared": {
                "requests": shared_requests,
                "input_tokens": int(shared_values[1]),
                "output_tokens": int(shared_values[2]),
                "estimated_cost": float(shared_values[3]),
                "errors": int(shared_values[4]),
                "rate_limits": int(shared_values[5]),
                "last_24_hours": {
                    "input_tokens": int(shared_24h_values[0]),
                    "output_tokens": int(shared_24h_values[1]),
                    "total_tokens": int(shared_24h_values[0]) + int(shared_24h_values[1]),
                    "site_total_tokens": int(site_24h_tokens),
                },
                "limits": registry.shared_usage_limits(g.current_user.id),
            },
            "personal": {
                "requests": custom_requests,
                "input_tokens": int(custom_values[1]),
                "output_tokens": int(custom_values[2]),
                "estimated_cost": None,
                "errors": int(custom_values[3]) + int(media_values[1]),
                "rate_limits": int(custom_values[4]) + int(media_values[2]),
            },
        })

    def _chat_request():
        data = request.get_json(silent=True) or {}
        messages = data.get("messages", [])
        if not isinstance(messages, list) or not messages:
            return None, (jsonify({"error": "At least one chat message is required"}), 400)
        model_id = data.get("model")
        if not model_id or not isinstance(model_id, str):
            return None, (jsonify({"error": "model is required"}), 400)
        max_tokens = data.get("max_tokens")
        if max_tokens is not None and (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or not 1 <= max_tokens <= 2048
        ):
            return None, (jsonify({"error": "max_tokens must be an integer between 1 and 2048"}), 400)
        return data, None

    def _routing_error_response(exc):
        return jsonify({
            "error": str(exc),
            "kind": exc.kind,
            "fallback_models": exc.fallback_models,
            "retry_after_seconds": exc.retry_after_seconds,
            "redirect_url": url_for("payment_required")
            if exc.kind == "app_paid_model_restricted" else None,
        }), exc.status_code

    @app.route("/api/chat/stream", methods=["POST"])
    @limiter.limit("40 per minute;600 per hour")
    def chat_stream():
        """Stream a reply as newline-delimited JSON events."""
        data, error = _chat_request()
        if error:
            return error
        try:
            model, events = registry.stream(
                g.current_user.id,
                data["model"],
                data["messages"],
                billing_acknowledged=bool(data.get("billing_acknowledged")),
                max_tokens=data.get("max_tokens"),
            )
        except RoutingError as exc:
            return _routing_error_response(exc)
        except Exception:
            app.logger.exception("Streaming chat failed to start for %s", data["model"])
            return jsonify({"error": "The selected provider failed. Check its configuration and try again."}), 502

        def body():
            yield json.dumps({"type": "start", "model_id": model["id"]}) + "\n"
            for event in events:
                yield json.dumps(event) + "\n"

        return Response(
            stream_with_context(body()),
            mimetype="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.route("/api/chat", methods=["POST"])
    @limiter.limit("40 per minute;600 per hour")
    def chat():
        data, error = _chat_request()
        if error:
            return error
        model_id = data["model"]
        messages = data["messages"]
        max_tokens = data.get("max_tokens")
        try:
            return jsonify(registry.complete(
                g.current_user.id,
                model_id,
                messages,
                billing_acknowledged=bool(data.get("billing_acknowledged")),
                max_tokens=max_tokens,
            ))
        except RoutingError as exc:
            return _routing_error_response(exc)
        except Exception:
            app.logger.exception("Chat completion failed for %s", model_id)
            return jsonify({"error": "The selected provider failed. Check its configuration and try again."}), 502

    @app.errorhandler(HTTPException)
    def http_error(exc):
        if not _json_request():
            return exc
        messages = {
            413: "That request is too large. Remove attachments or shorten the conversation.",
            429: "Too many requests. Wait a moment and try again.",
        }
        return jsonify({
            "error": messages.get(exc.code, exc.description or exc.name),
            "kind": "rate_limited" if exc.code == 429 else None,
        }), exc.code

    @app.after_request
    def compress_api_json(response):
        if (
            request.path.startswith("/api/")
            and not response.is_streamed
            and not response.direct_passthrough
            and response.mimetype == "application/json"
            and "gzip" in request.headers.get("Accept-Encoding", "")
            and "Content-Encoding" not in response.headers
        ):
            body = response.get_data()
            if len(body) > 2048:
                response.set_data(gzip.compress(body, compresslevel=6))
                response.headers["Content-Encoding"] = "gzip"
                response.headers.add("Vary", "Accept-Encoding")
        return response

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if app.config.get("APP_ENV") == "production":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.errorhandler(UnsupportedFormatError)
    def unsupported_format(exc):
        return jsonify({"error": str(exc)}), 400

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=app.config.get("APP_ENV") != "production")
