from threading import Lock
from zoneinfo import ZoneInfo
from app.core.models import utcnow
from base64 import b64decode
import json
import os
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
import httpx
from urllib.parse import urlsplit
import time

from app.core.network import MAX_HTML, SourceError
from app.database.store import digest


def queries(position):
    base = position.name.strip()
    refinements = [position.sku, position.model, position.gost, position.manufacturer, position.ktru]
    attrs = [f"{entry.name} {entry.value} {entry.unit or ''}".strip() for entry in position.requirements[:3]]
    return list(dict.fromkeys([base, *[f"{base} {item}" for item in refinements if item],
                               f"{base} {' '.join(attrs)}".strip(), *[f"{base} {suffix}" for suffix in (
                                   "оптом", "производитель", "импортёр", "официальный дистрибьютор", "купить", "цена")]]))


TAVILY_ENDPOINT = "https://api.tavily.com/search"
YANDEX_ENDPOINT = "https://searchapi.api.cloud.yandex.net/v2/web/search"


class Search:
    def __init__(self, store, network, settings):
        self.store = store
        self.allowance_lock = Lock()
        self.allowance = 0
        self.allowance_until = 0.
        self.allowance_failed = False
        self.query_locks = [Lock() for _ in range(32)]
        self.network = network
        self.settings = settings

    @property
    def source(self):
        if os.getenv("TAVILY_API_KEY"):
            return "Tavily"
        if os.getenv("YANDEX_SEARCH_API_KEY") or os.getenv("YANDEX_SEARCH_FOLDER_ID"):
            return "Яндекс Search API"
        if os.getenv("BRAVE_SEARCH_API_KEY"):
            return "Brave Search"
        return "Tavily"

    @property
    def missing_credentials(self):
        if self.source == "Tavily":
            missing = [] if os.getenv("TAVILY_API_KEY") else ["TAVILY_API_KEY"]
        elif self.source == "Яндекс Search API":
            missing = [key for key in ("YANDEX_SEARCH_API_KEY", "YANDEX_SEARCH_FOLDER_ID") if not os.getenv(key)]
        else:
            missing = [] if os.getenv("BRAVE_SEARCH_API_KEY") else ["BRAVE_SEARCH_API_KEY"]
        return f"Нужны настройки: {', '.join(missing)}" if missing else ""

    @property
    def enabled(self):
        return not self.missing_credentials

    def links(self, query):
        with self.query_locks[hash(query) % len(self.query_locks)]:
            return self._links(query)

    def _links(self, query):
        source = self.source
        if self.store.paused(source):
            return []
        if missing := self.missing_credentials:
            self.store.set_source(source, "disabled", missing)
            return []
        count = self.settings.search_results_per_query
        provider, fetch = {
            "Tavily": ("tavily", self.tavily_links),
            "Яндекс Search API": ("yandex", self.yandex_links),
            "Brave Search": ("brave", self.brave_links),
        }[source]
        cache_key = digest(f"{provider}|{query}|{count}")
        cached = self.store.cache_get("search", cache_key)
        if cached is not None:
            return cached
        try:
            for attempt in range(self.settings.network_retries + 1):
                try:
                    limit = self.settings.search_daily_request_limit
                    day = utcnow().astimezone(ZoneInfo(self.settings.timezone)).date().isoformat()
                    if limit and not self.store.reserve_search(provider, day, limit):
                        self.store.set_source(source, "limited", "Достигнут дневной лимит поисковых запросов")
                        return []
                    if provider == "tavily" and self.settings.tavily_plan_only and not self.reserve_tavily_credit():
                        return []
                    values = fetch(query, count)
                    break
                except SourceError as exc:
                    if exc.paused or exc.code not in {500, 502, 503, 504} or attempt == self.settings.network_retries:
                        raise
                    time.sleep(2**attempt)
            links = []
            for value in dict.fromkeys(values):
                parsed = urlsplit(value)
                if parsed.scheme in {"http", "https"} and parsed.hostname and not (parsed.username or parsed.password):
                    links.append(value)
        except SourceError as exc:
            self.store.count("api_errors")
            self.store.set_source(source, "paused" if exc.paused else "error", str(exc))
            return []
        except (ValueError, KeyError, TypeError, AttributeError, ParseError, DefusedXmlException):
            self.store.set_source(source, "error", "Некорректный ответ поискового API")
            return []
        self.store.cache_put("search", cache_key, links, self.settings.search_cache_hours)
        self.store.set_source(source, "ok", "Поиск доступен")
        return links

    def reserve_tavily_credit(self):
        # A basic search costs one credit. Share a small reservation among workers.
        with self.allowance_lock:
            now = time.monotonic()
            if now >= self.allowance_until or (not self.allowance and not self.allowance_failed):
                self.allowance = 0
                try:
                    response = self.network.get("https://api.tavily.com/usage", confidential=True,
                        headers={"Authorization": f"Bearer {os.environ['TAVILY_API_KEY']}"})
                    usage = response.json()["account"]
                    remaining = int(usage["plan_limit"]) - int(usage["plan_usage"])
                    self.allowance = max(0, min(remaining, 8))
                    message = "Кредиты тарифа Tavily исчерпаны"
                except (SourceError, ValueError, KeyError, TypeError):
                    message = "Не удалось проверить остаток кредитов Tavily"
                self.allowance_failed = not self.allowance
                self.allowance_until = now + (300 if self.allowance_failed else 60)
                if self.allowance_failed:
                    self.store.set_source("Tavily", "limited", message)
            if self.allowance:
                self.allowance -= 1
                return True
            return False

    def brave_links(self, query, count):
        url = str(self.network.client.build_request("GET", "https://api.search.brave.com/res/v1/web/search",
                  params={"q": query, "search_lang": "ru", "country": "RU", "count": count}).url)
        response = self.network.get(url, headers={"X-Subscription-Token": os.environ["BRAVE_SEARCH_API_KEY"],
                                                "Accept": "application/json"}, confidential=True)
        return [row["url"] for row in response.json().get("web", {}).get("results", [])
                if isinstance(row, dict) and isinstance(row.get("url"), str)]

    def yandex_links(self, query, count):
        body = {
            "query": {"searchType": "SEARCH_TYPE_RU", "queryText": query[:400]},
            "groupSpec": {"groupMode": "GROUP_MODE_FLAT", "groupsOnPage": str(count), "docsInGroup": "1"},
            "folderId": os.environ["YANDEX_SEARCH_FOLDER_ID"],
            "responseFormat": "FORMAT_XML",
        }
        payload = self.post_json("Яндекс Search API", YANDEX_ENDPOINT, body,
                                 f"Api-Key {os.environ['YANDEX_SEARCH_API_KEY']}")
        xml = fromstring(b64decode(payload["rawData"], validate=True))
        error = xml.find(".//error")
        if error is not None:
            code = error.get("code")
            if code == "15":
                return []
            suffix = f" ({code})" if code and code.isdecimal() and len(code) < 8 else ""
            raise SourceError(f"Яндекс Search API отклонил запрос{suffix}")
        return [item.text.strip() for item in xml.findall(".//doc/url") if item.text][:count]

    def tavily_links(self, query, count):
        body = {"query": query[:400], "search_depth": "basic", "auto_parameters": False, "max_results": count}
        payload = self.post_json("Tavily", TAVILY_ENDPOINT, body, f"Bearer {os.environ['TAVILY_API_KEY']}")
        return [row["url"] for row in payload["results"][:count]
                if isinstance(row, dict) and isinstance(row.get("url"), str)]

    def post_json(self, source, endpoint, body, authorization):
        try:
            host = urlsplit(endpoint).hostname
            with self.network.throttle.slot(host), self.network.client.stream(
                "POST", endpoint, json=body, follow_redirects=False,
                headers={"Authorization": authorization, "Accept": "application/json"},
            ) as response:
                status = response.status_code
                self.network.throttle.feedback(host, status, response.headers.get("Retry-After"))
                if status in {401, 403}:
                    raise SourceError(f"HTTP {status}. Проверьте ключ и права доступа к {source}", status, paused=True)
                if status in {429, 432, 433}:
                    raise SourceError(f"HTTP {status}. Достигнут лимит запросов {source}", status, paused=True)
                if status != 200:
                    raise SourceError(f"HTTP {status} от {source}", status)
                raw = bytearray()
                for packet in response.iter_bytes():
                    if len(raw) + len(packet) > MAX_HTML:
                        raise SourceError(f"Ответ {source} превышает допустимый размер")
                    raw.extend(packet)
        except httpx.RequestError as exc:
            raise SourceError(f"{source}: {type(exc).__name__}") from None
        return json.loads(raw)
