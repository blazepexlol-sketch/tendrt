from datetime import datetime
from decimal import Decimal, InvalidOperation
import os
import re
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from app.core.models import DocumentRef, Evidence, Notice, utcnow
from app.core.network import MAX_HTML, SourceError, is_captcha
from app.filters.rules import delivery_region
from app.legal.rules import bidder_requirement, classify_regime

EIS_HOSTS = {"zakupki.gov.ru", "www.zakupki.gov.ru"}
MOSCOW = ZoneInfo("Europe/Moscow")
SECTION_NAMES = {
    "title": ("наименование объекта закупки", "наименование закупки"),
    "nmck": ("начальная (максимальная) цена контракта", "начальная максимальная цена контракта", "нмцк"),
    "customer": ("наименование заказчика", "заказчик"),
    "customer_inn": ("инн заказчика",),
    "published_at": ("дата размещения извещения", "дата и время размещения извещения", "дата публикации"),
    "updated_at": ("дата и время последнего изменения", "дата последнего изменения"),
    "deadline": ("дата и время окончания срока подачи заявок", "дата и время окончания подачи заявок"),
    "method": ("способ определения поставщика (подрядчика, исполнителя)", "способ определения поставщика", "способ закупки"),
    "delivery_address": ("место поставки товара", "место поставки товара, выполнения работы или оказания услуги", "место поставки"),
    "delivery_term": ("срок исполнения контракта", "срок поставки товара", "срок поставки"),
    "payment_terms": ("порядок оплаты", "условия оплаты"),
    "advance_terms": ("размер аванса", "аванс"),
    "bid_security": ("обеспечение заявки", "размер обеспечения заявки"),
    "contract_security": ("обеспечение исполнения контракта", "размер обеспечения исполнения контракта"),
    "warranty_security": ("обеспечение гарантийных обязательств",),
    "warranty": ("требования к гарантии качества товара", "гарантийный срок"),
    "acceptance": ("порядок приемки",),
    "penalties": ("штрафные санкции", "ответственность сторон"),
    "obligations": ("дополнительные обязательства",),
    "participation_notes": ("требования к участникам закупки", "дополнительные требования к участникам закупки"),
    "origin_confirmation_rules": ("подтверждение страны происхождения товара",),
    "_regime": ("национальный режим", "меры национального режима", "преимущество в отношении товаров российского происхождения"),
    "_status": ("статус закупки", "этап закупки"),
    "_subject": ("тип объекта закупки", "вид объекта закупки", "тип закупки"),
    "_smp": ("ограничение участия", "преимущество для смп и сонко"),
}
LABELS = {label: key for key, labels in SECTION_NAMES.items() for label in labels}


def clean(text):
    return " ".join(text.split()).strip(" :").casefold().replace("ё", "е")


def notice_number(url):
    parsed = urlsplit(url)
    if parsed.hostname not in EIS_HOSTS or "/epz/order/notice/" not in parsed.path:
        return None
    for key in ("regNumber", "noticeNumber"):
        value = parse_qs(parsed.query).get(key, [""])[0]
        if re.fullmatch(r"[0-9]{10,25}", value):
            return value
    return None


def listing_links(html, source):
    soup = BeautifulSoup(html, "html.parser")
    links = {}
    next_page = None
    for a in soup.find_all("a", href=True):
        url = urljoin(source, a["href"])
        if urlsplit(url).hostname not in EIS_HOSTS:
            continue
        if number := notice_number(url):
            if number not in links or "common-info" in urlsplit(url).path:
                links[number] = url
        if urlsplit(url).path == urlsplit(source).path and url != source:
            label = clean(a.get_text(" ", strip=True))
            if "next" in a.get("rel", []) or label in {"следующая", "следующая страница", "далее", "»", "›"}:
                next_page = url
    if not links:
        page_text = soup.get_text(" ", strip=True).casefold()
        if not re.search(r"закупки не найдены|ничего не найдено|по вашему запросу ничего не найдено|найдено\s+0\b", page_text):
            raise SourceError("Страница ЕИС не содержит ссылок на извещения и признака пустой выдачи")
    return links, next_page


def labeled_values(soup):
    values = {}
    for elem in soup.find_all(["dt", "th", "td", "label", "span", "div", "p", "strong"]):
        label = clean(elem.get_text(" ", strip=True))
        key = LABELS.get(label)
        sibling = elem.find_next_sibling() if key else None
        if sibling:
            value = " ".join(sibling.get_text(" ", strip=True).split())
            if value and clean(value) not in LABELS and len(value) < 4000:
                values.setdefault(key, (elem.get_text(" ", strip=True), value))
    return values


