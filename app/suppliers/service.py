from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from functools import lru_cache
from decimal import Decimal
import json
import re
import time
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup
from pydantic import ValidationError
from protego import Protego

from app.core.models import Evidence, Offer, utcnow
from app.core.network import SourceError
from app.database.store import digest
from app.legal.rules import country_code
from app.matching.rules import identity
from app.search.service import queries

TYPE_PRIORITY = {"manufacturer": 0, "importer": 1, "distributor": 2, "wholesaler": 3,
                 "retailer": 4, "marketplace": 5, "unknown": 6}


def nodes(obj):
    if isinstance(obj, dict):
        yield obj
        for nested in obj.values():
            if isinstance(nested, (dict, list)):
                yield from nodes(nested)
    elif isinstance(obj, list):
        for nested in obj:
            yield from nodes(nested)


def has_type(obj, schema_type):
    values = obj.get("@type", [])
    if isinstance(values, str):
        values = [values]
    return isinstance(values, list) and any(str(value).rsplit("/", 1)[-1] == schema_type for value in values)


def microdata_products(soup, *, primary=False):
    def value(scope, field):
        element = scope.select_one(f'[itemprop~="{field}"]')
        if element is None:
            return None
        return element.get("content") or element.get("href") or element.get_text(" ", strip=True) or None

    for product in ([soup] if primary else soup.select('[itemscope][itemtype$="/Product"]')):
        properties = [
            {"name": value(item, "name"), "value": value(item, "value")}
            for item in product.select('[itemprop~="additionalProperty"][itemscope]')
        ]
        offers = [
            {"@type": "Offer", **{field: value(item, field) for field in
             ("price", "priceCurrency", "availability", "unitText", "unitCode", "inventoryLevel")}}
            for item in product.select('[itemprop~="offers"][itemscope][itemtype$="/Offer"]')
        ]
        yield {"@type": "Product", "name": value(product, "name"), "sku": value(product, "sku"),
               "brand": value(product, "brand"), "additionalProperty": properties, "offers": offers}


OPTICOM_HOSTS = {"opti-com.ru", "www.opti-com.ru", "opticom-spb.ru", "www.opticom-spb.ru"}


def supplier_product_root(soup, url):
    host = urlsplit(url).hostname
    if host in OPTICOM_HOSTS:
        return soup.select_one('.section_preview[itemtype$="/Product"]')
    if host and (host == "poryadok.ru" or host.endswith(".poryadok.ru")):
        return soup.select_one('.bx-item-detail[itemtype$="/Product"]')


def enrich_supplier_facts(offer, root, soup):
    host = offer.url.host
    evidence = dict(offer.evidence)
    attributes = dict(offer.attributes)
    updates = {}
    text = " ".join(root.stripped_strings)
    def proof(quote):
        return Evidence(quote=quote, document=offer.name, url=offer.url,
                        section="Условия продажи на карточке", observed_at=offer.checked_at)

    if host in OPTICOM_HOSTS:
        pack = re.search(r"\b([1-9]\d{0,5})\s+(?:штук|штуки|скоб|листов)\s+в\s+(?:упаковке|пачке)\b",
                         offer.name, re.I)
        # Match the primary card's exact price and its adjacent sale unit.
        basis = re.search(r"(?P<price>\d+(?:[.,]\d{1,2})?)\s*(?:₽|руб\.?)\s+(?P<unit>упак\.?|шт\.?)\b",
                          text, re.I)
        if basis and offer.price == Decimal(basis["price"].replace(",", ".")):
            unit = basis["unit"].casefold()
            if unit.startswith("упак"):
                updates.update(pack_size=Decimal(pack[1]) if pack else Decimal(1), unit="шт." if pack else "упак.")
                evidence["pack_size"] = proof(f"{pack[0]} · {basis[0]}" if pack else basis[0])
            elif not pack:
                updates.update(pack_size=Decimal(1), unit="шт.")
                evidence["pack_size"] = proof(basis[0])
            stock = re.search(r"Наличие на складе:\s*([1-9]\d{0,7})\s*(упак\.?|шт\.?)", text, re.I)
            if stock and stock[2].casefold().rstrip(".") == unit.rstrip(".") and offer.availability == "in_stock":
                updates["stock_packs"] = int(stock[1])
                evidence["stock"] = proof(stock[0])
        vat = re.search(r"В каталоге представлены рекомендованные цены, включая НДС", " ".join(soup.stripped_strings), re.I)
        if vat and offer.price:
            updates["vat_included"] = True
            evidence["vat"] = proof(vat[0])
        if pack:
            attributes["Фасовка"] = pack[0]
            evidence["attribute:Фасовка"] = proof(pack[0])
    else:
        warehouses = []
        for row in root.select(".store-row.green"):
            amount = row.select_one(".amount")
            if amount and (count := re.fullmatch(r"(>?)\s*([1-9]\d{0,7})", amount.get_text(strip=True))):
                warehouses.append((int(count[2]) + bool(count[1]), " ".join(row.stripped_strings)))
        if warehouses:
            quantity, quote = max(warehouses)
            attributes["Остаток на складе по сайту"] = f"не менее {quantity}"
            evidence["attribute:Остаток на складе по сайту"] = proof(quote)
        delivery = re.search(r"Курьером:\s*\d{1,2}\s+[а-яё]+\s+от\s+[\d ]+\s*₽", text, re.I)
        if delivery:
            attributes["Доставка по данным сайта"] = delivery[0]
            evidence["attribute:Доставка по данным сайта"] = proof(delivery[0])
    return offer.model_copy(update={**updates, "attributes": attributes, "evidence": evidence})


