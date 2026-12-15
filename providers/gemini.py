from .adapters import ProviderAdapter, ProviderRequestError, parse_retry_after
from .security import SafeSession, read_json_response, validate_base_url
from .streaming import check_stream_response, sse_json_events


class GeminiCompatibleAdapter(ProviderAdapter):
    def __init__(self, app, base_url, api_key, headers=None, max_bytes=5000000):
        self.app = app
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.headers = headers or {}
        self.max_bytes = max_bytes
        validate_base_url(base_url)

    def list_models(self):
        response = SafeSession(self.app).get(
            f"{self.base_url}/models",
            headers={"Accept": "application/json", "x-goog-api-key": self.api_key, **self.headers},
        )
        if response.status_code >= 400:
            response.close()
            raise ProviderRequestError(
                "Provider rejected the request",
                response.status_code,
                parse_retry_after(response.headers) if response.status_code == 429 else None,
            )
        if response.status_code >= 300:
            response.close()
            raise ProviderRequestError("Provider redirects are not supported", response.status_code)
        data = read_json_response(response, self.max_bytes)
        return [
            {
                "id": item["name"].split("/")[-1],
                "display_name": item.get("displayName") or item["name"],
                "input_modalities": item.get("supportedGenerationMethods", []),
            }
            for item in data.get("models", [])
            if item.get("name")
        ]

    def test_connection(self):
        try:
            return {"ok": True, "models": self.list_models(), "message": "Connection successful"}
        except Exception:
            return {"ok": False, "error": "Connection failed. Check the endpoint and credentials."}

    @staticmethod
    def _gemini_parts(content):
        if isinstance(content, str):
            return [{"text": content}]
        if not isinstance(content, list):
            raise ValueError("Message content must be text or supported content blocks")
        parts = []
        for item in content:
            if not isinstance(item, dict):
                raise ValueError("Message content contains an unsupported block")
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append({"text": item["text"]})
                continue
            image_url = item.get("image_url", {}).get("url") if item.get("type") == "image_url" else None
            if not isinstance(image_url, str) or not image_url.startswith("data:image/"):
                raise ValueError("Gemini image input must be a base64 data URL")
            metadata, separator, image_data = image_url.partition(",")
            media_type = metadata[5:].split(";", 1)[0].lower()
            if (
                not separator
                or ";base64" not in metadata.lower()
                or media_type not in {"image/jpeg", "image/png", "image/gif", "image/webp"}
            ):
                raise ValueError("Image attachment must be a supported base64 data URL")
            parts.append({"inlineData": {"mimeType": media_type, "data": image_data}})
        return parts

    def _payload(self, messages, max_tokens):
        contents = []
        for message in messages:
            if message["role"] == "system":
                continue
            contents.append({
                "role": "user" if message["role"] == "user" else "model",
                "parts": self._gemini_parts(message["content"]),
            })
        payload = {"contents": contents}
        if max_tokens is not None:
            payload["generationConfig"] = {"maxOutputTokens": max_tokens}
        return payload

    def open_stream(self, messages, model_id=None, max_tokens=None):
        response = SafeSession(self.app).post(
            f"{self.base_url}/models/{model_id}:streamGenerateContent?alt=sse",
            headers={"Content-Type": "application/json", "Accept": "text/event-stream", "x-goog-api-key": self.api_key, **self.headers},
            json=self._payload(messages, max_tokens),
        )
        check_stream_response(response)
        return self._stream_events(response)

    def _stream_events(self, response):
        usage = {}
        for event in sse_json_events(response, self.max_bytes):
            usage = event.get("usageMetadata") or usage
            for candidate in event.get("candidates") or []:
                for part in (candidate.get("content") or {}).get("parts") or []:
                    if part.get("text"):
                        yield "delta", part["text"]
        yield "usage", {
            "input_tokens": usage.get("promptTokenCount"),
            "output_tokens": usage.get("candidatesTokenCount"),
        }

    def chat_completion(self, messages, model_id=None, stream=False, max_tokens=None):
        payload = self._payload(messages, max_tokens)
        response = SafeSession(self.app).post(
            f"{self.base_url}/models/{model_id}:generateContent",
            headers={"Content-Type": "application/json", "Accept": "application/json", "x-goog-api-key": self.api_key, **self.headers},
            json=payload,
        )
        if response.status_code >= 400:
            response.close()
            raise ProviderRequestError(
                "Provider rejected the request",
                response.status_code,
                parse_retry_after(response.headers) if response.status_code == 429 else None,
            )
        if response.status_code >= 300:
            response.close()
            raise ProviderRequestError("Provider redirects are not supported", response.status_code)
        data = read_json_response(response, self.max_bytes)
        text = "".join(
            part.get("text", "")
            for candidate in data.get("candidates", [])
            for part in candidate.get("content", {}).get("parts", [])
        )
        return {"content": text, "usage": data.get("usageMetadata")}

    def stream_completion(self, messages, model_id=None):
        return self.chat_completion(messages, model_id=model_id, stream=True)

    def get_model_capabilities(self, model_id=None):
        return {"model_id": model_id, "chat": True, "streaming": True}

    def get_usage_information(self):
        return {}