def parse_date(value):
    if not value:
        return None
    match = re.search(r"(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2})(?::\d{2})?)?", value)
    if match:
        try:
            return datetime.strptime(" ".join(filter(None, match.groups())),
                                     "%d.%m.%Y %H:%M" if match[2] else "%d.%m.%Y").replace(tzinfo=MOSCOW)
        except ValueError:
            return None
    return None


def parse_nmck(text):
    if not text:
        return None
    match = re.search(r"\d[\d\s]*(?:[.,]\d{1,2})?", text)
    if match:
        try:
            return Decimal(re.sub(r"\s+", "", match[0]).replace(",", "."))
        except InvalidOperation:
            pass
    return None


def extract_documents(soup, url):
    items = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(url, a["href"])
        path = urlsplit(href).path.casefold()
        if urlsplit(href).hostname in EIS_HOSTS and (
            "download" in path or re.search(r"\.(pdf|docx?|xlsx?|rar|zip|xml|png|jpe?g|tiff?|txt)$", path)
        ):
            title = a.get_text(" ", strip=True) or a.get("title") or path.rsplit("/", 1)[-1]
            items[href] = DocumentRef(name=title[:250], url=href)
    return list(items.values())


def parse_notice(html, url, documents_html=None):
    number = notice_number(url)
    if not number:
        raise SourceError("Ссылка не является карточкой извещения ЕИС")
    soup = BeautifulSoup(html, "html.parser")
    values = labeled_values(soup)
    stamp = utcnow()
    evidence = {key: Evidence(quote=f"{label}: {value}", document="Извещение ЕИС", url=url, section=label, observed_at=stamp)
                for key, (label, value) in values.items()}
    text = soup.get_text("\n", strip=True)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    status_dict = {"подача заявок": "open", "прием заявок": "open", "прием заявок на участие": "open",
                   "закупка отменена": "cancelled", "отменена": "cancelled", "закупка завершена": "closed",
                   "определение поставщика завершено": "closed", "работа комиссии": "closed"}
    status = status_dict.get(clean(values["_status"][1])) if "_status" in values else None
    if status is None:
        for line in lines:
            if clean(line) in status_dict:
                status = status_dict[clean(line)]
                evidence["status"] = Evidence(quote=line, document="Извещение ЕИС", url=url, section="Статус", observed_at=stamp)
                break
    if status is None and not values:
        raise SourceError("Структура опубликованного извещения ЕИС не распознана")
    get = lambda key: values.get(key, ("", None))[1]
    subject = clean(get("_subject") or "")
    address = get("delivery_address")
    name = get("title")
    if not name and soup.title:
        name = soup.title.get_text(" ", strip=True)
    if not name:
        name = f"Извещение № {number}"
    national_sections = [item for key, item in evidence.items() if key == "_regime"]
    for entry in lines:
        if len(entry) <= 1500 and re.search(r"\b1875\b|российск\w+ происхожд", entry, re.I):
            national_sections.append(Evidence(quote=entry, document="Извещение ЕИС", url=url, section="Национальный режим", observed_at=stamp))
    regime, regime_sources = classify_regime(national_sections)
    extras = {}
    for key, category in (("requires_license", "license"), ("requires_sro", "sro"),
                          ("requires_experience", "experience"), ("smp_sonko", "smp")):
        subset = [item for k, item in evidence.items() if k in {"participation_notes", "_smp"}]
        inferred, source = bidder_requirement(subset, category)
        extras[key] = inferred
        if source:
            evidence[key] = source
    links = extract_documents(soup, url)
    if documents_html:
        links.extend(extract_documents(BeautifulSoup(documents_html, "html.parser"), url))
    method = get("method")
    return Notice(
        number=number, title=name, url=url, law="44-FZ" if re.search(r"\b44\s*[-–]?\s*фз\b", text, re.I) else None,
        nmck=parse_nmck(get("nmck")), status=status or "unknown", method=method,
        price_only=bool(re.search(r"аукцион|запрос котировок", method, re.I)) if method else None,
        deadline=parse_date(get("deadline")) if re.search(r"\d{2}:\d{2}", get("deadline") or "") else None, published_at=parse_date(get("published_at")), updated_at=parse_date(get("updated_at")),
        delivery_region=delivery_region(address), delivery_address=address,
        goods_only=True if subject in {"товар", "поставка товара", "поставка товаров"} else (
            False if subject in {"работа", "услуга", "оказание услуг", "выполнение работ"} else None),
        regime=regime, regime_evidence=regime_sources, documents=list({str(doc.url): doc for doc in links}.values()),
        evidence=evidence, checked_at=stamp, **extras, **{
            key: get(key) for key in ("customer", "customer_inn", "delivery_term", "payment_terms", "advance_terms",
                "bid_security", "contract_security", "warranty_security", "warranty", "acceptance", "penalties",
                "obligations", "participation_notes", "origin_confirmation_rules")
        },
    )