def direct_offers(html, url):
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, "html.parser")
    root = supplier_product_root(soup, url)
    docs = []
    for script in soup.find_all("script", type="application/ld+json"):
        if script.string and len(script.string) <= 500000:
            try:
                docs.append(json.loads(script.string, parse_float=Decimal))
            except (ValueError, RecursionError):
                continue
    if root is not None:
        docs = list(microdata_products(root, primary=True))
    elif not any(has_type(item, "Product") for item in nodes(docs)):
        docs.extend(microdata_products(soup))
    organization = next((item for item in nodes(docs) if has_type(item, "Organization") and item.get("name")), {})
    domain = urlsplit(url).hostname or url
    title = soup.title.get_text(" ", strip=True) if soup.title else "Страница товара"
    results = []
    observed = utcnow()

    def ev(name, value):
        return Evidence(quote=f"{name}: {str(value)[:3500]}", document=title[:250], section="Карточка товара / Schema.org",
                        url=url, observed_at=observed)

    for product in (obj for obj in nodes(docs) if has_type(obj, "Product") and isinstance(obj.get("name"), str)):
        props = product.get("additionalProperty", [])
        props = props if isinstance(props, list) else [props]
        attributes = {str(item["name"]): str(item["value"]) for item in props if isinstance(item, dict)
                      and item.get("name") and item.get("value") is not None}
        origin = product.get("countryOfOrigin")
        if isinstance(origin, dict):
            origin = origin.get("name") or origin.get("identifier")
        if not origin:
            origin = next((value for name, value in attributes.items() if re.search(r"^страна (производства|происхождения)$", name, re.I)), None)
        country = country_code(str(origin)) if origin else None
        brand = product.get("manufacturer") or product.get("brand")
        manufacturer = brand.get("name") if isinstance(brand, dict) else brand if isinstance(brand, str) else None
        offers = product.get("offers", [])
        offers = offers if isinstance(offers, list) else [offers]
        for data in offers or [{}]:
            if not isinstance(data, dict):
                continue
            seller = data.get("seller") if isinstance(data.get("seller"), dict) else organization
            price = data.get("price") if has_type(data, "Offer") else None
            try:
                price = Decimal(str(price).replace(",", ".")) if price is not None else None
                if price is not None and (not price.is_finite() or price <= 0):
                    price = None
            except ArithmeticError:
                price = None
            source_url = data.get("url")
            if isinstance(source_url, str) and urlsplit(source_url).hostname and (
                urlsplit(source_url).hostname != domain or urlsplit(source_url).path.rstrip("/") != urlsplit(url).path.rstrip("/")
            ):
                continue
            price_evidence = {"price": ev("price", f"{price} {data.get('priceCurrency', '')}")} if price else {}
            availability = str(data.get("availability", "")).rsplit("/", 1)[-1]
            stock = data.get("inventoryLevel")
            if isinstance(stock, dict):
                stock = stock.get("value")
            try:
                stock = int(str(stock)) if re.fullmatch(r"\d+", str(stock)) else None
            except ValueError:
                stock = None
            if availability:
                price_evidence["stock"] = ev("availability", f"{availability}, inventoryLevel={stock}")
            pack_size, unit = None, None
            for name, value in attributes.items():
                if re.fullmatch(r"количество (?:штук |единиц )?в упаковке", name, re.I):
                    found = re.fullmatch(r"(\d+)\s*(?:шт\.?)?", value, re.I)
                    if found:
                        pack_size, unit = int(found[1]), "шт."
                        price_evidence["pack_size"] = ev(name, value)
            if isinstance(data.get("unitText"), str) and data["unitText"].strip():
                pack_size, unit = 1, data["unitText"].strip()
                price_evidence["pack_size"] = ev("unitText", unit)
            elif data.get("unitCode") in ("H87", "XPK"):
                pack_size, unit = 1, {"H87": "шт.", "XPK": "упак."}[data["unitCode"]]
                price_evidence["pack_size"] = ev("unitCode", data["unitCode"])
            try:
                item = Offer(
                    supplier=str(seller.get("name") or domain), url=url, name=product["name"], manufacturer=manufacturer,
                    sku=str(product["sku"]) if product.get("sku") else None, model=str(product["model"]) if isinstance(product.get("model"), str) else None,
                    country=country, origin_evidence=ev("countryOfOrigin", origin) if country else None,
                    price=price, currency=data.get("priceCurrency"), stock_packs=stock, pack_size=pack_size, unit=unit,
                    availability={"InStock": "in_stock", "OutOfStock": "out_of_stock"}.get(availability, "unknown" if price else "quote"),
                    attributes=attributes, evidence={**price_evidence, **{f"attribute:{n}": ev(n, v) for n, v in attributes.items()}},
                    inn=seller.get("taxID") if isinstance(seller.get("taxID"), str) else None, checked_at=observed,
                )
                results.append(enrich_supplier_facts(item, root, soup) if root is not None else item)
            except ValidationError:
                continue
    if not results and domain in {"www.samsonopt.ru", "samsonopt.ru"}:
        card = soup.select_one(".Product--card")
        if card is not None and (header := card.find("h1")):
            name = " ".join(re.sub(r"г/м\s+2", "г/м²", header.get_text(" ", strip=True)).split())
            attrs = {}
            title_section = card.find("h2", string=re.compile(r"^Характеристики$"))
            if title_section:
                table = title_section.find_parent("ul")
                if table and card in list(table.parents):
                    for row in table.find_all("li"):
                        label, delimiter, value = row.get_text(" ", strip=True).partition(":")
                        if delimiter and value.strip():
                            attrs[label.strip()] = value.strip().rstrip(".")
            found = attrs.get("Количество листов в упаковке", "")
            declared = re.match(r"^(\d+)\s*шт", found)
            sku = attrs.get("Артикул производителя") or parse_qs(urlsplit(url).query).get("CODE", [""])[0] or None
            results.append(Offer(
                supplier="Самсон-опт", supplier_type="wholesaler", url=url, name=name, sku=sku,
                pack_size=int(declared[1]) if declared else None, unit="лист" if declared else None,
                availability="quote", attributes=attrs, checked_at=observed,
                evidence={**{f"attribute:{field}": Evidence(quote=f"{field}: {value}", document=name,
                                      section="Характеристики", url=url, observed_at=observed)
                             for field, value in attrs.items()},
                          "identity": Evidence(quote=name, document=name, section="Название карточки",
                                               url=url, observed_at=observed)},
            ))
    return results


