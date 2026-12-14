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


class ProviderRegistry:
    def __init__(self, app):
        self.app = app
        self.shared = SharedProviders(app)
        self.discovery_errors = []
        self.catalog_cache = {}

    def _shared_catalog(self, provider_id):
        ttl = int(self.app.config.get("SHARED_MODEL_CATALOG_TTL", 300))
        cached = self.catalog_cache.get(provider_id)
        if cached and utcnow() - cached["loaded_at"] < timedelta(seconds=ttl):
            return cached["models"]
        models = self.shared.adapter(provider_id).list_models()
        self.catalog_cache[provider_id] = {
            "loaded_at": utcnow(),
            "models": models,
        }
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

    def _call_shared(self, user_id, model, messages, billing_acknowledged=False, max_tokens=None):
        provider_id = model["provider_id"]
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
