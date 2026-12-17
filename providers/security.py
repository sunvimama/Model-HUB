import ipaddress
import json
import os
import time
from urllib.parse import urlparse

import dns.exception
import dns.resolver
import requests
from cryptography.fernet import Fernet
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.util.connection import create_connection


class UnsafeEndpointError(ValueError):
    pass


DNS_RESOLUTION_TIMEOUT_SECONDS = 2


def get_cipher(app=None):
    key = os.getenv("CREDENTIAL_MASTER_KEY")
    if app is not None:
        key = app.config.get("CREDENTIAL_MASTER_KEY") or key
    if not key:
        if app is not None and app.config.get("TESTING"):
            key = "j9uJ--3Y4VfqHDjo_40DvlYNO320oQ2xyCodmIec5iw="
        else:
            raise RuntimeError("CREDENTIAL_MASTER_KEY is required")
    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except Exception as exc:
        raise RuntimeError("CREDENTIAL_MASTER_KEY must be a valid Fernet key") from exc


credential_cipher = None


def encrypt_credential(app, api_key):
    if not api_key:
        return None
    cipher = get_cipher(app)
    return cipher.encrypt(api_key.encode("utf-8")).decode("ascii")


def decrypt_credential(app, encrypted_api_key):
    if not encrypted_api_key:
        return None
    cipher = get_cipher(app)
    return cipher.decrypt(encrypted_api_key.encode("ascii")).decode("utf-8")


def is_blocked_ip(ip_text):
    ip = ipaddress.ip_address(ip_text)
    mapped_ip = ip.ipv4_mapped if ip.version == 6 else None
    return not ip.is_global or bool(mapped_ip and not mapped_ip.is_global)


def _validate_url(url, allow_query):
    if not isinstance(url, str):
        raise UnsafeEndpointError("A valid HTTPS URL is required")
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise UnsafeEndpointError("HTTPS is required")
    if not parsed.hostname:
        raise UnsafeEndpointError("A valid hostname is required")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeEndpointError("A supported port is required") from exc
    if port and port not in (443, 8443):
        raise UnsafeEndpointError("Only ports 443 and 8443 are supported")
    if parsed.username or parsed.password:
        raise UnsafeEndpointError("Credentials in URLs are not allowed")
    if parsed.fragment or (parsed.query and not allow_query):
        raise UnsafeEndpointError("Query parameters and fragments are not allowed in API base URLs")

    resolver = dns.resolver.Resolver()
    deadline = time.monotonic() + DNS_RESOLUTION_TIMEOUT_SECONDS
    addresses = set()
    timed_out = False
    for record_type in ("A", "AAAA"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        try:
            answers = resolver.resolve(
                parsed.hostname,
                record_type,
                lifetime=remaining,
                search=False,
            )
        except dns.resolver.NoAnswer:
            continue
        except dns.exception.Timeout:
            timed_out = True
            continue
        except dns.exception.DNSException as exc:
            raise UnsafeEndpointError("The hostname could not be resolved") from exc
        for answer in answers:
            addresses.add(answer.address)
    if timed_out and not addresses:
        raise UnsafeEndpointError("The hostname resolution timed out")
    if not addresses:
        raise UnsafeEndpointError("The hostname did not resolve")
    for address in addresses:
        try:
            blocked = is_blocked_ip(address)
        except ValueError as exc:
            raise UnsafeEndpointError("The hostname resolved to an invalid address") from exc
        if blocked:
            raise UnsafeEndpointError("The hostname resolves to a prohibited network")
    return parsed, addresses


def validate_base_url(url):
    return _validate_url(url, allow_query=False)


class _PinnedHTTPSConnection(HTTPSConnection):
    def __init__(self, *args, pinned_ip, **kwargs):
        self.pinned_ip = pinned_ip
        super().__init__(*args, **kwargs)

    def _new_conn(self):
        try:
            return create_connection(
                (self.pinned_ip, self.port),
                self.timeout,
                source_address=self.source_address,
                socket_options=self.socket_options,
            )
        except OSError as exc:
            raise NewConnectionError(self, "Could not connect to the validated provider address") from exc


class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PinnedHTTPSConnection

    def __init__(self, host, port=None, *, pinned_ip, **kwargs):
        super().__init__(host, port, pinned_ip=pinned_ip, **kwargs)


class _SafeHTTPSAdapter(HTTPAdapter):
    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        if select_proxy(request.url, proxies):
            raise UnsafeEndpointError("Proxy connections are not supported for custom providers")
        parsed, addresses = _validate_url(request.url, allow_query=True)
        host_params, pool_kwargs = self.build_connection_pool_key_attributes(
            request,
            verify,
            cert,
        )
        pinned_ip = sorted(
            addresses,
            key=lambda address: (ipaddress.ip_address(address).version, address),
        )[0]
        return _PinnedHTTPSConnectionPool(
            host_params["host"],
            host_params.get("port") or parsed.port or 443,
            pinned_ip=pinned_ip,
            **pool_kwargs,
        )


def read_limited_response(response, max_bytes):
    try:
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except (TypeError, ValueError) as exc:
                raise ValueError("The provider returned an invalid response size") from exc
            if declared_size < 0 or declared_size > max_bytes:
                raise ValueError("The provider response exceeded the size limit")
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            size += len(chunk)
            if size > max_bytes:
                raise ValueError("The provider response exceeded the size limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        response.close()


def read_json_response(response, max_bytes):
    content_type = response.headers.get("Content-Type", "").lower()
    if not (
        content_type.startswith("application/json")
        or "+json" in content_type.split(";", 1)[0]
    ):
        response.close()
        raise ValueError("The provider returned a non-JSON response")
    try:
        body = read_limited_response(response, max_bytes)
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("The provider returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("The provider returned an unsupported response")
    return data


class SafeSession(requests.Session):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.trust_env = False
        self.max_redirects = 0
        self.mount("https://", _SafeHTTPSAdapter())

    def request(self, method, url, **kwargs):
        # (connect, read): connecting should be quick, but a non-streamed
        # completion sends nothing until the model has finished writing.
        kwargs.setdefault(
            "timeout",
            (
                float(self.app.config.get("CUSTOM_PROVIDER_HTTP_TIMEOUT", 10)),
                float(self.app.config.get("PROVIDER_READ_TIMEOUT", 120)),
            ),
        )
        kwargs.setdefault("stream", True)
        return super().request(method, url, **kwargs)

    def send(self, request, **kwargs):
        if select_proxy(request.url, kwargs.get("proxies")):
            raise UnsafeEndpointError("Proxy connections are not supported for custom providers")
        kwargs["allow_redirects"] = False
        return super().send(request, **kwargs)
