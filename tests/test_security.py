import dns.exception
import pytest
import requests

import providers.security as provider_security
from providers.security import (
    SafeSession,
    UnsafeEndpointError,
    _PinnedHTTPSConnection,
    is_blocked_ip,
    read_limited_response,
    read_json_response,
    validate_base_url,
)


class FakeAnswer:
    def __init__(self, address):
        self.address = address


class PublicResolver:
    def resolve(self, hostname, record_type, lifetime, search):
        addresses = {
            "A": ["8.8.8.8"],
            "AAAA": ["2001:4860:4860::8888"],
        }
        return [FakeAnswer(value) for value in addresses[record_type]]


class StreamingResponse:
    def __init__(self, chunks, headers=None):
        self.chunks = iter(chunks)
        self.headers = headers or {}
        self.closed = False
        self.read_count = 0

    def iter_content(self, chunk_size):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    def close(self):
        self.closed = True


@pytest.mark.parametrize("address", [
    "127.0.0.1",
    "10.0.0.1",
    "169.254.169.254",
    "100.64.0.1",
    "192.0.2.1",
    "::1",
    "::ffff:169.254.169.254",
])
def test_non_public_ip_ranges_are_blocked(address):
    assert is_blocked_ip(address)


def test_validate_url_rejects_mixed_public_and_private_dns_answers(monkeypatch):
    class MixedResolver:
        def resolve(self, hostname, record_type, lifetime, search):
            return [FakeAnswer("8.8.8.8"), FakeAnswer("10.0.0.4")]

    monkeypatch.setattr(provider_security.dns.resolver, "Resolver", MixedResolver)
    with pytest.raises(UnsafeEndpointError, match="prohibited"):
        validate_base_url("https://provider.example/v1")


def test_safe_https_adapter_pins_the_validated_public_address(monkeypatch):
    monkeypatch.setattr(provider_security.dns.resolver, "Resolver", PublicResolver)
    app = type("TestApp", (), {"config": {"CUSTOM_PROVIDER_HTTP_TIMEOUT": 2}})()
    session = SafeSession(app)
    prepared = requests.Request("GET", "https://provider.example/v1?version=1").prepare()

    pool = session.get_adapter(prepared.url).get_connection_with_tls_context(
        prepared,
        verify=True,
        proxies=None,
        cert=None,
    )

    assert pool.host == "provider.example"
    assert pool.conn_kw["pinned_ip"] == "8.8.8.8"
    assert session.trust_env is False


def test_pinned_connection_uses_validated_ip_but_keeps_hostname_for_tls(monkeypatch):
    connection_args = []
    monkeypatch.setattr(
        provider_security,
        "create_connection",
        lambda address, *args, **kwargs: connection_args.append(address) or object(),
    )
    connection = _PinnedHTTPSConnection(
        "provider.example",
        443,
        pinned_ip="8.8.8.8",
        timeout=1,
    )

    connection._new_conn()

    assert connection_args == [("8.8.8.8", 443)]
    assert connection.host == "provider.example"


def test_dns_resolution_has_a_strict_deadline(monkeypatch):
    class TimedOutResolver:
        def resolve(self, hostname, record_type, lifetime, search):
            raise dns.exception.Timeout()

    monkeypatch.setattr(provider_security.dns.resolver, "Resolver", TimedOutResolver)
    with pytest.raises(UnsafeEndpointError, match="timed out"):
        validate_base_url("https://provider.example/v1")


@pytest.mark.parametrize("url", [
    "http://provider.example/v1",
    "https://provider.example:444/v1",
    "https://user:password@provider.example/v1",
    "https://provider.example/v1?key=value",
])
def test_base_url_rejects_unsupported_transport_options(url):
    with pytest.raises(UnsafeEndpointError):
        validate_base_url(url)


def test_response_body_limit_stops_streaming_and_closes_response():
    response = StreamingResponse([b"ab", b"cd", b"ef"])

    with pytest.raises(ValueError, match="size limit"):
        read_limited_response(response, 3)

    assert response.read_count == 2
    assert response.closed


def test_response_content_length_is_checked_before_reading():
    response = StreamingResponse([b"content"], headers={"Content-Length": "9"})

    with pytest.raises(ValueError, match="size limit"):
        read_limited_response(response, 8)

    assert response.read_count == 0
    assert response.closed


def test_json_response_requires_json_content_type_and_valid_object():
    response = StreamingResponse(
        [b'{"ok": true}'],
        headers={"Content-Type": "application/json"},
    )
    assert read_json_response(response, 100) == {"ok": True}
    assert response.closed

    non_json = StreamingResponse(
        [b"<html></html>"],
        headers={"Content-Type": "text/html"},
    )
    with pytest.raises(ValueError, match="non-JSON"):
        read_json_response(non_json, 100)
    assert non_json.closed


def test_safe_session_disables_redirect_following_and_explicit_proxies(monkeypatch):
    app = type("TestApp", (), {"config": {"CUSTOM_PROVIDER_HTTP_TIMEOUT": 2}})()
    session = SafeSession(app)
    prepared = requests.Request("GET", "https://provider.example/v1").prepare()
    captured = {}

    def fake_send(self, request, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(requests.Session, "send", fake_send)
    session.send(prepared, allow_redirects=True)
    assert captured["allow_redirects"] is False

    with pytest.raises(UnsafeEndpointError, match="Proxy connections"):
        session.send(prepared, proxies={"https": "http://proxy.example"})
