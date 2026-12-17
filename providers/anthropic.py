from .openai import OpenAICompatibleAdapter
from .security import SafeSession
from .streaming import check_stream_response, sse_json_events


class AnthropicCompatibleAdapter(OpenAICompatibleAdapter):
    def _headers(self):
        result = {"Accept": "application/json", "Content-Type": "application/json"}
        result.update(self.headers)
        if self.api_key:
            result["x-api-key"] = self.api_key
            result.setdefault("anthropic-version", "2023-06-01")
        return result

    def list_models(self):
        data = self._get("models")
        return [
            {"id": item["id"], "display_name": item.get("display_name") or item["id"]}
            for item in data.get("data", [])
            if item.get("id")
        ]

    @staticmethod
    def _anthropic_content(content):
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            raise ValueError("Message content must be text or supported content blocks")
        blocks = []
        for item in content:
            if not isinstance(item, dict):
                raise ValueError("Message content contains an unsupported block")
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                blocks.append({"type": "text", "text": item["text"]})
                continue
            image_url = item.get("image_url", {}).get("url") if item.get("type") == "image_url" else None
            if not isinstance(image_url, str):
                raise ValueError("Message content contains an unsupported block")
            if image_url.startswith("data:"):
                metadata, separator, image_data = image_url.partition(",")
                media_type = metadata[5:].split(";", 1)[0].lower()
                if (
                    not separator
                    or ";base64" not in metadata.lower()
                    or media_type not in {"image/jpeg", "image/png", "image/gif", "image/webp"}
                ):
                    raise ValueError("Image attachment must be a supported base64 data URL")
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": image_data},
                })
            else:
                blocks.append({
                    "type": "image",
                    "source": {"type": "url", "url": image_url},
                })
        return blocks

    def _payload(self, messages, model_id, max_tokens, stream):
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        anthropic_messages = [
            {"role": m["role"], "content": self._anthropic_content(m["content"])}
            for m in messages
            if m["role"] in ("user", "assistant")
        ]
        payload = {
            "model": model_id,
            "messages": anthropic_messages,
            "max_tokens": max_tokens or 1024,
            "stream": stream,
        }
        if system:
            payload["system"] = system
        return payload

    def open_stream(self, messages, model_id=None, max_tokens=None):
        response = SafeSession(self.app).post(
            f"{self.base_url}/messages",
            headers={**self._headers(), "Accept": "text/event-stream"},
            json=self._payload(messages, model_id, max_tokens, True),
        )
        self._remember_limits(response)
        check_stream_response(response)
        return self._stream_events(response)

    def _stream_events(self, response):
        usage = {}
        for event in sse_json_events(response, self.max_bytes):
            kind = event.get("type")
            if kind == "message_start":
                usage.update((event.get("message") or {}).get("usage") or {})
            elif kind == "message_delta":
                usage.update(event.get("usage") or {})
            elif kind == "content_block_delta":
                text = (event.get("delta") or {}).get("text")
                if text:
                    yield "delta", text
        yield "usage", usage

    def chat_completion(self, messages, model_id=None, stream=False, max_tokens=None):
        data = self._post("messages", self._payload(messages, model_id, max_tokens, stream))
        content = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        return {
            "content": content,
            "usage": data.get("usage"),
            "finish_reason": "length" if data.get("stop_reason") == "max_tokens" else data.get("stop_reason"),
        }
