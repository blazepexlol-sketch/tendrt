import ipaddress
import os
import socket
import ssl
import sys
import time
from urllib.parse import urljoin, urlsplit

import httpx
from app.core.throttle import Throttle, retry_seconds

from app.core.settings import Settings

RETRY = {429, 500, 502, 503, 504}
MAX_DOCUMENT = 24 * 1024 * 1024
MAX_HTML = 8 * 1024 * 1024


class SourceError(Exception):
    def __init__(self, message, code=None, paused=False):
        super().__init__(message)
        self.code = code
        self.paused = paused


def public_url(url):
    parsed = urlsplit(str(url))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise SourceError("Требуется публичная ссылка HTTP(S) без учётных данных")
    try:
        if parsed.port not in {None, 80, 443}:
            raise SourceError("Публичный источник должен использовать порт 80 или 443")
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except (OSError, ValueError):
        raise SourceError(f"Имя хоста {parsed.hostname} не разрешается") from None
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise SourceError("Источник разрешается во внутренний адрес")
    return str(url)


def is_captcha(url, content):
    path = urlsplit(str(url)).path.casefold()
    sample = content[:350000].decode("utf-8", errors="ignore").casefold()
    return any(s in path for s in ("/showcaptcha", "/sorry/", "/captcha/")) or any(s in sample for s in (
        'id="captcha-form"', 'id="challenge-form"', "captcha__container", "cf-chl-",
        "verify you are human", "unusual traffic from your computer network",
        "подтвердите, что вы не робот",
        "проверяем, что вы не робот",
    ))


def tls_context():
    cafile = os.getenv("SSL_CERT_FILE")
    if cafile or sys.platform != "darwin":
        return ssl.create_default_context(cafile=cafile or None)

    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


class Network:
    def __init__(self, settings: Settings, channel: str, client=None):
        self.settings = settings
        self.channel = channel
        proxy = os.getenv(f"{channel.upper()}_PROXY") or None
        self.client = client or httpx.Client(proxy=None if proxy == "direct" else proxy,
                                             trust_env=proxy != "direct",
                                             verify=tls_context(),
                                             timeout=settings.timeout_seconds,
                                             headers={"User-Agent": "TenderScanner/1.0", "Accept-Language": "ru,en;q=0.7"})
        self.throttle = Throttle(settings.min_request_interval_seconds)

    def close(self):
        self.client.close()

    def get(self, url, *, limit=MAX_HTML, headers=None, confidential=False, trusted_hosts=(), url_check=None):
        current = str(url)
        for _ in range(6):
            if not confidential and urlsplit(current).hostname not in trusted_hosts:
                public_url(current)
            if url_check is not None:
                url_check(current)
            host = urlsplit(current).hostname
            request_headers = headers if current == str(url) else None
            response = self._get(current, host, limit, request_headers)
            if response.status_code in {301, 302, 303, 307, 308}:
                if confidential or not response.headers.get("location"):
                    raise SourceError("Неожиданное перенаправление", response.status_code)
                current = urljoin(current, response.headers["location"])
                continue
            if is_captcha(current, response.content):
                raise SourceError("CAPTCHA. Источник приостановлен до ручного возобновления", paused=True)
            if response.status_code not in {200, 304}:
                raise SourceError(f"HTTP {response.status_code} от {host}", response.status_code)
            return response
        raise SourceError("Превышено число перенаправлений")

    def _get(self, url, host, limit, headers):
        for attempt in range(self.settings.network_retries + 1):
            try:
                with self.throttle.slot(host), self.client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    self.throttle.feedback(host, status, response.headers.get("Retry-After"))
                    if status in RETRY and attempt < self.settings.network_retries:
                        delay = response.headers.get("Retry-After", "")
                        if retry_seconds(delay) > 30:
                            raise SourceError(f"HTTP {status} от {host}. Повтор не ранее чем через {delay} с", status)
                        time.sleep(max(2 ** attempt, int(delay) if delay.isdigit() else 0))
                        continue
                    declared = response.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > limit:
                        raise SourceError("Ответ превышает лимит размера")
                    body = bytearray()
                    for packet in response.iter_bytes():
                        body.extend(packet)
                        if len(body) > limit:
                            raise SourceError("Ответ превышает лимит размера")
                    decoded_headers = {name: value for name, value in response.headers.items()
                                       if name not in {"content-encoding", "content-length"}}
                    return httpx.Response(status, content=bytes(body), headers=decoded_headers, request=response.request)
            except httpx.RequestError as exc:
                self.throttle.feedback(host, 0)
                if attempt == self.settings.network_retries:
                    raise SourceError(f"{host}: {type(exc).__name__}") from None
                time.sleep(2 ** attempt)
