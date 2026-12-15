"""Client for the authenticated EIS getDocsIP service."""
from datetime import datetime, timedelta
from io import BytesIO
import re
import stat
from decimal import Decimal, InvalidOperation
import time
from urllib.parse import urlsplit
from uuid import uuid4
from xml.etree import ElementTree as XML
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
import httpx
from pydantic import ValidationError

from app.core.models import DocumentRef, Evidence, Notice, Position, Requirement
from app.core.network import MAX_DOCUMENT, MAX_HTML, SourceError
from app.core.settings import DATA
from app.filters.rules import delivery_region
from app.legal.rules import classify_regime
from app.sources.eis import EIS_HOSTS, notice_number, parse_nmck

HOST = "int.zakupki.gov.ru"
ENDPOINT = f"https://{HOST}/eis-integration/services/getDocsIP"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
SERVICE = "http://zakupki.gov.ru/fz44/get-docs-ip/ws"
TOKEN_HEADER = "individualPerson_token"
MOSCOW = ZoneInfo("Europe/Moscow")
NOTICE_TYPES = ("epNotificationEF2020", "epNotificationEZK2020", "epNotificationEOK2020")
ARCHIVE_LIMIT = 4 * MAX_DOCUMENT


def token_from_disk():
    path = DATA / ".eis-token"
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise SourceError("Ограничьте доступ к файлу токена ЕИС: chmod 600 data/.eis-token")
        token = path.read_text().strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise SourceError("Не удалось прочитать локальный токен ЕИС") from None
    if not re.fullmatch(r"[!-~]{1,2048}", token):
        raise SourceError("Локальный токен ЕИС пуст или содержит недопустимые символы")
    return token


def child_text(node, path):
    return node.findtext(path, default="").strip() or None


