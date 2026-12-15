"""Streaming helpers shared by the provider adapters.

`open_stream` methods perform the upstream request and validate its status
*before* returning a generator, so rate limits and rejections surface as
normal errors (and proper HTTP statuses) rather than mid-stream failures.
The generators yield ("delta", text) events and finally one ("usage", dict).
"""
import json

from .adapters import ProviderRequestError, parse_retry_after


def check_stream_response(response):
    if response.status_code == 429:
        response.close()
        raise ProviderRequestError(
            "Provider rate limit reached",
            response.status_code,
            parse_retry_after(response.headers),
        )
    if response.status_code >= 400:
        response.close()
        raise ProviderRequestError("Provider rejected the request", response.status_code)
    if response.status_code >= 300:
        response.close()
        raise ProviderRequestError("Provider redirects are not supported", response.status_code)


def sse_json_events(response, max_bytes):
    """Yield decoded JSON payloads from a server-sent-events response."""
    size = 0
    try:
        for raw_line in response.iter_lines(chunk_size=1024, decode_unicode=False):
            size += len(raw_line) + 1
            if size > max_bytes:
                raise ValueError("The provider response exceeded the size limit")
            if not raw_line or not raw_line.startswith(b"data:"):
                continue
            data = raw_line[5:].strip()
            if data == b"[DONE]":
                return
            try:
                payload = json.loads(data)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(payload, dict):
                yield payload
    finally:
        response.close()
