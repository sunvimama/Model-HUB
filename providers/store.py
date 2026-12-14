import json

from models import CustomProvider, UsageRecord, db, utcnow
from .adapters import UnsupportedFormatError
from .anthropic import AnthropicCompatibleAdapter
from .gemini import GeminiCompatibleAdapter
from .openai import OpenAICompatibleAdapter
from .security import decrypt_credential, encrypt_credential, validate_base_url, UnsafeEndpointError
from cryptography.fernet import InvalidToken


SUPPORTED_FORMATS = {
    "openai": OpenAICompatibleAdapter,
    "anthropic": AnthropicCompatibleAdapter,
    "gemini": GeminiCompatibleAdapter,
}


class ProviderStore:
    def __init__(self, app):
        self.app = app

    def list_providers(self, user_id):
        return CustomProvider.query.filter_by(user_id=user_id).order_by(CustomProvider.created_at.desc()).all()

    def get_provider(self, user_id, provider_id):
        return CustomProvider.query.filter_by(user_id=user_id, id=provider_id).first()

    def _validate_payload(self, data):
        name = (data.get("name") or "").strip()
        base_url = (data.get("base_url") or "").strip()
        api_format = (data.get("api_format") or "").strip().lower()
        if not name:
            raise ValueError("Provider display name is required")
        if not base_url:
            raise ValueError("API base URL is required")
        if api_format not in SUPPORTED_FORMATS:
            raise UnsupportedFormatError("Unsupported API format")
        try:
            validate_base_url(base_url)
        except UnsafeEndpointError as exc:
            raise ValueError(str(exc)) from exc
        if data.get("billing_status", "unknown") not in ("free", "paid", "unknown"):
            raise ValueError("Invalid billing status")
        return name, base_url, api_format

    def _encode_headers(self, headers):
        headers = headers or {}
        if not isinstance(headers, dict) or len(headers) > 32:
            raise ValueError("Custom headers must be a JSON object")
        if any(not isinstance(key, str) or not isinstance(value, str) for key, value in headers.items()):
            raise ValueError("Custom header names and values must be strings")
        if not headers:
            return {}
        encrypted = encrypt_credential(self.app, json.dumps(headers))
        return {"__encrypted_custom_headers__": encrypted}

    def _decode_headers(self, stored_headers):
        if not stored_headers:
            return {}
        encrypted = stored_headers.get("__encrypted_custom_headers__")
        if encrypted:
            try:
                return json.loads(decrypt_credential(self.app, encrypted))
            except (InvalidToken, TypeError, ValueError) as exc:
                raise ValueError("Stored custom headers could not be decrypted") from exc
        return stored_headers

    def create_provider(self, user_id, data):
        name, base_url, api_format = self._validate_payload(data)
        provider = CustomProvider(
            user_id=user_id,
            name=name,
            base_url=base_url,
            api_format=api_format,
            encrypted_api_key=encrypt_credential(self.app, data.get("api_key")),
            custom_headers=self._encode_headers(data.get("custom_headers")),
            models=data.get("models") or [],
            description=data.get("description"),
            input_modalities=data.get("input_modalities") or ["text"],
            output_modalities=data.get("output_modalities") or ["text"],
            context_window=data.get("context_window"),
            streaming_support=bool(data.get("streaming_support", True)),
            pricing=data.get("pricing") or {},
            billing_status=data.get("billing_status") or "unknown",
            billing_acknowledged=bool(data.get("billing_acknowledged", False)),
            enabled=False,
            request_mapping=data.get("request_mapping"),
            response_mapping=data.get("response_mapping"),
        )
        db.session.add(provider)
        db.session.commit()
        return provider

    def update_provider(self, user_id, provider_id, data):
        provider = self.get_provider(user_id, provider_id)
        if not provider:
            return None
        validation_data = {
            "name": data.get("name", provider.name),
            "base_url": data.get("base_url", provider.base_url),
            "api_format": data.get("api_format", provider.api_format),
            "billing_status": data.get("billing_status", provider.billing_status),
        }
        name, base_url, api_format = self._validate_payload(validation_data)
        provider.name = name
        provider.base_url = base_url
        provider.api_format = api_format
        if "api_key" in data:
            if data["api_key"]:
                provider.encrypted_api_key = encrypt_credential(self.app, data["api_key"])
            elif data["api_key"] == "":
                provider.encrypted_api_key = None
        if "custom_headers" in data:
            provider.custom_headers = self._encode_headers(data["custom_headers"])
        provider.models = data.get("models", provider.models)
        provider.description = data.get("description", provider.description)
        provider.input_modalities = data.get("input_modalities", provider.input_modalities)
        provider.output_modalities = data.get("output_modalities", provider.output_modalities)
        provider.context_window = data.get("context_window", provider.context_window)
        provider.streaming_support = bool(data.get("streaming_support", provider.streaming_support))
        provider.pricing = data.get("pricing", provider.pricing)
        provider.billing_status = data.get("billing_status", provider.billing_status)
        provider.billing_acknowledged = bool(data.get("billing_acknowledged", provider.billing_acknowledged))
        if provider.billing_status != "free" and not provider.billing_acknowledged:
            provider.enabled = False
        provider.request_mapping = data.get("request_mapping", provider.request_mapping)
        provider.response_mapping = data.get("response_mapping", provider.response_mapping)
        db.session.commit()
        return provider

    def delete_provider(self, user_id, provider_id):
        provider = self.get_provider(user_id, provider_id)
        if not provider:
            return False
        UsageRecord.query.filter_by(user_id=user_id, provider_id=provider_id).delete(synchronize_session=False)
        db.session.delete(provider)
        db.session.commit()
        return True

    def set_enabled(self, provider, enabled):
        if enabled:
            if provider.billing_status != "free" and not provider.billing_acknowledged:
                raise ValueError("Billing acknowledgement is required before enabling")
            if not provider.models:
                raise ValueError("At least one model is required")
        provider.enabled = enabled
        db.session.commit()
        return provider

    def _adapter(self, provider):
        api_key = decrypt_credential(self.app, provider.encrypted_api_key)
        adapter_class = SUPPORTED_FORMATS.get(provider.api_format)
        if not adapter_class:
            raise UnsupportedFormatError("Unsupported API format")
        return adapter_class(
            self.app,
            provider.base_url,
            api_key,
            self._decode_headers(provider.custom_headers),
            int(self.app.config.get("CUSTOM_PROVIDER_MAX_RESPONSE_BYTES", 5000000)),
        )

    def test_provider(self, provider):
        result = self._adapter(provider).test_connection()
        provider.connection_status = "connected" if result["ok"] else "error"
        provider.last_error = None if result["ok"] else result["error"]
        if result["ok"]:
            provider.last_successful_connection = utcnow()
        db.session.commit()
        return result

    def refresh_models(self, provider):
        adapter = self._adapter(provider)
        models = adapter.list_models()
        provider.models = models
        provider.connection_status = "connected"
        provider.last_successful_connection = utcnow()
        provider.last_error = None
        db.session.commit()
        return {"ok": True, "models": models}

    def discover(self, data):
        api_format = (data.get("api_format") or "").strip().lower()
        base_url = (data.get("base_url") or "").strip()
        if api_format not in SUPPORTED_FORMATS:
            raise UnsupportedFormatError("Unsupported API format")
        validate_base_url(base_url)
        adapter = SUPPORTED_FORMATS[api_format](
            self.app,
            base_url,
            data.get("api_key"),
            data.get("custom_headers") or {},
        )
        return {"ok": True, "models": adapter.list_models()}