def catalog_links(soup, base):
    origin = urlsplit(base)
    links = {}
    next_page = None
    for anchor in soup.select("a[href], link[rel~=next][href]"):
        try:
            url = urldefrag(urljoin(base, anchor["href"])).url
            parsed = urlsplit(url)
            if (parsed.scheme not in {"https", "http"} or parsed.hostname != origin.hostname
                    or parsed.username or parsed.password or parsed.port not in {None, 80, 443}
                    or url == base):
                continue
        except ValueError:
            continue
        if "next" in anchor.get("rel", []):
            next_page = next_page or url
            continue
        label = " ".join(anchor.stripped_strings) or anchor.get("title", "")
        if not label and (img := anchor.find("img")):
            label = img.get("alt", "")
        if label and not anchor.find_parent(["nav", "footer", "header"]):
            links[url] = f"{links.get(url, '')} {label[:250]}".strip()[:500]
    return list(links.items()), next_page


def relevant_link(label, position):
    text = label.casefold()
    if any(str(value).casefold() in text for value in (position.sku, position.model) if value):
        return True
    words = [word[:5] for word in re.findall(r"[^\W_]+", position.name.casefold()) if len(word) >= 3]
    return bool(words) and sum(word in text for word in words) >= min(2, len(words))


@lru_cache(maxsize=256)
def parse_robots(text):
    return Protego.parse(text)


