import json
from datetime import timedelta

from models import CustomProvider, SharedUsageRecord, UsageRecord, User, db, utcnow
from .access import is_app_owner
from .adapters import ProviderRequestError
from .shared import PROVIDER_SPECS, SharedProviders
from .store import ProviderStore


class RoutingError(RuntimeError):
    def __init__(
        self,
        message,
        status_code=400,
        kind="routing_error",
        fallback_models=None,
        provider_id=None,
        retry_after_seconds=None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.kind = kind
        self.fallback_models = fallback_models or []
        self.provider_id = provider_id
        self.retry_after_seconds = retry_after_seconds


class CatalogCache:
    """Shared-provider model catalogs, cached in Redis when available.

    The in-process copy is lost whenever the free web service sleeps or
    restarts; the Redis copy is not, so the first visit after idle skips the
    slow upstream model discovery.
    """

    def __init__(self, app):
        self.app = app
        self.local = {}
        self._redis = None
        uri = str(app.config.get("RATELIMIT_STORAGE_URI") or "")
        if uri.startswith(("redis://", "rediss://")):
            try:
                import redis
                self._redis = redis.Redis.from_url(uri, socket_timeout=2, socket_connect_timeout=2)
            except Exception:
                app.logger.warning("Model catalog cache: Redis unavailable, using memory only")

    def get(self, key, ttl):
        cached = self.local.get(key)
        if cached and utcnow() - cached["loaded_at"] < timedelta(seconds=ttl):
            return cached["models"]
        if self._redis is not None:
            try:
                raw = self._redis.get(f"model-hub:catalog:{key}")
                if raw:
                    models = json.loads(raw)
                    self.local[key] = {"loaded_at": utcnow(), "models": models}
                    return models
            except Exception:
                self.app.logger.warning("Model catalog cache read failed")
        return None

    def set(self, key, models, ttl):
        self.local[key] = {"loaded_at": utcnow(), "models": models}
        if self._redis is not None:
            try:
                self._redis.set(f"model-hub:catalog:{key}", json.dumps(models), ex=ttl)
            except Exception:
                self.app.logger.warning("Model catalog cache write failed")


class ProviderRegistry:
    def __init__(self, app):
        self.app = app
        self.shared = SharedProviders(app)
        self.discovery_errors = []
        self.catalog = CatalogCache(app)

    def _shared_catalog(self, provider_id):
        ttl = int(self.app.config.get("SHARED_MODEL_CATALOG_TTL", 1800))
        models = self.catalog.get(provider_id, ttl)
        if models is not None:
            return models
        models = self.shared.adapter(provider_id).list_models()
        self.catalog.set(provider_id, models, ttl)
        return models

    def models_for_user(self, user_id):
        result = []
        errors = []
        for provider_id in self.shared.configured_specs():
            spec = PROVIDER_SPECS[provider_id]
            try:
                for model in self._shared_catalog(provider_id):
                    model_id = model.get("id")
                    if not model_id:
                        continue
                    pricing = model.get("pricing") or {}
                    result.append({
                        "id": f"shared:{provider_id}:{model_id}",
                        "provider_id": provider_id,
                        "provider_name": spec["name"],
                        "model_id": model_id,
                        "display_name": model.get("display_name") or model_id,
                        "billing_status": self.shared.billing_status(provider_id, model),
                        "pricing": pricing,
                        "context_window": model.get("context_window"),
                        "input_modalities": model.get("input_modalities") or ["text"],
                        "output_modalities": model.get("output_modalities") or ["text"],
                        "streaming_support": True,
                        "source": "shared",
                    })
            except Exception:
                errors.append({
                    "provider": spec["name"],
                    "message": "Model discovery failed. Check the server-side provider configuration.",
                })

        for provider in CustomProvider.query.filter_by(user_id=user_id, enabled=True).all():
            for model in provider.models:
                model_id = model.get("id") if isinstance(model, dict) else model
                if not model_id:
                    continue
                result.append({
                    "id": f"custom:{provider.id}:{model_id}",
                    "provider_id": provider.id,
                    "provider_name": provider.name,
                    "model_id": model_id,
                    "display_name": model.get("display_name") if isinstance(model, dict) else model_id,
                    "billing_status": provider.billing_status,
                    "source": "custom",
                    "input_modalities": provider.input_modalities,
                    "output_modalities": provider.output_modalities,
                    "context_window": provider.context_window,
                    "streaming_support": provider.streaming_support,
                    "pricing": provider.pricing,
                })
        self.discovery_errors = errors
        if any(model["source"] == "shared" and model["billing_status"] == "free" for model in result):
            result.insert(0, {
                "id": "auto:free",
                "provider_id": "automatic",
                "provider_name": "Automatic (shared free models)",
                "model_id": "auto:free",
                "display_name": "Automatic — free shared models",
                "billing_status": "free",
                "source": "automatic",
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "streaming_support": True,
            })
        return result

    def fallback_models(self, user_id):
        result = []
        providers = CustomProvider.query.filter_by(user_id=user_id, enabled=True).all()
        for provider in providers:
            for model in provider.models:
                model_id = model.get("id") if isinstance(model, dict) else model
                if model_id:
                    result.append({
                        "id": f"custom:{provider.id}:{model_id}",
                        "provider_id": provider.id,
                        "provider_name": provider.name,
                        "model_id": model_id,
                        "display_name": model.get("display_name") if isinstance(model, dict) else model_id,
                        "billing_status": provider.billing_status,
                        "source": "custom",
                    })
        return result

    def _daily_limit_reached(self, user_id):
        limits = self.shared_usage_limits(user_id)
        return (
            limits["account"]["remaining"] <= 0
            or limits["site"]["remaining"] <= 0
        )

    def shared_usage_limits(self, user_id):
        account_limit = int(self.app.config.get("SHARED_DAILY_REQUEST_LIMIT", 100))
        global_limit = int(self.app.config.get("SHARED_GLOBAL_DAILY_REQUEST_LIMIT", 1000))
        since = utcnow() - timedelta(days=1)
        account_used = (
            db.session.query(db.func.coalesce(db.func.sum(SharedUsageRecord.requests), 0))
            .filter(
                SharedUsageRecord.user_id == user_id,
                SharedUsageRecord.created_at >= since,
                SharedUsageRecord.error.is_(False),
            )
            .scalar()
        )
        global_used = (
            db.session.query(db.func.coalesce(db.func.sum(SharedUsageRecord.requests), 0))
            .filter(
                SharedUsageRecord.created_at >= since,
                SharedUsageRecord.error.is_(False),
            )
            .scalar()
        )
        account_used = int(account_used)
        global_used = int(global_used)
        return {
            "window_hours": 24,
            "account": {
                "used": account_used,
                "limit": account_limit,
                "remaining": max(account_limit - account_used, 0),
            },
            "site": {
                "used": global_used,
                "limit": global_limit,
                "remaining": max(global_limit - global_used, 0),
            },
            "tokens": {
                "measured": "reported by the provider for the last 24 hours",
                "remaining": None,
                "note": "Upstream providers do not expose a common remaining-token quota.",
            },
        }

    @staticmethod
    def _token_count(usage, *keys):
        if not usage:
            return 0
        for key in keys:
            value = usage.get(key)
            if value is not None:
                try:
                    return max(int(value), 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    @staticmethod
    def _estimated_cost(model, input_tokens, output_tokens):
        pricing = model.get("pricing") or {}
        try:
            return (
                float(pricing["prompt"]) * input_tokens
                + float(pricing["completion"]) * output_tokens
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _check_shared_access(self, user_id, model, billing_acknowledged):
        billing_status = model["billing_status"]
        user = db.session.get(User, user_id)
        if billing_status != "free" and not is_app_owner(self.app, user):
            raise RoutingError(
                "Paid or unknown-priced models provided by this app are reserved for the app owner.",
                status_code=402,
                kind="app_paid_model_restricted",
            )
        if billing_status != "free" and not billing_acknowledged:
            raise RoutingError(
                "This shared model is paid or has unknown pricing. Confirm before using it.",
                status_code=402,
                kind="billing_confirmation_required",
            )
        if self._daily_limit_reached(user_id):
            raise RoutingError(
                "Your shared-model daily limit has been reached.",
                status_code=429,
                kind="shared_quota",
                fallback_models=self.fallback_models(user_id),
            )

    def _call_shared(self, user_id, model, messages, billing_acknowledged=False, max_tokens=None):
        provider_id = model["provider_id"]
        self._check_shared_access(user_id, model, billing_acknowledged)
        try:
            completion_args = {"model_id": model["model_id"]}
            if max_tokens is not None:
                completion_args["max_tokens"] = max_tokens
            result = self.shared.adapter(provider_id).chat_completion(messages, **completion_args)
        except ProviderRequestError as exc:
            record = SharedUsageRecord(
                user_id=user_id,
                provider_id=provider_id,
                model_id=model["model_id"],
                requests=0,
                error=True,
                rate_limited=exc.rate_limited,
            )
            db.session.add(record)
            db.session.commit()
            if exc.rate_limited:
                raise RoutingError(
                    "The shared provider quota or rate limit was reached.",
                    status_code=429,
                    kind="provider_rate_limit",
                    fallback_models=self.fallback_models(user_id),
                    provider_id=provider_id,
                    retry_after_seconds=exc.retry_after_seconds,
                ) from exc
            raise RoutingError(
                "The shared provider rejected the request. Try another model or check server configuration.",
                status_code=502,
                kind="provider_error",
            ) from exc
        except Exception as exc:
            db.session.add(SharedUsageRecord(
                user_id=user_id,
                provider_id=provider_id,
                model_id=model["model_id"],
                requests=0,
                error=True,
            ))
            db.session.commit()
            raise RoutingError(
                "The shared provider is temporarily unavailable.",
                status_code=502,
                kind="provider_error",
            ) from exc

        usage = result.get("usage") or {}
        input_tokens = self._token_count(usage, "prompt_tokens", "input_tokens", "inputTokens")
        output_tokens = self._token_count(usage, "completion_tokens", "output_tokens", "outputTokens")
        db.session.add(SharedUsageRecord(
            user_id=user_id,
            provider_id=provider_id,
            model_id=model["model_id"],
            requests=1,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost=self._estimated_cost(model, input_tokens, output_tokens),
        ))
        db.session.commit()
        return result

    def complete(self, user_id, registry_model_id, messages, billing_acknowledged=False, max_tokens=None):
        models = self.models_for_user(user_id)
        if registry_model_id == "auto:free":
            free_models = [
                model for model in models
                if model["source"] == "shared" and model["billing_status"] == "free"
            ][:10]
            if not free_models:
                raise RoutingError("No shared models explicitly classified as free are available.")
            last_error = None
            exhausted_providers = set()
            for model in free_models:
                if model["provider_id"] in exhausted_providers:
                    continue
                try:
                    return self._call_shared(user_id, model, messages, max_tokens=max_tokens)
                except RoutingError as exc:
                    if exc.kind == "provider_rate_limit":
                        exhausted_providers.add(exc.provider_id)
                        last_error = exc
                        continue
                    if exc.kind != "shared_quota":
                        raise
                    last_error = exc
            if last_error:
                raise last_error

        if registry_model_id.startswith("shared:"):
            model = next((item for item in models if item["id"] == registry_model_id), None)
            if not model:
                raise RoutingError("The selected shared model is no longer available.", 404, "model_unavailable")
            return self._call_shared(
                user_id,
                model,
                messages,
                billing_acknowledged,
                max_tokens,
            )

        if registry_model_id.startswith("custom:"):
            parts = registry_model_id.split(":", 2)
            if len(parts) != 3:
                raise RoutingError("Invalid model identifier.")
            _, provider_id, model_id = parts
            provider = CustomProvider.query.filter_by(
                user_id=user_id,
                id=provider_id,
                enabled=True,
            ).first()
            if not provider:
                raise RoutingError("Model or provider is unavailable.", 404, "model_unavailable")
            try:
                completion_args = {"model_id": model_id}
                if max_tokens is not None:
                    completion_args["max_tokens"] = max_tokens
                result = ProviderStore(self.app)._adapter(provider).chat_completion(messages, **completion_args)
            except ProviderRequestError as exc:
                db.session.add(UsageRecord(
                    user_id=user_id,
                    provider_id=provider.id,
                    model_id=model_id,
                    requests=0,
                    errors=1,
                    rate_limits=1 if exc.rate_limited else 0,
                ))
                db.session.commit()
                raise RoutingError(
                    "Your personal provider rate limit was reached." if exc.rate_limited else "Your personal provider rejected the request.",
                    status_code=429 if exc.rate_limited else 502,
                    kind="personal_provider_rate_limit" if exc.rate_limited else "personal_provider_error",
                    retry_after_seconds=exc.retry_after_seconds,
                ) from exc
            except Exception as exc:
                db.session.add(UsageRecord(
                    user_id=user_id,
                    provider_id=provider.id,
                    model_id=model_id,
                    requests=0,
                    errors=1,
                ))
                db.session.commit()
                raise RoutingError(
                    "Your personal provider is temporarily unavailable.",
                    status_code=502,
                    kind="personal_provider_error",
                ) from exc
            usage = result.get("usage") or {}
            db.session.add(UsageRecord(
                user_id=user_id,
                provider_id=provider.id,
                model_id=model_id,
                requests=1,
                input_tokens=self._token_count(usage, "prompt_tokens", "input_tokens", "inputTokens"),
                output_tokens=self._token_count(usage, "completion_tokens", "output_tokens", "outputTokens"),
            ))
            db.session.commit()
            return result
        raise RoutingError("Invalid model identifier.")

    # ------------------------------------------------------------------ streaming
    def stream(self, user_id, registry_model_id, messages, billing_acknowledged=False, max_tokens=None):
        """Open a streaming completion.

        Access checks and the upstream request happen before this returns, so
        they raise RoutingError exactly like complete(). The returned generator
        yields {"type": "delta"|"done"|"error", ...} events and records usage.
        """
        models = self.models_for_user(user_id)
        if registry_model_id == "auto:free":
            free_models = [
                model for model in models
                if model["source"] == "shared" and model["billing_status"] == "free"
            ][:10]
            if not free_models:
                raise RoutingError("No shared models explicitly classified as free are available.")
            last_error = None
            exhausted_providers = set()
            for model in free_models:
                if model["provider_id"] in exhausted_providers:
                    continue
                try:
                    return self._open_shared_stream(user_id, model, messages, False, max_tokens)
                except RoutingError as exc:
                    if exc.kind == "provider_rate_limit":
                        exhausted_providers.add(exc.provider_id)
                        last_error = exc
                        continue
                    if exc.kind != "shared_quota":
                        raise
                    last_error = exc
            raise last_error
        if registry_model_id.startswith("shared:"):
            model = next((item for item in models if item["id"] == registry_model_id), None)
            if not model:
                raise RoutingError("The selected shared model is no longer available.", 404, "model_unavailable")
            return self._open_shared_stream(user_id, model, messages, billing_acknowledged, max_tokens)
        if registry_model_id.startswith("custom:"):
            parts = registry_model_id.split(":", 2)
            if len(parts) != 3:
                raise RoutingError("Invalid model identifier.")
            _, provider_id, model_id = parts
            provider = CustomProvider.query.filter_by(user_id=user_id, id=provider_id, enabled=True).first()
            if not provider:
                raise RoutingError("Model or provider is unavailable.", 404, "model_unavailable")
            return self._open_custom_stream(user_id, provider, model_id, messages, max_tokens)
        raise RoutingError("Invalid model identifier.")

    def _open_shared_stream(self, user_id, model, messages, billing_acknowledged, max_tokens):
        provider_id = model["provider_id"]
        self._check_shared_access(user_id, model, billing_acknowledged)

        def record(requests=0, error=False, rate_limited=False, usage=None):
            usage = usage or {}
            input_tokens = self._token_count(usage, "prompt_tokens", "input_tokens", "inputTokens")
            output_tokens = self._token_count(usage, "completion_tokens", "output_tokens", "outputTokens")
            db.session.add(SharedUsageRecord(
                user_id=user_id,
                provider_id=provider_id,
                model_id=model["model_id"],
                requests=requests,
                error=error,
                rate_limited=rate_limited,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=self._estimated_cost(model, input_tokens, output_tokens) if requests else None,
            ))
            db.session.commit()

        try:
            events = self.shared.adapter(provider_id).open_stream(
                messages, model_id=model["model_id"], max_tokens=max_tokens,
            )
        except ProviderRequestError as exc:
            record(error=True, rate_limited=exc.rate_limited)
            if exc.rate_limited:
                raise RoutingError(
                    "The shared provider quota or rate limit was reached.",
                    status_code=429,
                    kind="provider_rate_limit",
                    fallback_models=self.fallback_models(user_id),
                    provider_id=provider_id,
                    retry_after_seconds=exc.retry_after_seconds,
                ) from exc
            raise RoutingError(
                "The shared provider rejected the request. Try another model or check server configuration.",
                status_code=502,
                kind="provider_error",
            ) from exc
        except Exception as exc:
            record(error=True)
            raise RoutingError(
                "The shared provider is temporarily unavailable.", status_code=502, kind="provider_error",
            ) from exc
        return self._relay(events, model, record)

    def _open_custom_stream(self, user_id, provider, model_id, messages, max_tokens):
        model = {"id": f"custom:{provider.id}:{model_id}", "model_id": model_id, "provider_name": provider.name}

        def record(requests=0, error=False, rate_limited=False, usage=None):
            usage = usage or {}
            db.session.add(UsageRecord(
                user_id=user_id,
                provider_id=provider.id,
                model_id=model_id,
                requests=requests,
                errors=1 if error else 0,
                rate_limits=1 if rate_limited else 0,
                input_tokens=self._token_count(usage, "prompt_tokens", "input_tokens", "inputTokens"),
                output_tokens=self._token_count(usage, "completion_tokens", "output_tokens", "outputTokens"),
            ))
            db.session.commit()

        try:
            events = ProviderStore(self.app)._adapter(provider).open_stream(
                messages, model_id=model_id, max_tokens=max_tokens,
            )
        except ProviderRequestError as exc:
            record(error=True, rate_limited=exc.rate_limited)
            raise RoutingError(
                "Your personal provider rate limit was reached." if exc.rate_limited else "Your personal provider rejected the request.",
                status_code=429 if exc.rate_limited else 502,
                kind="personal_provider_rate_limit" if exc.rate_limited else "personal_provider_error",
                retry_after_seconds=exc.retry_after_seconds,
            ) from exc
        except Exception as exc:
            record(error=True)
            raise RoutingError(
                "Your personal provider is temporarily unavailable.", status_code=502, kind="personal_provider_error",
            ) from exc
        return self._relay(events, model, record)

    def _relay(self, events, model, record):
        def generate():
            usage = {}
            produced = False
            try:
                for kind, value in events:
                    if kind == "delta":
                        produced = True
                        yield {"type": "delta", "text": value}
                    elif kind == "usage":
                        usage = value or {}
            except Exception:
                self.app.logger.exception("Streaming completion failed mid-stream")
                record(requests=1 if produced else 0, error=not produced, usage=usage)
                yield {"type": "error", "error": "The provider stopped responding. The partial answer was kept."}
                return
            record(requests=1, usage=usage)
            yield {"type": "done", "model_id": model["id"], "usage": usage}
        return model, generate()
