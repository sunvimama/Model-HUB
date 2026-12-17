import re

from .adapters import ProviderAdapter, ProviderRequestError, raise_for_provider_status
from .ratelimits import parse_rate_limit_headers
from .security import SafeSession, read_json_response, validate_base_url
from .streaming import check_stream_response, sse_json_events


class OpenAICompatibleAdapter(ProviderAdapter):
    def __init__(self, app, base_url, api_key, headers=None, max_bytes=5000000):
        self.app = app
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.headers = headers or {}
        self.max_bytes = max_bytes
        self.last_rate_limit = None
        validate_base_url(base_url)

    def _headers(self):
        result = {"Accept": "application/json", "Content-Type": "application/json"}
        result.update(self.headers)
        if self.api_key:
            result.setdefault("Authorization", f"Bearer {self.api_key}")
        return result

    def _remember_limits(self, response):
        self.last_rate_limit = parse_rate_limit_headers(response.headers)

    def _get(self, path):
        response = SafeSession(self.app).get(
            f"{self.base_url}/{path.lstrip('/')}",
            headers=self._headers(),
        )
        raise_for_provider_status(response)
        return read_json_response(response, self.max_bytes)

    def _post(self, path, payload):
        response = SafeSession(self.app).post(
            f"{self.base_url}/{path.lstrip('/')}",
            headers=self._headers(),
            json=payload,
        )
        self._remember_limits(response)
        raise_for_provider_status(response)
        return read_json_response(response, self.max_bytes)

    def list_models(self):
        data = self._get("models")
        return [
            {
                "id": item.get("id"),
                "display_name": item.get("name") or item.get("id"),
                "owned_by": item.get("owned_by"),
                "context_window": item.get("context_window"),
                "input_modalities": item.get("architecture", {}).get("input_modalities"),
                "output_modalities": item.get("architecture", {}).get("output_modalities"),
                "pricing": item.get("pricing"),
            }
            for item in data.get("data", [])
            if item.get("id")
        ]

    def test_connection(self):
        try:
            models = self.list_models()
            return {"ok": True, "models": models, "message": "Connection successful"}
        except Exception:
            return {"ok": False, "error": "Connection failed. Check the endpoint and credentials."}

    @staticmethod
    def reasoning_hint(model_id, max_tokens):
        """A low reasoning effort for "thinking" models asked for a short reply.

        Reasoning tokens count against max_tokens, so a thinking model given a
        small budget can spend all of it thinking and return no answer.
        """
        if max_tokens is None or max_tokens > 1024 or not model_id:
            return None
        name = model_id.lower()
        if "gemini-2.5-flash" in name:
            return "none"
        if "gpt-oss" in name or "gemini-2.5-pro" in name or "gemini-3" in name:
            return "low"
        return None

    def chat_completion(self, messages, model_id=None, stream=False, max_tokens=None):
        payload = {"model": model_id, "messages": messages, "stream": stream}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        hint = self.reasoning_hint(model_id, max_tokens)
        if hint:
            payload["reasoning_effort"] = hint
        try:
            data = self._post("chat/completions", payload)
        except ProviderRequestError as exc:
            if not hint or exc.status_code != 400:
                raise
            payload.pop("reasoning_effort")  # this provider/model rejects the hint
            data = self._post("chat/completions", payload)
        choice = (data.get("choices") or [{}])[0]
        return {
            "content": strip_reasoning(choice.get("message", {}).get("content") or ""),
            "usage": data.get("usage"),
            "finish_reason": choice.get("finish_reason"),
        }

    def stream_completion(self, messages, model_id=None):
        return self.chat_completion(messages, model_id=model_id, stream=True)

    def open_stream(self, messages, model_id=None, max_tokens=None):
        payload = {
            "model": model_id,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        url = f"{self.base_url}/chat/completions"
        headers = {**self._headers(), "Accept": "text/event-stream"}
        response = SafeSession(self.app).post(url, headers=headers, json=payload)
        self._remember_limits(response)
        if response.status_code == 400:
            # Some OpenAI-compatible servers reject stream_options; retry without it.
            response.close()
            payload.pop("stream_options")
            response = SafeSession(self.app).post(url, headers=headers, json=payload)
            self._remember_limits(response)
        check_stream_response(response)
        return self._stream_events(response)

    def _stream_events(self, response):
        usage = None
        for event in sse_json_events(response, self.max_bytes):
            if event.get("usage"):
                usage = event["usage"]
            for choice in event.get("choices") or []:
                text = (choice.get("delta") or {}).get("content")
                if text:
                    yield "delta", text
        yield "usage", usage or {}

    def get_model_capabilities(self, model_id=None):
        return {"model_id": model_id, "chat": True, "streaming": True}

    def get_usage_information(self):
        return {}


_THINK_BLOCK = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)


def strip_reasoning(text):
    """Drop <think>…</think> blocks some reasoning models put in the answer."""
    if "<think>" not in text.lower():
        return text
    cleaned = _THINK_BLOCK.sub("", text)
    if "<think>" in cleaned.lower():  # unterminated: the budget ran out mid-thought
        cleaned = cleaned[: cleaned.lower().index("<think>")]
    return cleaned.strip()
