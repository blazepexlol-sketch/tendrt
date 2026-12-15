import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from time import monotonic
from threading import Lock
from collections import Counter
from dataclasses import replace
from itertools import islice
from datetime import timedelta
from decimal import Decimal
import re
from urllib.parse import urlsplit

from app.core.models import Evidence, Notice, Regime, utcnow
from app.core.network import Network, SourceError
from app.documents.service import Documents
from app.filters.rules import screen, subject_exclusion
from app.finance.calculate import calculate, money, percent, worksheet_margin
from app.finance.plans import cost, coverage_options, plans
from app.legal.rules import bidder_requirement, classify_regime, country_code
from app.llm.client import LLM
from app.matching.rules import DELIVERY_ISSUES, apply_manual_checks, fails_specification, inspect, retail_in_russia, supplier_id
from app.notifications.telegram import send
from app.products.extract import from_sections
from app.scoring.assess import competition, score
from app.search.service import Search
from app.sources.eis import EIS_HOSTS, Eis, notice_number
from app.sources.eis_api import EisApi, token_from_disk
from app.core.settings import DATA
from app.sources.feeds import read_bundle, source_key
from app.suppliers.service import Suppliers

STATUS_LABELS = {
    "verified": "Проверена по доступным данным", "manual": "Требуется ручная проверка",
    "insufficient": "Недостаточно данных", "excluded": "Не соответствует условиям",
    "expired": "Истёк срок подачи заявок", "anomaly": "Аномально выгодная",
    "costly": "Стоимость выше фильтра", "quote": "Требуется коммерческое предложение",
    "queued": "Ожидает проверки", "error": "Ошибка обработки",
}
CASE_LABELS = {"domestic": "Россия и ЕАЭС", "foreign": "Иностранные товары", "mixed": "Смешанное исполнение"}


