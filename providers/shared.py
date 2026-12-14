import os

from .anthropic import AnthropicCompatibleAdapter
from .gemini import GeminiCompatibleAdapter
from .openai import OpenAICompatibleAdapter


PROVIDER_SPECS = {
    "groq": {
        "name": "Groq",
        "key_env": "GROQ_API_KEY",
        "base_url": "https://api.groq.com/openai/v1",
        "format": "openai",
        "billing_env": "GROQ_BILLING_STATUS",
    },
    "openrouter": {
        "name": "OpenRouter",
        "key_env": "OPENROUTER_API_KEY",
        "base_url": "https://openrouter.ai/api/v1",
        "format": "openai",
        "billing_env": "OPENROUTER_BILLING_STATUS",
    },
    "gemini": {
        "name": "Google Gemini",
        "key_env": "GEMINI_API_KEY",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "format": "openai",
        "billing_env": "GEMINI_BILLING_STATUS",
    },
    "anthropic": {
        "name": "Anthropic",
        "key_env": "ANTHROPIC_API_KEY",
        "base_url": "https://api.anthropic.com/v1",
        "format": "anthropic",
        "billing_env": "ANTHROPIC_BILLING_STATUS",
    },
}

ADAPTERS = {
    "openai": OpenAICompatibleAdapter,
    "anthropic": AnthropicCompatibleAdapter,
    "gemini": GeminiCompatibleAdapter,
}


class SharedProviders:
    def __init__(self, app):
        self.app = app

    @staticmethod
    def configured_specs():
        return {
            provider_id: spec
            for provider_id, spec in PROVIDER_SPECS.items()
            if os.getenv(spec["key_env"])
        }

    def adapter(self, provider_id):
        spec = PROVIDER_SPECS[provider_id]
        key = os.getenv(spec["key_env"])
        if not key:
            raise ValueError("Shared provider is not configured")
        adapter_type = ADAPTERS[spec["format"]]
        return adapter_type(
            self.app,
            spec["base_url"],
            key,
            {},
            int(self.app.config.get("CUSTOM_PROVIDER_MAX_RESPONSE_BYTES", 5000000)),
        )

    def billing_status(self, provider_id, model):
        pricing = model.get("pricing") or {}
        if pricing:
            try:
                input_price = float(pricing["prompt"])
                output_price = float(pricing["completion"])
                if input_price >= 0 and output_price >= 0:
                    return "free" if input_price == 0 and output_price == 0 else "paid"
            except (KeyError, TypeError, ValueError):
                pass
        configured = os.getenv(PROVIDER_SPECS[provider_id]["billing_env"], "unknown").lower()
        return configured if configured in {"free", "paid", "unknown"} else "unknown"