def date_value(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    return result if result.tzinfo else result.replace(tzinfo=MOSCOW)


def parse_xml(body):
    try:
        root = fromstring(body)
    except (XML.ParseError, DefusedXmlException):
        raise SourceError("API ЕИС вернул некорректный XML") from None
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    return root


def product_requirements(item, url):
    requirements = []
    operators = {"greaterOrEqual": "ge", "greater": "gt", "lessOrEqual": "le", "less": "lt"}
    for field in item.findall("KTRU/characteristics/*") + item.findall("OKPD2/characteristics/*"):
        name = child_text(field, "name")
        values = field.findall("values/value")
        if not name or len(values) != 1:
            continue
        value = values[0]
        text = child_text(value, "qualityDescription")
        if text:
            evidence = Evidence(quote=f"{name}: {text}"[:4000], document="Извещение ЕИС (XML)", url=url)
            requirements.append(Requirement(name=name, operator="eq", value=text, evidence=evidence))
            continue
        unit = child_text(value, "OKEI/nationalCode")
        for bound, notation in (("min", "minMathNotation"), ("max", "maxMathNotation")):
            amount = child_text(value, f"rangeSet/valueRange/{bound}")
            operator = operators.get(child_text(value, f"rangeSet/valueRange/{notation}"))
            if amount and operator:
                evidence = Evidence(quote=f"{name}: {operator} {amount} {unit or ''}"[:4000],
                                    document="Извещение ЕИС (XML)", url=url)
                requirements.append(Requirement(name=name, operator=operator, value=amount, unit=unit,
                                                evidence=evidence))
    return requirements


def product_positions(products, url):
    positions = {}
    for item in products:
        key = child_text(item, "sid")
        name = child_text(item, "name")
        unit = child_text(item, "OKEI/nationalCode") or child_text(item, "OKEI/name")
        amount = child_text(item, "quantity/value") or child_text(item, "quantity")
        if not (key and name and unit and amount):
            continue
        try:
            quantity = Decimal(amount.replace(",", "."))
        except InvalidOperation:
            continue
        if not quantity.is_finite() or quantity <= 0:
            continue
        evidence = Evidence(quote=f"{name} · {amount} {unit}"[:4000], document="Извещение ЕИС (XML)",
                            url=url, section="Объект закупки")
        positions[key] = Position(key=key, name=name, unit=unit, quantity=quantity, evidence=evidence,
                                  okpd2=child_text(item, "OKPD2/OKPDCode"),
                                  ktru=child_text(item, "KTRU/code"), requirements=product_requirements(item, url))
    return list(positions.values())


def parse_notice_xml(node):
    number = child_text(node, "commonInfo/purchaseNumber") or child_text(node, "purchaseNumber")
    title = child_text(node, "commonInfo/purchaseObjectInfo") or child_text(node, "purchaseObjectInfo")
    if not number or not re.fullmatch(r"[0-9]{19}", number) or not title:
        return None
    method_path = {"epNotificationEF2020": "ea20", "epNotificationEZK2020": "zk20",
                   "epNotificationEOK2020": "ok20"}.get(node.tag, "ea20")
    url = f"https://zakupki.gov.ru/epz/order/notice/{method_path}/view/common-info.html?regNumber={number}"
    reported_url = child_text(node, "commonInfo/href") or child_text(node, "href")
    if reported_url and notice_number(reported_url) == number:
        url = reported_url
    address = child_text(node, ".//deliveryPlaceInfo/deliveryPlace") or child_text(node, ".//deliveryPlace")
    deadline_text = (child_text(node, ".//collectingInfo/endDT") or
                     child_text(node, ".//collecting/collectingEndDate"))
    deadline = date_value(deadline_text)
    published = date_value(child_text(node, "commonInfo/publishDTInEIS") or
                           child_text(node, "commonInfo/publishDT") or child_text(node, "publishDT"))
    updated = date_value(child_text(node, "commonInfo/updateDT") or child_text(node, "updateDT"))
    price = child_text(node, ".//customerRequirementsInfo/maxPrice") or child_text(node, ".//maxPrice")
    evidence = {
        key: Evidence(quote=value[:4000], document="Извещение ЕИС (XML)", url=url)
        for key, value in {"title": title, "nmck": price, "deadline": deadline_text, "delivery_address": address}.items()
        if value
    }
    national = [Evidence(quote=value[:4000], document="Извещение ЕИС (XML)", url=url)
                for item in node.findall(".//preferenseInfo") + node.findall(".//restrictionInfo")
                if (value := " ".join(text.strip() for text in item.itertext() if text.strip()))]
    regime, regime_sources = classify_regime(national)
    documents = {}
    for item in node.findall(".//attachmentInfo") + node.findall(".//attachment"):
        link = child_text(item, "url")
        name = child_text(item, "fileName")
        if link and name and urlsplit(link).hostname in EIS_HOSTS and urlsplit(link).scheme == "https":
            documents[link] = DocumentRef(name=name, url=link)
    objects = node.findall(".//purchaseObjectsInfo//purchaseObject")
    types = {child_text(item, "type") for item in objects}
    products = [item for item in objects if child_text(item, "type") == "PRODUCT"]
    goods_only = True if types == {"PRODUCT"} else False if types & {"WORK", "SERVICE"} else None
    positions = product_positions(products, url)
    status = "closed" if deadline and deadline <= datetime.now(MOSCOW) else "unknown"
    return Notice(number=number, title=title, url=url, law="44-FZ", nmck=parse_nmck(price),
                  published_at=published, updated_at=updated, deadline=deadline, status=status,
                  delivery_address=address, delivery_region=delivery_region(address or ""),
                  goods_only=goods_only, positions=positions,
                  position_count_hint=len(products),
                  positions_complete=goods_only is True and bool(products) and len(positions) == len(products),
                  customer=child_text(node, "purchaseResponsibleInfo/responsibleOrgInfo/fullName")
                  or child_text(node, ".//purchaseResponsible/responsibleOrg/fullName"),
                  customer_inn=child_text(node, "purchaseResponsibleInfo/responsibleOrgInfo/INN")
                  or child_text(node, ".//purchaseResponsible/responsibleOrg/INN"),
                  method=child_text(node, "commonInfo/placingWay/name"),
                  regime=regime, regime_evidence=regime_sources, documents=list(documents.values()), evidence=evidence)


from concurrent.futures import ThreadPoolExecutor
from app.core.throttle import Throttle, retry_seconds


class EisApi:
    def __init__(self, client, token, throttle=None):
        self.throttle = throttle or Throttle(.75)
        self.client = client
        self.token = token

    def request(self, method, url, limit, **kwargs):
        for attempt in range(3):
            try:
                status, body = self._request(method, url, limit, **kwargs)
                if status not in {500,502,503,504} or attempt == 2:
                    return status, body
            except SourceError as exc:
                if exc.code != 0 or attempt == 2:
                    raise
            time.sleep(2**attempt)

    def _request(self, method, url, limit, **kwargs):
        try:
            with self.throttle.slot(HOST), self.client.stream(method, url, follow_redirects=False, **kwargs) as response:
                self.throttle.feedback(HOST, response.status_code, response.headers.get("Retry-After"))
                if retry_seconds(response.headers.get("Retry-After")) > 30:
                    raise SourceError("ЕИС запросила отложить повторное обращение", response.status_code)
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > limit:
                        raise SourceError("Ответ API ЕИС превышает допустимый размер")
                    body.extend(chunk)
                return response.status_code, bytes(body)
        except httpx.RequestError as exc:
            self.throttle.feedback(HOST, 0)
            raise SourceError(f"API ЕИС: {type(exc).__name__} при обращении к {HOST}", 0) from None

    def archive_urls(self, operation, selection):
        envelope = XML.Element(f"{{{SOAP}}}Envelope")
        header = XML.SubElement(envelope, f"{{{SOAP}}}Header")
        XML.SubElement(header, TOKEN_HEADER).text = self.token
        body = XML.SubElement(envelope, f"{{{SOAP}}}Body")
        request = XML.SubElement(body, f"{{{SERVICE}}}{operation}Request")
        index = XML.SubElement(request, "index")
        for key, value in {"id": str(uuid4()), "createDateTime": datetime.now(MOSCOW).isoformat(timespec="seconds"),
                           "mode": "PROD"}.items():
            XML.SubElement(index, key).text = value
        params = XML.SubElement(request, "selectionParams")
        for key, value in selection.items():
            parent = params
            if key == "exactDate":
                parent = XML.SubElement(params, "periodInfo")
            XML.SubElement(parent, key).text = value
        status, response = self.request("POST", ENDPOINT, MAX_HTML,
                                         headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'},
                                         content=XML.tostring(envelope, encoding="utf-8", xml_declaration=True))
        if status != 200:
            raise SourceError(f"API ЕИС: HTTP {status} при запросе извещений", status)
        root = parse_xml(response)
        fault = root.find(".//Fault")
        error = root.find(".//errorInfo")
        if fault is not None or error is not None:
            code = child_text(fault, "faultcode") if error is None else (
                child_text(error, "code") or child_text(error, "errorCode")
            )
            if code == "5":
                raise SourceError("API ЕИС (код 5): токен сервисов отдачи не найден. Проверьте токен в кабинете ПМД.", 401)
            suffix = f" ({code})" if code and re.fullmatch(r"[A-Za-z0-9_.:-]{1,50}", code) and code != self.token else ""
            raise SourceError(f"API ЕИС отклонил запрос{suffix}")
        if root.find(f".//{operation}Response") is None:
            raise SourceError("API ЕИС вернул ответ неожиданного формата")
        urls = list(dict.fromkeys(item.text.strip() for item in root.iter("archiveUrl") if item.text))
        if not urls and root.find(".//noData") is None:
            raise SourceError("API ЕИС не указал архив или признак отсутствия данных")
        return urls

    def archive(self, url):
        target = urlsplit(url)
        if (target.scheme != "https" or target.netloc != HOST or not target.path.startswith("/dstore/")):
            raise SourceError("API ЕИС вернул недопустимый адрес архива")
        for delay in (0, 2, 5, 10):
            if delay:
                time.sleep(delay)
            status, body = self.request("GET", url, ARCHIVE_LIMIT, headers={TOKEN_HEADER: self.token})
            if status not in {202, 404, 429, 503}:
                break
        if status != 200:
            raise SourceError(f"API ЕИС: HTTP {status} при скачивании архива", status)
        try:
            with ZipFile(BytesIO(body)) as archive:
                total = 0
                for item in archive.infolist():
                    if item.is_dir() or not item.filename.lower().endswith(".xml"):
                        continue
                    total += item.file_size
                    if item.file_size > MAX_HTML or total > ARCHIVE_LIMIT:
                        raise SourceError("Распакованный XML архива ЕИС превышает допустимый размер")
                    yield parse_xml(archive.read(item))
        except (BadZipFile, OSError, RuntimeError, NotImplementedError):
            raise SourceError("API ЕИС вернул нечитаемый ZIP-архив") from None

    def notices(self, operation, selection):
        notices = {}
        for url in self.archive_urls(operation, selection):
            for root in self.archive(url):
                for node in root.iter():
                    if not node.tag.startswith("epNotification"):
                        continue
                    try:
                        notice = parse_notice_xml(node)
                    except (ValidationError, ValueError):
                        raise SourceError("API ЕИС вернул извещение с некорректными полями") from None
                    if notice:
                        stamp = notice.updated_at or notice.published_at or notice.checked_at
                        previous = notices.get(notice.number)
                        if previous is None or stamp >= previous[0]:
                            notices[notice.number] = (stamp, notice)
                    break
        return [notice for _, notice in sorted(notices.values(), key=lambda entry: entry[0], reverse=True)]

    def fetch(self, number):
        notices = self.notices("getDocsByReestrNumber", {"subsystemType": "PRIZ", "reestrNumber": number})
        for notice in notices:
            if notice.number == number:
                return notice
        raise SourceError(f"API ЕИС не вернул извещение № {number}")

    def recent(self, regions, days=2, store=None):
        today = datetime.now(MOSCOW).date()
        partitions = ((region, today - timedelta(days=offset), kind)
                      for offset in range(days) for region in regions for kind in NOTICE_TYPES)

        def fetch(partition):
            region, day, kind = partition
            key = f"{region}|{day}|{kind}"
            cached = store.cache_get("eis_partitions_v1", key) if store and day < today else None
            if cached is not None:
                return [Notice.model_validate(row) for row in cached]
            notices = self.notices("getDocsByOrgRegion", {
                "orgRegion": f"{region:02}", "subsystemType": "PRIZ",
                "documentType44": kind, "exactDate": day.isoformat(),
            })
            if store and day < today:
                store.cache_put("eis_partitions_v1", key, [n.model_dump(mode="json") for n in notices], 6)
            return notices

        errors = []
        seen = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            from itertools import islice
            while batch := list(islice(partitions, 2)):
                jobs = [pool.submit(fetch, part) for part in batch]
                for job in jobs:
                    try:
                        notices = job.result()
                    except SourceError as exc:
                        if exc.paused or exc.code in {401, 403, 429}:
                            raise
                        errors.append(str(exc))
                        continue
                    for notice in notices:
                        stamp = notice.updated_at or notice.published_at or notice.checked_at
                        if notice.number not in seen or stamp > seen[notice.number]:
                            seen[notice.number] = stamp
                            yield notice
        if errors:
            raise SourceError(f"Недоступно выборок ЕИС: {len(errors)}. {errors[0]}")