class Pipeline:
    def __init__(self, store, settings, network_factory=Network):
        self.store, self.settings = store, settings
        self.eis_net = network_factory(settings, "eis")
        self.feed_net = network_factory(settings, "feed")
        self.search_net = network_factory(settings, "search")
        vendor_settings = settings.model_copy(update={
            "timeout_seconds": min(settings.timeout_seconds, 6), "network_retries": min(settings.network_retries, 1),
        })
        self.vendor_net = network_factory(vendor_settings, "supplier")
        self.eis = Eis(self.eis_net, settings)
        self.docs = Documents(store, self.eis_net, settings)
        self.search = Search(store, self.search_net, settings)
        self.phase = lambda *_: None
        self.position_progress = None
        self.document_pool = ThreadPoolExecutor(settings.document_workers)
        self.supplier_pool = ThreadPoolExecutor(settings.supplier_workers)
        self.position_pool = ThreadPoolExecutor(min(8, settings.notice_workers * 2))
        self.query_pool = ThreadPoolExecutor(min(3,settings.supplier_workers))
        self.docs.pool = self.document_pool
        self.llm = LLM(store, settings)
        self.suppliers = Suppliers(store, self.search, self.vendor_net, settings, self.llm)

        self.suppliers.pool = self.supplier_pool
        self.suppliers.query_pool = self.query_pool

    def close(self):
        self.position_pool.shutdown()
        self.query_pool.shutdown()
        self.document_pool.shutdown()
        self.supplier_pool.shutdown()
        for net in (self.eis_net, self.feed_net, self.search_net, self.vendor_net):
            net.close()
        self.llm.close()

    def ingest(self, bundle, origin, force=False):
        changed = sum(self.store.put_notice(notice, origin, force=force) for notice in bundle.notices)
        for number, offers in bundle.offers.items():
            if self.store.put_offers(number, offers):
                self.store.enqueue(number)
        self.store.put_contracts(bundle.contracts)
        return changed

    @property
    def eis_source(self):
        return "ЕИС · API" if (DATA / ".eis-token").exists() else "ЕИС"

    def fetch_eis(self, url, documents=True):
        token = token_from_disk()
        if token:
            number = notice_number(url)
            if not number:
                raise SourceError("Укажите ссылку на карточку извещения ЕИС")
            return EisApi(self.eis_net.client, token, getattr(self.eis_net, "throttle", None)).fetch(number)
        return self.eis.fetch(url, documents=documents)

    def extra_notices(self):
        from defusedxml.ElementTree import fromstring
        from defusedxml.common import DefusedXmlException
        from xml.etree.ElementTree import ParseError
        for url in self.settings.procurement_rss_urls:
            try:
                root = fromstring(self.feed_net.get(str(url)).content)
            except (ParseError, DefusedXmlException) as exc:
                raise SourceError("Некорректная XML-лента закупок") from exc
            for node in root.iter():
                if node.tag.rsplit("}", 1)[-1] == "link":
                    yield node.get("href") or (node.text or "").strip()
        from zoneinfo import ZoneInfo
        since = (utcnow().astimezone(ZoneInfo(self.settings.timezone)).date()
                 - timedelta(days=self.settings.eis_lookback_days)).isoformat()
        for query in self.settings.procurement_search_queries:
            yield from self.search.links(
                f"site:zakupki.gov.ru/epz/order/notice {query} {self.settings.delivery_city} "
                f"от {self.settings.min_nmck} до {self.settings.max_nmck} рублей after:{since}")


    def skip_ineligible(self, notice):
        self.store.count("received")
        status, reason, _ = screen(notice, self.settings)
        if status not in {"excluded", "expired"}:
            return False
        self.store.skip(notice.number, reason)
        if self.store.row(notice.number):
            self.store.put_notice(notice, "eis")
        return True

    def acquire(self, update):
        discovered, new, failures, sources_ok = set(), 0, 0, 0
        if not self.search.enabled:
            self.store.set_source(self.search.source, "disabled", self.search.missing_credentials)
        if not self.llm.model or not self.llm.url:
            self.store.set_source("LLM", "disabled", "Не заданы LLM_API_BASE и LLM_MODEL")
        elif any(item["name"] == "LLM" and item["state"] == "disabled" for item in self.store.sources()):
            self.store.set_source("LLM", "partial", "Модель настроена и ожидает задачи смыслового анализа")
        source = self.eis_source
        if not self.settings.eis_enabled:
            self.store.set_source(source, "disabled", "Отключена в настройках")
        elif not self.store.paused(source):
            try:
                token = token_from_disk()
                card_errors = 0
                skipped = 0
                if token:
                    notices = EisApi(self.eis_net.client, token, getattr(self.eis_net, "throttle", None)).recent(self.settings.regions, self.settings.eis_lookback_days, self.store)
                    for notice in islice(notices, self.settings.max_notices_per_scan):
                        if self.skip_ineligible(notice):
                            skipped += 1
                            continue
                        discovered.add(notice.number)
                        if self.store.put_notice(notice, "eis"):
                            new += 1
                        update(len(discovered), new)
                else:
                    seen = set()
                    links = (u for listing in self.settings.eis_listing_urls for u in self.eis.iter_links(listing))
                    for url in islice(links, self.settings.max_notices_per_scan):
                        key = notice_number(url)
                        if key in seen:
                            continue
                        seen.add(key)
                        try:
                            notice = self.eis.fetch(url, documents=False)
                            if self.skip_ineligible(notice):
                                skipped += 1
                                continue
                            discovered.add(notice.number)
                            if self.store.put_notice(notice, "eis"):
                                new += 1
                            update(len(discovered), new)
                        except SourceError as exc:
                            if exc.paused:
                                raise
                            card_errors += 1
                if card_errors:
                    failures += 1
                    state = "partial" if discovered else "error"
                    self.store.set_source(source, state, f"Карточки недоступны: {card_errors}. Получено: {len(discovered)}")
                else:
                    sources_ok += 1
                    self.store.set_source(source, "ok", f"Отобрано извещений: {len(discovered)}. Отсеяно предварительными фильтрами: {skipped}")
            except SourceError as exc:
                failures += 1
                self.store.set_source(source, "paused" if exc.paused else "error", str(exc))
        else:
            failures += 1
        if (self.settings.eis_enabled and not self.store.paused(source)
                and (self.settings.procurement_rss_urls or self.settings.procurement_search_queries)):
            try:
                seen = set(discovered)
                for url in self.extra_notices():
                    number = notice_number(url)
                    if not number or number in seen or urlsplit(url).hostname not in EIS_HOSTS:
                        continue
                    if self.settings.max_notices_per_scan and len(discovered) >= self.settings.max_notices_per_scan:
                        break
                    seen.add(number)
                    try:
                        notice = self.fetch_eis(url, documents=False)
                    except SourceError as exc:
                        if exc.paused or exc.code in {401,403,429}:
                            raise
                        self.store.set_source("Дополнительные карточки ЕИС", "partial", str(exc))
                        failures += 1
                        continue
                    if self.skip_ineligible(notice):
                        continue
                    discovered.add(number)
                    new += int(self.store.put_notice(notice, "eis"))
                    update(len(discovered), new)
            except SourceError as exc:
                self.store.set_source("Дополнительный поиск извещений", "error", str(exc))
                failures += 1
        for kind, urls in (
            ("Лента закупок", self.settings.feed_urls), ("Лента поставщиков", self.settings.supplier_feed_urls),
            ("История торгов", self.settings.competition_feed_urls),
        ):
            for index, url in enumerate(urls, 1):
                name = source_key(kind, url, index)
                if self.store.paused(name):
                    failures += 1
                    continue
                try:
                    bundle = read_bundle(self.feed_net, url)
                    new += self.ingest(bundle, f"feed:{name}")
                    discovered.update(notice.number for notice in bundle.notices)
                    self.store.set_source(name, "ok", f"Извещения: {len(bundle.notices)}, подборки товаров: {len(bundle.offers)}, "
                                          f"контракты: {len(bundle.contracts)}")
                    if kind == "Лента закупок":
                        sources_ok += 1
                except SourceError as exc:
                    failures += 1
                    self.store.set_source(name, "paused" if exc.paused else "error", str(exc))
                update(len(discovered), new)
        return len(discovered), new, failures, sources_ok

    def _augment(self, notice, sections):
        revised = {}
        evidence = dict(notice.evidence)
        position_context = []
        legal_context = []
        for section in sections:
            if not re.search(r"извещ|требован|контракт|закупк|специфик|техничес", section.document, re.I):
                continue
            for line in section.text.splitlines():
                line = " ".join(line.split())
                if not 4 <= len(line) <= 1500:
                    continue
                if re.search(r"национальн|1875|российск\w+ происхожд", line, re.I):
                    position_context.append(Evidence(quote=line, document=section.document, url=section.url,
                                                     section=section.location))
                if re.search(r"лицензи|\bсро\b|саморегулируем|опыт|2571|дополнительн\w+ требования|смп|сонко|малого предпринимательства", line, re.I):
                    legal_context.append(Evidence(quote=line, document=section.document, url=section.url,
                                                 section=section.location))
        if position_context:
            regime, proof = classify_regime([*notice.regime_evidence, *position_context])
            if regime != Regime.UNKNOWN:
                revised.update({"regime": regime, "regime_evidence": proof})
        for name, category in (("requires_license", "license"), ("requires_sro", "sro"),
                               ("requires_experience", "experience"), ("smp_sonko", "smp")):
            inferred, proof = bidder_requirement(legal_context, category)
            if inferred is True or (inferred is False and getattr(notice, name) is None):
                revised[name] = inferred
                evidence[name] = proof
        if notice.max_delivery_days is None and notice.delivery_term:
            term = re.search(r"(?:в течение|не более)\s+(\d+)\s+(?:календарн\w+\s+)?дн", notice.delivery_term, re.I)
            if term:
                revised["max_delivery_days"] = int(term[1])
        revised["evidence"] = evidence
        return notice.model_copy(update=revised)

    @staticmethod
    def _recheck(notice, updated):
        if updated.status in {"closed", "cancelled"} or updated.deadline is None or updated.deadline <= utcnow():
            return False, "Подача заявок по актуальной карточке не подтверждена"
        if notice.deadline != updated.deadline or (updated.nmck is not None and updated.nmck != notice.nmck) or (
            updated.updated_at and notice.updated_at != updated.updated_at
        ):
            return False, "Извещение изменилось после начала анализа"
        return True, ""

    def purchase_budget(self, notice):
        budget = {
            "policy": "goods_price",
            "min_percent": str(self.settings.purchase_cost_min_percent),
            "max_percent": str(self.settings.purchase_cost_max_percent),
        }
        if notice.nmck:
            budget.update(
                minimum=money(notice.nmck * self.settings.purchase_cost_min_percent / 100),
                maximum=money(notice.nmck * self.settings.purchase_cost_max_percent / 100),
            )
        return budget

    def find_suppliers(self, notice, positions, result, refresh_products):
        if (self.settings.automatic_supplier_search or refresh_products) and self.search.enabled:
            self.store.record_search_event(notice.number, "started", "Автоматический поиск поставщиков")
            def search_position(position):
                def sufficient(offer):
                    match = inspect(position, offer, notice, self.settings)
                    if (not retail_in_russia(offer, self.settings.delivery_city)
                            or set(match.issues).difference(DELIVERY_ISSUES)
                            or not match.packs or not match.full_packs or match.full_packs < match.packs):
                        return False
                    price = match.price(match.packs)
                    return bool(price and notice.nmck and
                                price * match.packs <= notice.nmck * self.settings.purchase_cost_max_percent / 100)

                def save(offers):
                    self.store.put_offers(notice.number, offers)
                    self.store.count("supplier_batches")

                def stage(label):
                    self.store.record_search_event(notice.number, "searching", label, position.name)

                refreshed = self.suppliers.find(position, fresh=refresh_products, confirmed=sufficient,
                                                save=save, progress=stage)
                return sum(retail_in_russia(offer, self.settings.delivery_city) and
                           not fails_specification(position, inspect(position, offer, notice, self.settings))
                           for offer in refreshed)

            jobs = [self.position_pool.submit(search_position, position) for position in positions]
            found_count = failures = 0
            for index, job in enumerate(as_completed(jobs), 1):
                try:
                    found_count += job.result()
                except Exception as exc:
                    failures += 1
                    self.store.record_search_event(notice.number, "searching", f"Ошибка позиции: {type(exc).__name__}")
                if self.position_progress:
                    self.position_progress(notice.number, index, len(positions))
            if found_count:
                self.store.record_search_event(notice.number, "found", f"Предложений без явных расхождений: {found_count}")
            unavailable = self.store.paused(self.search.source) or any(
                s["name"] == self.search.source and s["state"] in {"limited", "error"} for s in self.store.sources())
            if failures or (not found_count and unavailable):
                self.store.record_search_event(notice.number, "deferred", "Поиск неполный · ошибка обработки позиции или недоступен источник")
            else:
                self.store.record_search_event(notice.number, "finished" if found_count else "no_results",
                                               "Поиск завершён" if found_count else "В проверенной выдаче предложений не найдено")
        all_offers = [offer for offer in self.store.offers(notice.number)
                      if retail_in_russia(offer, self.settings.delivery_city)]
        by_position = {}
        goods_matches = {}
        display_matches = {}
        reviews = self.store.manual_checks(notice.number)
        for position in positions:
            relevant = [offer for offer in all_offers if offer.position_key in {None, position.key}]
            checked = (apply_manual_checks(position, inspect(position, offer, notice, self.settings), reviews, self.settings)
                       for offer in relevant)
            matches = [match for match in checked if not fails_specification(position, match)]
            display_matches[position.key] = [item for item in matches
                                             if item.checked_identity or item.offer.position_key == position.key]
            by_position[position.key] = [item for item in matches if not item.issues and item.packs and item.full_packs and item.price(min(item.packs, item.full_packs))]
            goods_matches[position.key] = [
                replace(item, issues=[], offer=item.offer.model_copy(update={
                    "delivery_cost": None, "import_extra_cost": None,
                }))
                for item in matches
                if not set(item.issues).difference(DELIVERY_ISSUES)
            ]
        result["stages"]["suppliers"] = {"passed": any(by_position.values()), "reason": "" if any(by_position.values()) else (
            "Нет найденных карточек" if self.search.enabled else self.search.missing_credentials)}
        result["matches"] = {key: [
            {"offer": item.offer.model_dump(mode="json"), "checks": item.checks, "issues": item.issues,
             "packs": item.packs, "stock": item.full_packs} for item in entries
        ] for key, entries in display_matches.items()}
        result["purchase_budget"] = self.purchase_budget(notice)
        self.confirm_purchase(notice, positions, goods_matches, result, all_offers)
        return by_position

    def confirm_purchase(self, notice, positions, matches, result, original_offers):
        budget = result["purchase_budget"]
        budget.update(policy="goods_price", status="Стоимость комплекта товаров не подтверждена")
        gaps = []
        if not notice.nmck:
            gaps.append("НМЦК не указана")
        gaps.extend(result.get("document_errors", []))
        if not notice.positions_complete or not positions or any(
            not pos.evidence or any(req.mandatory and not req.evidence for req in pos.requirements) for pos in positions
        ):
            gaps.append("Полнота ТЗ или источники обязательных требований не подтверждены")
        for pos in positions:
            if not coverage_options(pos, matches.get(pos.key, [])):
                gaps.append(f"{pos.name} · {pos.quantity} {pos.unit}: нет подбора с подтверждённой ценой и количеством")
        if gaps:
            budget["issues"] = gaps
            return
        candidates = plans(notice, positions, matches, self.settings, cheapest=True)
        if not candidates:
            budget["issues"] = ["Не удалось собрать комплект с учётом остатков и минимальных заказов"]
            return
        _, _, (goods, _), purchases, _ = min(candidates, key=lambda row: row[2][0])
        limit = notice.nmck * self.settings.purchase_cost_max_percent / 100
        within = goods <= limit
        budget.update(
            status="Товары укладываются в лимит" if within else "Товары дороже лимита",
            within_target=notice.nmck * Decimal(".2") <= goods <= notice.nmck * Decimal(".4"),
            within_limit=within, total=money(goods), amount=money(goods), share=percent(goods, notice.nmck),
            difference=money(abs(limit - goods)), issues=[],
            purchases=[{"position": item.position, "product": item.offer.name, "model": item.offer.model,
                        "sku": item.offer.sku, "url": str(item.offer.url), "supplier": item.offer.supplier,
                        "packs": item.packs, "unit_price": money(item.unit_price), "total": money(item.total),
                        "stock": item.offer.stock_packs} for item in purchases],
        )

        expensive = plans(notice, positions, matches, self.settings, most_expensive=True)
        if expensive:
            _, _, (costly_goods, _), selections, _ = max(expensive, key=lambda row: row[2][0])
            self.add_worksheet_margin(notice, budget, costly_goods, selections, original_offers)

    def add_worksheet_margin(self, notice, budget, goods, selections, original_offers):
        originals = {(offer.position_key, str(offer.url), offer.sku, offer.supplier): offer for offer in original_offers}
        delivery_purchases = []
        for purchase in selections:
            offer = purchase.offer
            source = originals[(offer.position_key, str(offer.url), offer.sku, offer.supplier)]
            if source.delivery_cost is None or "delivery" not in source.evidence:
                continue
            delivery_purchases.append(replace(purchase, match=replace(purchase.match, offer=source)))
        delivery = cost(delivery_purchases, False) if delivery_purchases else None
        settings = self.settings
        margin = worksheet_margin(
            goods, notice.nmck * (1 - Decimal(settings.projection_discount) / 100),
            delivery=delivery[1] if delivery is not None else None, inspector=settings.margin_inspector_cost,
            reserve_percent=settings.reserve_percent, tax_percent=settings.margin_tax_percent,
            import_discount_percent=settings.margin_import_discount_percent,
        )
        margin["estimate"] = margin["estimate"] or len(delivery_purchases) < len(selections)
        margin["auction_discount_percent"] = settings.projection_discount
        margin["purchases"] = [
            {"position": item.position, "product": item.offer.name, "url": str(item.offer.url),
             "supplier": item.offer.supplier, "packs": item.packs, "price": money(item.unit_price),
             "total": money(item.total)} for item in selections
        ]
        budget["worksheet_margin"] = margin

    def preliminary_suppliers(self, notice, result, refresh_products):
        if (result["status"] in {"excluded", "expired"} or notice.goods_only is not True
                or notice.status in {"closed", "cancelled"} or notice.deadline is None or notice.deadline <= utcnow()):
            return result
        if notice.positions:
            result["positions"] = [position.model_dump(mode="json") for position in notice.positions]
            self.find_suppliers(notice, notice.positions, result, refresh_products)
        return result

    def process(self, row, refresh_products=False):
        notice = Notice.model_validate_json(row["payload"])
        state, reason, stages = screen(notice, self.settings)
        if row["origin"].startswith("eis") and (subject_reason := subject_exclusion(
            notice, self.settings
        )):
            state, reason = "excluded", subject_reason
            stages["subject"] = {"passed": False, "reason": subject_reason}
        result = {"status": state, "reason": reason, "stages": stages, "rating": None, "best": None,
                  "scenarios": [], "positions": [], "matches": {}, "suppliers_count": 0, "document_errors": [],
                  "analysis_at": utcnow().isoformat(), "notice": notice.model_dump(mode="json")}
        result["purchase_budget"] = self.purchase_budget(notice)
        early_unknown = state == "manual" and next(reversed(stages)) in {"regime", "participant"}
        if state != "screened" and not early_unknown:
            return self.preliminary_suppliers(notice, result, refresh_products)
        live_notice = None
        check_problem = ""
        if self.settings.eis_enabled and urlsplit(str(notice.url)).hostname in EIS_HOSTS:
            if self.store.paused(self.eis_source):
                check_problem = "Источник ЕИС приостановлен"
            else:
                try:
                    live_notice = self.fetch_eis(str(notice.url))
                    okay, check_problem = self._recheck(notice, live_notice)
                    if live_notice.status in {"closed", "cancelled"}:
                        result.update(status="excluded", reason=check_problem)
                        return result
                    if live_notice.deadline and live_notice.deadline <= utcnow():
                        result.update(status="expired", reason=check_problem)
                        return result
                    if not okay and check_problem.startswith("Извещение изменилось"):
                        if row["origin"] != "manual":
                            self.store.put_notice(live_notice, "eis", force=True)
                            self.store.enqueue(notice.number)
                        result.update(status="manual", reason=check_problem)
                        return result
                    if row["origin"].startswith("eis"):
                        notice = live_notice
                    elif okay and live_notice.documents:
                        prior = {str(ref.url or ref.blob): ref for ref in notice.documents}
                        prior.update({str(ref.url or ref.blob): ref for ref in live_notice.documents})
                        notice = notice.model_copy(update={"documents": list(prior.values())})
                except SourceError as exc:
                    check_problem = str(exc)
                    self.store.set_source("ЕИС · проверка извещения", "paused" if exc.paused else "error", check_problem)
                    if exc.paused:
                        self.store.set_source("ЕИС", "paused", check_problem)
        if notice.updated_at:
            notice = notice.model_copy(update={"documents": [
                ref.model_copy(update={"revision": ref.revision or notice.updated_at.isoformat()}) for ref in notice.documents
            ]})
        self.phase(notice.number, "Загрузка и чтение документов")
        sections, doc_errors = self.docs.get(notice)
        notice = self._augment(notice, sections)
        self.phase(notice.number, "Извлечение требований ТЗ")
        positions, complete = notice.positions, notice.positions_complete
        if not complete:
            document_positions, document_complete = from_sections(sections)
            if document_positions and (document_complete or not positions):
                positions, complete = document_positions, document_complete
        state, reason, stages = screen(notice.model_copy(update={"positions": positions}), self.settings)
        stages["documents"] = {"passed": bool(sections) and not doc_errors, "reason": "; ".join(doc_errors)}
        result.update(status=state, reason=reason, stages=stages, notice=notice.model_dump(mode="json"), document_errors=doc_errors)
        priced_notice = notice.model_copy(update={"positions": positions, "positions_complete": complete})
        if state != "screened":
            return self.preliminary_suppliers(priced_notice, result, refresh_products)
        if notice.regime in {Regime.COMBINED, Regime.PROHIBITION, Regime.RESTRICTION}:
            result.update(status="manual", reason="Для этой меры требуется отдельная проверка допуска по каждой позиции")
            return self.preliminary_suppliers(priced_notice, result, refresh_products)
        if not positions and sections:
            positions = self.llm.extract(sections)
            if reason := subject_exclusion(notice.model_copy(update={"positions": positions}), self.settings):
                result.update(status="excluded", reason=reason)
                result["stages"]["subject"] = {"passed": False, "reason": reason}
                return result
        result["positions"] = [pos.model_dump(mode="json") for pos in positions]
        if not sections or not positions:
            result.update(status="insufficient", reason="Недоступна документация или не извлечено техническое задание")
            return self.preliminary_suppliers(priced_notice, result, refresh_products)
        by_position = self.find_suppliers(notice.model_copy(update={"positions_complete": complete}), positions, result, refresh_products)
        self.phase(notice.number, "Проверка комплекта и расчёт экономики")
        candidate_plans = plans(notice, positions, by_position, self.settings)
        stages["matching"] = {"passed": bool(candidate_plans), "reason": "" if candidate_plans else "Нет подтверждённого подбора полного объёма"}
        result["suppliers_count"] = min((len({supplier_id(item.offer) for item in entries if not item.issues})
                                         for entries in by_position.values()), default=0)
        if not candidate_plans:
            status = "quote" if any(item.offer.availability == "quote" for values in by_position.values()
                                    for item in values) else "manual"
            result.update(status=status, reason=stages["matching"]["reason"])
            return result
        if not complete or any(not item.evidence or any(req.mandatory and not req.evidence for req in item.requirements)
                               for item in positions):
            result.update(status="manual", reason="Полнота и источники товарных позиций или характеристик ТЗ требуют подтверждения")
            return result
        report = competition(notice, positions, self.store.contracts())
        result["competition"] = report
        for group, single, (goods, shipping), purchases, eligibility in candidate_plans:
            calculations = calculate(notice, self.settings, goods, shipping, eligibility)
            exact_share = goods / notice.nmck * 100
            classification = ("anomaly" if exact_share < self.settings.purchase_cost_min_percent else
                              "costly" if exact_share > self.settings.purchase_cost_max_percent else "in_range")
            result["scenarios"].append({
                "type": group, "single": single, "advantage": eligibility, "cost_status": classification,
                "origins": sorted({country_code(item.offer.country) for item in purchases}), "finance": calculations,
                "offers": [item.offer.model_dump(mode="json") for item in purchases],
                "purchase": [{"position": item.position, "url": str(item.offer.url), "supplier": item.offer.supplier,
                              "packs": item.packs, "unit_price": str(item.unit_price), "total": str(item.total)}
                             for item in purchases],
            })
        best = min(result["scenarios"], key=lambda item: (
            item["cost_status"] != "in_range", item["finance"]["projection"]["profit_low"] is None,
            -Decimal(item["finance"]["projection"]["profit_low"] or item["finance"]["projection"]["profit_high"]),
        ))
        stages["finance"] = {"passed": True, "reason": ""}
        stages["cost"] = {"passed": best["cost_status"] == "in_range", "reason": best["cost_status"]}
        result["best"] = best
        if best["cost_status"] != "in_range":
            result.update(status=best["cost_status"], reason="Доля стоимости товаров выходит за установленный диапазон")
            return result
        projection = best["finance"]["projection"]
        capital = projection["capital_high"]
        if self.settings.working_capital_limit_enabled:
            if capital is None or not best["finance"]["capital_complete"]:
                stages["capital"] = {"passed": None, "reason": "Недостаточно данных для фильтра по капиталу"}
                result.update(status="manual", reason=stages["capital"]["reason"])
                return result
            if Decimal(capital) > self.settings.max_working_capital:
                stages["capital"] = {"passed": False, "reason": "Оборотный капитал превышает лимит"}
                result.update(status="excluded", reason=stages["capital"]["reason"])
                return result
        stages["capital"] = {"passed": True, "reason": ""}
        trusted_fresh = False
        if live_notice and not check_problem:
            try:
                latest = self.fetch_eis(str(notice.url), documents=False)
                trusted_fresh, check_problem = self._recheck(notice, latest)
                if latest.status in {"closed", "cancelled"} or (latest.deadline and latest.deadline <= utcnow()):
                    result.update(status="expired" if latest.deadline and latest.deadline <= utcnow() else "excluded", reason=check_problem)
                    return result
            except SourceError as exc:
                check_problem = str(exc)
                self.store.set_source("ЕИС · проверка извещения", "paused" if exc.paused else "error", check_problem)
        if not trusted_fresh and row["origin"].startswith("feed:") and urlsplit(str(notice.url)).hostname not in EIS_HOSTS:
            source = row["origin"].removeprefix("feed:")
            trusted_fresh = any(item["name"] == source and item["state"] == "ok" for item in self.store.sources()) and (
                notice.checked_at >= utcnow() - timedelta(hours=2) and "status" in notice.evidence)
        rank, difficulty, risks, profit_ratio, capital_class = score(
            notice, positions, best, result["suppliers_count"], report, self.settings, live=trusted_fresh)
        result.update(difficulty=difficulty, risks=risks, profit_to_capital=profit_ratio, capital_class=capital_class)
        if doc_errors or not trusted_fresh or notice.status != "open" or not notice.deadline or notice.deadline <= utcnow():
            result.update(status="manual", reason=check_problem or "Нужна повторная проверка извещения или части документов")
        elif projection["profit_low"] is None:
            result.update(status="manual", reason="Недостаточно данных о расходах для подтверждения прибыльности")
        elif Decimal(projection["profit_low"]) <= 0:
            result.update(status="excluded", reason="Прибыль по верхней оценке расходов не положительна")
        else:
            result.update(status="verified", reason="", rating=rank)
        return result

    def run(self, number=None, acquire=True, refresh_products=False):
        run = self.store.start_run()
        progress = {"acquire": acquire, "stage": "Получение извещений" if acquire else "Обработка очереди", "found": None, "updated": 0,
                    "processed": 0, "filter_counts": {}, "errors": 0, "with_suppliers": 0, "verified": 0}
        self.store.progress(run, progress)
        initial = self.store.counters()
        started = monotonic()
        guard = Lock()
        active = {}
        counter = Counter()
        suppliers, products = set(), set()
        elapsed_total = 0.
        state = "done"
        def publish():
            duration = max(.001, monotonic() - started)
            counts = self.store.counters() - initial
            lookups = counts["cache_hits"] + counts["cache_misses"]
            progress.update(received=counts["received"], supplier_batches=counts["supplier_batches"], documents=counts["downloads"], llm_requests=counts["llm_requests"],
                            api_errors=sum(getattr(getattr(net,"throttle",None),"errors",0) for net in (self.eis_net,self.feed_net,self.vendor_net,self.search_net)) + counts["llm_errors"], cache_hit_percent=round(100*counts["cache_hits"]/lookups,1) if lookups else None,
                            active=dict(active), per_minute=round(progress["processed"] * 60 / duration, 1),
                            positions_per_minute=round(progress.get("positions", 0) * 60 / duration, 1),
                            suppliers=len(suppliers), products=len(products),
                            average_seconds=round(elapsed_total / max(1, progress["processed"]), 2))
            self.store.progress(run, progress)

        def phase(key, text):
            with guard:
                active[key] = text
                publish()
        self.phase = phase
        self.position_progress = lambda key, i, total: phase(key, f"Поиск товаров · проверено позиций {i} из {total}")

        async def execute():
            loop = asyncio.get_running_loop()
            wake = asyncio.Event()
            claimed = 0
            limit = 1 if number else self.settings.max_notices_per_scan

            def discovered(found, changed):
                with guard:
                    progress.update(found=found, updated=changed)
                    publish()
                loop.call_soon_threadsafe(wake.set)

            async def collect():
                try:
                    if acquire:
                        self.store.enqueue_due(min(self.settings.search_cache_hours or 1, self.settings.offer_max_age_hours, self.settings.document_cache_hours or 1))
                        found, changed, errors, sources_ok = await asyncio.to_thread(self.acquire, discovered)
                        with guard:
                            progress.update(found=found if sources_ok or found else None, updated=changed,
                                            sources_ok=sources_ok)
                            progress["errors"] += errors
                            publish()
                finally:
                    wake.set()

            async def worker():
                nonlocal claimed, elapsed_total
                while limit is None or claimed < limit:
                    wake.clear()
                    row = self.store.claim(number, tuple(active))
                    if row is None:
                        if producer.done():
                            return
                        await wake.wait()
                        continue
                    claimed += 1
                    key = row["number"]
                    begin = monotonic()
                    with guard:
                        active[key] = "Проверка извещения и документации"
                        progress["stage"] = "Обработка закупок"
                        publish()
                    try:
                        result = await asyncio.to_thread(self.process, row, refresh_products)
                        self.store.finish(row, result)
                        for name, stage in result["stages"].items():
                            if stage["passed"] is True:
                                counter[name] += 1
                        if result["suppliers_count"] or any(result["matches"].values()):
                            progress["with_suppliers"] += 1
                        if all(result["stages"].get(k, {}).get("passed") for k in ("law","nmck","status","region","subject","regime","participant")):
                            progress["screened"] = progress.get("screened", 0) + 1
                        for matches in result["matches"].values():
                            for item in matches:
                                if not item["issues"] and item["packs"] and item["stock"] and item["stock"] >= item["packs"]:
                                    progress["confirmed_matches"] = progress.get("confirmed_matches",0) + 1
                                offer = item["offer"]
                                products.add((offer["url"], offer.get("sku")))
                                suppliers.add(offer["supplier"])
                        progress["positions"] = progress.get("positions", 0) + len(result["positions"])
                        if result["status"] == "verified":
                            progress["verified"] += 1
                            if self.store.row(key)["state"] == "done":
                                await asyncio.to_thread(send, self.store, self.settings, Notice.model_validate_json(row["payload"]), result)
                    except Exception as exc:
                        self.store.finish(row, {"status": "error", "reason": f"Обработка прервана: {type(exc).__name__}"},
                                          error=type(exc).__name__)
                        progress["errors"] += 1
                    finally:
                        with guard:
                            active.pop(key)
                            elapsed_total += monotonic() - begin
                            progress["processed"] += 1
                            progress["filter_counts"] = dict(counter)
                            publish()
                        wake.set()

            async def monitor():
                while not finished.is_set():
                    try:
                        await asyncio.wait_for(finished.wait(), 3)
                    except asyncio.TimeoutError:
                        with guard:
                            publish()
            finished = asyncio.Event()
            heartbeat = asyncio.create_task(monitor())
            producer = asyncio.create_task(collect())
            tasks = [producer, *(worker() for _ in range(1 if number else self.settings.notice_workers))]
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            finished.set()
            await heartbeat
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

        asyncio.run(execute())
        if progress["errors"]:
            state = "error" if acquire and not progress.get("sources_ok") and progress["found"] is None else "partial"
        elif acquire and not self.settings.eis_enabled and not self.settings.feed_urls:
            state = "no_sources"
        progress["stage"] = {"done": "Обновление завершено", "partial": "Обновление с ошибками", "error": "Источники недоступны",
                             "no_sources": "Нет включённых источников извещений"}[state]
        self.store.progress(run, progress, state)
        return progress