class Suppliers:
    def __init__(self, store, search, network, settings, llm=None):
        self.store, self.search, self.network, self.settings = store, search, network, settings
        self.locks = [Lock() for _ in range(64)]
        self.robots_locks = [Lock() for _ in range(32)]
        self.pool = None
        self.query_pool = None
        self.llm = llm

    def _robots(self, url):
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        with self.robots_locks[hash(origin) % len(self.robots_locks)]:
            rules = self._robots_rules(origin)
        if not rules.can_fetch(url, "TenderScanner"):
            raise SourceError("Автоматическое чтение этого адреса ограничено robots.txt", 403)

    def _robots_rules(self, origin):
        cached = self.store.cache_get("robots", origin)
        if cached is None:
            try:
                response = self.network.get(origin + "/robots.txt", limit=500000)
                cached = response.text
                if "<html" in cached[:1500].casefold():
                    raise SourceError("robots.txt не распознан")
            except SourceError as exc:
                if exc.code not in {404, 410}:
                    raise
                cached = ""
            self.store.cache_put("robots", origin, cached, 12)
        return parse_robots(cached)

    def page(self, url, fresh=False):
        offers, _, _ = self._page_data(url, fresh)
        return offers

    def _enrich_package(self, offer, soup):
        if not self.llm or offer.pack_size or not offer.price:
            return offer
        lines = []
        for line in soup.stripped_strings:
            if re.search(r"упаковк|фасовк|комплект", line, re.I) and re.search(r"\d", line):
                lines.append(line)
        package_pattern = r"(?:количество (?:в|на) упаковке|в упаковке|фасовка)\s*[:—-]?\s*([1-9]\d{0,5})\s*(шт\.?|лист(?:ов|а)?)"
        candidates = set(line for line in lines if re.fullmatch(package_pattern, line.strip(), re.I))
        quote = next(iter(candidates)) if len(candidates) == 1 else self.llm.package_quote(offer.name, "\n".join(lines))
        if not quote:
            return offer
        match = re.fullmatch(
            r"(?:количество (?:в|на) упаковке|в упаковке|фасовка)\s*[:—-]?\s*([1-9]\d{0,5})\s*(шт\.?|лист(?:ов|а)?)",
            quote.strip(), re.I,
        )
        if not match:
            return offer
        unit = "лист" if match[2].casefold().startswith("лист") else "шт."
        label = "Количество в упаковке"
        return offer.model_copy(update={
            "attributes": {**offer.attributes, label: f"{match[1]} {unit}"},
            "evidence": {**offer.evidence, f"attribute:{label}": Evidence(
                quote=quote, document=offer.name, url=offer.url, section="Карточка товара"
            )},
        })

    def _page_data(self, url, fresh):
        with self.locks[hash(url) % len(self.locks)]:
            return self._read(url, fresh)

    def _read(self, url, fresh):
        if self.store.paused(f"Товары · {urlsplit(url).hostname}"):
            raise SourceError("Сайт поставщика приостановлен до ручного возобновления", paused=True)
        cache_key = digest(url)
        cached = None if fresh else self.store.cache_get("supplier_pages_v4", cache_key)
        if cached is not None:
            return [Offer.model_validate(item) for item in cached["offers"]], cached["links"], cached["next"]
        try:
            page = self.network.get(url, url_check=self._robots)
            soup = BeautifulSoup(page.text, "html.parser")
            offers = direct_offers(soup, str(page.url))
            if len(offers) == 1:
                offers[0] = self._enrich_package(offers[0], soup)
            links, next_page = catalog_links(soup, str(page.url))
        except SourceError as exc:
            self.store.set_source(f"Товары · {urlsplit(url).hostname}", "paused" if exc.paused else "error", str(exc))
            raise
        self.store.cache_put("supplier_pages_v4", cache_key,
                             {"offers": [o.model_dump(mode="json") for o in offers], "links": links, "next": next_page},
                             min(self.settings.search_cache_hours, self.settings.offer_max_age_hours))
        self.store.set_source(f"Товары · {urlsplit(url).hostname}", "ok" if offers else "partial",
                              f"Карточек с разметкой Product: {len(offers)}")
        return offers, links, next_page

    def find(self, position, fresh=False, *, confirmed=None, save=None, progress=None):
        if not self.search.enabled:
            self.search.links(position.name)
            return []
        pool = self.pool or ThreadPoolExecutor(self.settings.supplier_workers)
        try:
            return self._find(pool, position, fresh, confirmed, save, progress)
        finally:
            if self.pool is None:
                pool.shutdown()

    def _find(self, pool, position, fresh, confirmed, save, progress):
        started = time.monotonic()
        seconds = self.settings.search_seconds_per_position
        page_limit = self.settings.supplier_pages_per_position
        specifications = " ".join(
            f"{r.name} {r.value} {r.unit or ''}".strip() for r in position.requirements[:3]
        )
        exact = " ".join(filter(None, (position.name, position.model, position.sku)))
        local = f"{exact} {specifications} купить {self.settings.delivery_city} Ленинградская область"
        options = [local, f"{exact} {specifications} купить оптом Россия", exact,
                   f"{exact} поставщик дистрибьютор", f"{exact} производитель каталог",
                   f"{position.name} {specifications} аналог" if position.equivalents else f"{exact} каталог поставщиков",
                   *queries(position)]
        options = list(dict.fromkeys(q.strip() for q in options))[:self.settings.search_queries_per_position]
        key = digest(f"{position.name}|{position.sku}|{position.model}")
        queue = deque((url, 1) for url in self.store.cache_get("product_sources", key) or [])
        visited, results, verified = set(), {}, set()
        def read_page(job):
            url, depth = job
            try:
                return self._page_data(url, fresh)
            except SourceError:
                return [], [], None

        groups = enumerate((options[:2], options[2:5], options[5:]), 1)
        if queue:
            from itertools import chain
            groups = chain(((0, ()),), groups)
        for level, group in groups:
            if seconds and time.monotonic() - started >= seconds:
                break
            if progress:
                progress(("Повторная проверка знакомых поставщиков", "Быстрый поиск",
                          "Расширенный поиск", "Глубокий поиск")[level])
            if (level == 3 and group and self.llm and not position.model and not position.sku
                    and not position.requirements and len(position.name.split()) > 8):
                advanced = self.llm.supplier_query(position, self.settings.delivery_city)
                if advanced and advanced not in options:
                    group = [advanced, *group[:-1]]
            pages = self.query_pool.map(self.search.links, group) if self.query_pool else map(self.search.links, group)
            batches = [iter(links) for links in pages]
            incoming = []
            while batches:
                pending = []
                for batch in batches:
                    url = next(batch, None)
                    if url:
                        incoming.append((url, 1))
                        pending.append(batch)
                batches = pending
            if level == 1:
                queue.extend(incoming)
            else:
                queue.extendleft(reversed(incoming))
            ceiling = max(1, page_limit * level // 3) if level else min(page_limit, self.settings.supplier_workers)
            while queue and len(visited) < ceiling:
                if seconds and time.monotonic() - started >= seconds * (level or 1) / (3 if level else 6):
                    break
                batch = []
                while queue and len(batch) < self.settings.supplier_workers and len(visited) < ceiling:
                    link, depth = queue.popleft()
                    url = urldefrag(link).url
                    if url not in visited:
                        visited.add(url)
                        batch.append((url, depth))
                jobs = {pool.submit(read_page, job): job[1] for job in batch}
                for job in as_completed(jobs):
                    depth = jobs[job]
                    offers, links, next_page = job.result()
                    added = []
                    for offer in offers:
                        if identity(position, offer):
                            bound = offer.model_copy(update={"position_key": position.key})
                            marker = (str(bound.url), bound.sku, bound.name, bound.supplier)
                            if marker not in results:
                                results[marker] = bound
                                added.append(bound)
                                if confirmed and confirmed(bound):
                                    verified.add(bound.inn or bound.supplier.casefold())
                    if save and added:
                        save(added)
                    if depth:
                        queue.extend((link, 0) for link, label in links if relevant_link(label, position))
                        if next_page and depth < self.settings.max_listing_pages:
                            queue.append((next_page, depth + 1))
                if len(verified) >= self.settings.preferred_suppliers_count:
                    break
            if len(verified) >= self.settings.preferred_suppliers_count:
                break
        if results:
            self.store.cache_put("product_sources", key, list(dict.fromkeys(k[0] for k in results)), 24*30)
        return sorted(results.values(), key=lambda o: TYPE_PRIORITY[o.supplier_type])
