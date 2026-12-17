import json
import math
import time
from datetime import timedelta

import requests

from models import CustomProvider, SharedUsageRecord, UsageRecord, User, db, utcnow
from .access import is_app_owner
from .adapters import ProviderRequestError
from .ratelimits import RateLimitTracker, estimate_tokens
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
        self.limits = RateLimitTracker(app, self.catalog._redis)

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

    # ------------------------------------------------------------ rate limits
    def _sleep(self, seconds):
        time.sleep(seconds)

    def _max_wait(self):
        return float(self.app.config.get("RATE_LIMIT_MAX_WAIT_SECONDS", 20))

    @staticmethod
    def _human_seconds(seconds):
        seconds = int(math.ceil(seconds))
        if seconds < 90:
            return f"{seconds}s"
        if seconds < 5400:
            return f"{round(seconds / 60)} min"
        return f"{round(seconds / 3600, 1)} h"

    def _pace(self, model_key, provider_name, model_id, messages, max_tokens, kind, **error_args):
        """Wait out a short known limit, or refuse early without spending a request."""
        snapshot = self.limits.get(model_key)
        wait = RateLimitTracker.wait_needed(snapshot, estimate_tokens(messages, max_tokens))
        if wait <= 0:
            return
        if wait <= self._max_wait():
            self._sleep(wait)
            return
        daily = bool(snapshot and snapshot.get("daily_exhausted"))
        raise RoutingError(
            f"{provider_name} {'daily quota' if daily else 'rate limit'} for {model_id} is used up; "
            f"it resets in about {self._human_seconds(wait)}. Pick another model or try again later.",
            status_code=429,
            kind=kind,
            retry_after_seconds=int(math.ceil(wait)),
            **error_args,
        )

    def _with_retries(self, model_key, adapter, invoke):
        """Run invoke(); after a short provider rate limit, wait and retry once."""
        for attempt in range(2):
            try:
                result = invoke()
            except ProviderRequestError as exc:
                self.limits.record_failure(model_key, exc)
                retry = exc.retry_after_seconds
                if attempt == 0 and exc.rate_limited and not exc.daily and retry and retry <= self._max_wait():
                    self._sleep(retry)
                    continue
                raise
            self.limits.record_success(model_key, getattr(adapter, "last_rate_limit", None))
            return result

    @staticmethod
    def _sum_usage(first, second):
        if not first:
            return second
        if not second:
            return first
        total = dict(second)
        for key, value in first.items():
            if isinstance(value, (int, float)) and isinstance(total.get(key), (int, float)):
                total[key] += value
        return total

    def _complete(self, model_key, adapter, messages, model_id, max_tokens):
        def invoke(budget):
            args = {"model_id": model_id}
            if budget is not None:
                args["max_tokens"] = budget
            return adapter.chat_completion(messages, **args)

        result = self._with_retries(model_key, adapter, lambda: invoke(max_tokens))
        if max_tokens is not None and not str(result.get("content") or "").strip():
            # Reasoning models can spend a small budget thinking and answer
            # nothing; one retry with room to spare fixes that.
            bigger = min(max(max_tokens * 4, max_tokens + 1024), 4096)
            retry = self._with_retries(model_key, adapter, lambda: invoke(bigger))
            retry["usage"] = self._sum_usage(result.get("usage"), retry.get("usage"))
            result = retry
        return result

    def _failure(self, exc, provider_name, model_id, personal=False, **rate_args):
        """Map an upstream failure to a RoutingError the browser can act on."""
        said = f" {provider_name} said: {exc.detail}" if getattr(exc, "detail", None) else ""
        if isinstance(exc, ProviderRequestError):
            if exc.rate_limited:
                what = "daily quota" if exc.daily else "rate limit"
                retry = exc.retry_after_seconds or (3600 if exc.daily else None)
                return RoutingError(
                    (f"Your personal provider {what} was reached." if personal
                     else f"The shared {provider_name} {what} was reached for {model_id}.") + said,
                    status_code=429,
                    kind="personal_provider_rate_limit" if personal else "provider_rate_limit",
                    retry_after_seconds=retry,
                    **({} if personal else rate_args),
                )
            if exc.too_large:
                return RoutingError(
                    f"{provider_name} refused the request as too large for {model_id}'s limits. "
                    "Shorten the conversation or choose a model with higher limits." + said,
                    status_code=413,
                    kind="provider_request_too_large",
                )
            return RoutingError(
                ("Your personal provider rejected the request" if personal
                 else f"{provider_name} rejected the request") + f" (HTTP {exc.status_code})." + said,
                status_code=502,
                kind="personal_provider_error" if personal else "provider_error",
            )
        if isinstance(exc, requests.Timeout):
            message = f"{provider_name} did not answer in time. Try again or choose a faster model."
        elif isinstance(exc, requests.ConnectionError):
            message = f"{provider_name} could not be reached. Try again in a moment."
        else:
            message = (
                "Your personal provider is temporarily unavailable." if personal
                else f"The shared {provider_name} provider is temporarily unavailable."
            )
        return RoutingError(
            message,
            status_code=502,
            kind="personal_provider_error" if personal else "provider_error",
        )

    def model_limits(self, user_id):
        """Known remaining quota for the models this user can see."""
        own_prefixes = tuple(
            f"custom:{provider.id}:"
            for provider in CustomProvider.query.filter_by(user_id=user_id).all()
        )
        result = {}
        for key, snapshot in self.limits.all().items():
            if key.startswith("shared:") or (own_prefixes and key.startswith(own_prefixes)):
                result[key] = RateLimitTracker.public_view(snapshot)
        return result

    # ------------------------------------------------------------ completions
    def _record_shared(self, user_id, model, requests=0, error=False, rate_limited=False, usage=None):
        usage = usage or {}
        input_tokens = self._token_count(usage, "prompt_tokens", "input_tokens", "inputTokens", "promptTokenCount")
        output_tokens = self._token_count(usage, "completion_tokens", "output_tokens", "outputTokens", "candidatesTokenCount")
        db.session.add(SharedUsageRecord(
            user_id=user_id,
            provider_id=model["provider_id"],
            model_id=model["model_id"],
            requests=requests,
            error=error,
            rate_limited=rate_limited,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost=self._estimated_cost(model, input_tokens, output_tokens) if requests else None,
        ))
        db.session.commit()

    def _record_custom(self, user_id, provider, model_id, requests=0, error=False, rate_limited=False, usage=None):
        usage = usage or {}
        db.session.add(UsageRecord(
            user_id=user_id,
            provider_id=provider.id,
            model_id=model_id,
            requests=requests,
            errors=1 if error else 0,
            rate_limits=1 if rate_limited else 0,
            input_tokens=self._token_count(usage, "prompt_tokens", "input_tokens", "inputTokens", "promptTokenCount"),
            output_tokens=self._token_count(usage, "completion_tokens", "output_tokens", "outputTokens", "candidatesTokenCount"),
        ))
        db.session.commit()

    def _shared_rate_args(self, user_id, model):
        return {"fallback_models": self.fallback_models(user_id), "provider_id": model["provider_id"]}

    def _call_shared(self, user_id, model, messages, billing_acknowledged=False, max_tokens=None):
        self._check_shared_access(user_id, model, billing_acknowledged)
        name = model.get("provider_name") or model["provider_id"]
        self._pace(
            model["id"], name, model["model_id"], messages, max_tokens,
            "provider_rate_limit", **self._shared_rate_args(user_id, model),
        )
        try:
            adapter = self.shared.adapter(model["provider_id"])
            result = self._complete(model["id"], adapter, messages, model["model_id"], max_tokens)
        except Exception as exc:
            limited = isinstance(exc, ProviderRequestError) and exc.rate_limited
            self._record_shared(user_id, model, error=True, rate_limited=limited)
            raise self._failure(
                exc, name, model["model_id"], **self._shared_rate_args(user_id, model),
            ) from exc
        self._record_shared(user_id, model, requests=1, usage=result.get("usage"))
        return result

    def _auto_free_models(self, models):
        free_models = [
            model for model in models
            if model["source"] == "shared" and model["billing_status"] == "free"
        ]
        if not free_models:
            raise RoutingError("No shared models explicitly classified as free are available.")
        # Models with quota left first; known-exhausted ones last.
        now = time.time()
        free_models.sort(key=lambda m: RateLimitTracker.wait_needed(self.limits.get(m["id"]), 0, now) > 0)
        return free_models[:10]

    def _try_auto_free(self, models, attempt):
        last_error = None
        exhausted_providers = set()
        tried = 0
        for model in self._auto_free_models(models):
            if model["provider_id"] in exhausted_providers or tried >= 5:
                continue
            tried += 1
            try:
                return attempt(model)
            except RoutingError as exc:
                if exc.kind == "provider_rate_limit":
                    # Daily quotas (and OpenRouter's account-wide limit) cover
                    # every model of the provider; per-minute limits are per model.
                    if exc.retry_after_seconds and exc.retry_after_seconds >= 3600 or model["provider_id"] == "openrouter":
                        exhausted_providers.add(exc.provider_id)
                    last_error = exc
                    continue
                if exc.kind in {"shared_quota", "provider_request_too_large", "provider_error"}:
                    last_error = exc
                    if exc.kind == "shared_quota":
                        break
                    continue
                raise
        raise last_error

    def complete(self, user_id, registry_model_id, messages, billing_acknowledged=False, max_tokens=None):
        models = self.models_for_user(user_id)
        if registry_model_id == "auto:free":
            return self._try_auto_free(
                models,
                lambda model: self._call_shared(user_id, model, messages, max_tokens=max_tokens),
            )

        if registry_model_id.startswith("shared:"):
            model = next((item for item in models if item["id"] == registry_model_id), None)
            if not model:
                raise RoutingError("The selected shared model is no longer available.", 404, "model_unavailable")
            return self._call_shared(user_id, model, messages, billing_acknowledged, max_tokens)

        if registry_model_id.startswith("custom:"):
            provider, model_id = self._custom_target(user_id, registry_model_id)
            self._pace(
                registry_model_id, provider.name, model_id, messages, max_tokens,
                "personal_provider_rate_limit",
            )
            try:
                adapter = ProviderStore(self.app)._adapter(provider)
                result = self._complete(registry_model_id, adapter, messages, model_id, max_tokens)
            except Exception as exc:
                limited = isinstance(exc, ProviderRequestError) and exc.rate_limited
                self._record_custom(user_id, provider, model_id, error=True, rate_limited=limited)
                raise self._failure(exc, provider.name, model_id, personal=True) from exc
            self._record_custom(user_id, provider, model_id, requests=1, usage=result.get("usage"))
            return result
        raise RoutingError("Invalid model identifier.")

    def _custom_target(self, user_id, registry_model_id):
        parts = registry_model_id.split(":", 2)
        if len(parts) != 3:
            raise RoutingError("Invalid model identifier.")
        _, provider_id, model_id = parts
        provider = CustomProvider.query.filter_by(user_id=user_id, id=provider_id, enabled=True).first()
        if not provider:
            raise RoutingError("Model or provider is unavailable.", 404, "model_unavailable")
        return provider, model_id

    # ------------------------------------------------------------------ streaming
    def stream(self, user_id, registry_model_id, messages, billing_acknowledged=False, max_tokens=None):
        """Open a streaming completion.

        Access checks and the upstream request happen before this returns, so
        they raise RoutingError exactly like complete(). The returned generator
        yields {"type": "delta"|"done"|"error", ...} events and records usage.
        """
        models = self.models_for_user(user_id)
        if registry_model_id == "auto:free":
            return self._try_auto_free(
                models,
                lambda model: self._open_shared_stream(user_id, model, messages, False, max_tokens),
            )
        if registry_model_id.startswith("shared:"):
            model = next((item for item in models if item["id"] == registry_model_id), None)
            if not model:
                raise RoutingError("The selected shared model is no longer available.", 404, "model_unavailable")
            return self._open_shared_stream(user_id, model, messages, billing_acknowledged, max_tokens)
        if registry_model_id.startswith("custom:"):
            provider, model_id = self._custom_target(user_id, registry_model_id)
            return self._open_custom_stream(user_id, provider, model_id, messages, max_tokens)
        raise RoutingError("Invalid model identifier.")

    def _open_shared_stream(self, user_id, model, messages, billing_acknowledged, max_tokens):
        self._check_shared_access(user_id, model, billing_acknowledged)
        name = model.get("provider_name") or model["provider_id"]
        self._pace(
            model["id"], name, model["model_id"], messages, max_tokens,
            "provider_rate_limit", **self._shared_rate_args(user_id, model),
        )

        def record(requests=0, error=False, rate_limited=False, usage=None):
            self._record_shared(user_id, model, requests, error, rate_limited, usage)

        try:
            adapter = self.shared.adapter(model["provider_id"])
            events = self._with_retries(
                model["id"], adapter,
                lambda: adapter.open_stream(messages, model_id=model["model_id"], max_tokens=max_tokens),
            )
        except Exception as exc:
            record(error=True, rate_limited=isinstance(exc, ProviderRequestError) and exc.rate_limited)
            raise self._failure(
                exc, name, model["model_id"], **self._shared_rate_args(user_id, model),
            ) from exc
        return self._relay(events, model, record)

    def _open_custom_stream(self, user_id, provider, model_id, messages, max_tokens):
        model = {"id": f"custom:{provider.id}:{model_id}", "model_id": model_id, "provider_name": provider.name}
        self._pace(model["id"], provider.name, model_id, messages, max_tokens, "personal_provider_rate_limit")

        def record(requests=0, error=False, rate_limited=False, usage=None):
            self._record_custom(user_id, provider, model_id, requests, error, rate_limited, usage)

        try:
            adapter = ProviderStore(self.app)._adapter(provider)
            events = self._with_retries(
                model["id"], adapter,
                lambda: adapter.open_stream(messages, model_id=model_id, max_tokens=max_tokens),
            )
        except Exception as exc:
            record(error=True, rate_limited=isinstance(exc, ProviderRequestError) and exc.rate_limited)
            raise self._failure(exc, provider.name, model_id, personal=True) from exc
        return self._relay(events, model, record)

    def _relay(self, events, model, record):
        def generate():
            usage = {}
            produced = False
            in_think = False
            try:
                for kind, value in events:
                    if kind == "delta":
                        # Hide <think>…</think> reasoning that some models stream inline.
                        text = value
                        if in_think or "<think>" in text:
                            visible = []
                            while text:
                                if in_think:
                                    end = text.find("</think>")
                                    if end < 0:
                                        text = ""
                                        break
                                    in_think = False
                                    text = text[end + len("</think>"):].lstrip("\n")
                                else:
                                    start = text.find("<think>")
                                    if start < 0:
                                        visible.append(text)
                                        break
                                    visible.append(text[:start])
                                    in_think = True
                                    text = text[start + len("<think>"):]
                            text = "".join(visible)
                        if text:
                            produced = True
                            yield {"type": "delta", "text": text}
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