class Eis:
    def __init__(self, network, settings):
        self.network = network
        self.settings = settings

    def _render(self, url):
        from playwright.sync_api import Error as BrowserError, sync_playwright
        browser_bin = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE") or None
        proxy = os.getenv("EIS_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
        browser_proxy = None
        if proxy and proxy != "direct":
            parsed = urlsplit(proxy)
            browser_proxy = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port or 80}"}
            if parsed.username:
                from urllib.parse import unquote
                browser_proxy["username"] = unquote(parsed.username)
                browser_proxy["password"] = unquote(parsed.password or "")
        try:
            with sync_playwright() as agent:
                browser = agent.chromium.launch(executable_path=browser_bin, proxy=browser_proxy)
                context = browser.new_context(locale="ru-RU", timezone_id="Europe/Moscow", accept_downloads=False)
                context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).hostname in EIS_HOSTS
                              and route.request.resource_type not in {"image", "font", "media"} else route.abort())
                page = context.new_page()
                response = page.goto(url, wait_until="domcontentloaded", timeout=int(self.settings.timeout_seconds * 1000))
                html = page.content()
                if len(html.encode()) > MAX_HTML:
                    raise SourceError("Страница ЕИС превышает лимит размера")
                if is_captcha(page.url, html.encode()):
                    raise SourceError("CAPTCHA ЕИС. Продолжите вручную в браузере.", paused=True)
                if response is None or response.status != 200:
                    raise SourceError(f"Браузер ЕИС: HTTP {response.status if response else 'не получен'}")
                return html, page.url
        except BrowserError as exc:
            code = re.search(r"net::ERR_[A-Z_]+", str(exc))
            raise SourceError(f"Браузер ЕИС: {code[0] if code else type(exc).__name__}") from None

    def page(self, url, browser=True):
        if urlsplit(url).hostname not in EIS_HOSTS:
            raise SourceError("Допустимы только адреса ЕИС")
        try:
            response = self.network.get(url, trusted_hosts=EIS_HOSTS)
            return response.text, str(response.url)
        except SourceError as exc:
            if exc.paused or exc.code in {401, 403, 429} or not (browser and self.settings.eis_browser_fallback):
                raise
            return self._render(url)

    def fetch(self, url, documents=True):
        html, actual = self.page(url)
        attachments = None
        if documents:
            soup = BeautifulSoup(html, "html.parser")
            doc_link = next((urljoin(actual, a["href"]) for a in soup.find_all("a", href=True)
                             if clean(a.get_text(" ", strip=True)) in {"документы", "документация", "документы закупки"}
                             and notice_number(urljoin(actual, a["href"])) == notice_number(actual)), None)
            if doc_link:
                attachments, _ = self.page(doc_link)
        return parse_notice(html, actual, attachments)

    def links(self, listing):
        return list(self.iter_links(listing))

    def iter_links(self, listing):
        seen = set()
        result = set()
        url = str(listing)
        while self.settings.eis_listing_page_limit is None or len(seen) < self.settings.eis_listing_page_limit:
            if not url or url in seen or (self.settings.max_notices_per_scan and len(result) >= self.settings.max_notices_per_scan):
                break
            seen.add(url)
            html, actual = self.page(url)
            try:
                links, url = listing_links(html, actual)
            except SourceError:
                if not self.settings.eis_browser_fallback:
                    raise
                html, actual = self._render(url)
                links, url = listing_links(html, actual)
            for number, link in links.items():
                if number not in result:
                    result.add(number)
                    yield link
                    if self.settings.max_notices_per_scan and len(result) >= self.settings.max_notices_per_scan:
                        return
