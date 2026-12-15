from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import re
import json
from hashlib import sha256
from urllib.parse import urlsplit

from app.core.models import Evidence, Offer, Position, utcnow
from app.legal.rules import EAEU, country_code
from app.products.extract import NUMERIC, key

def retail_in_russia(offer, delivery_city):
    if (str(offer.currency or "").strip().upper() not in {"RUB", "RUR"}
            or not (offer.price or offer.wholesale_price)
            or offer.international_direct is True
            or offer.availability == "out_of_stock"):
        return False
    if offer.delivery_destination and "delivery" in offer.evidence:
        if key(offer.delivery_destination) in {key(delivery_city), "россия", "рф", "russia"} - {""}:
            return True
    if offer.entity_verified and re.fullmatch(r"[0-9]{10}|[0-9]{12}", offer.inn or ""):
        return True
    return (offer.url.host or "").lower().rstrip(".").endswith((".ru", ".xn--p1ai", ".рф"))


DELIVERY_ISSUES = frozenset({
    "Срок доставки не подтверждён или превышает срок закупки",
    "Доставка в город исполнения не подтверждена",
    "Стоимость и условия доставки не подтверждены",
    "Нет подтверждения таможенных и импортных расходов",
})


UNITS = {
    "мм": ("length", Decimal("0.001")), "mm": ("length", Decimal("0.001")),
    "см": ("length", Decimal("0.01")), "cm": ("length", Decimal("0.01")),
    "м": ("length", Decimal(1)), "m": ("length", Decimal(1)),
    "л": ("volume", Decimal(1)), "l": ("volume", Decimal(1)),
    "мл": ("volume", Decimal("0.001")), "ml": ("volume", Decimal("0.001")),
    "м3": ("volume", Decimal(1000)), "м³": ("volume", Decimal(1000)),
    "кг": ("weight", Decimal(1)), "kg": ("weight", Decimal(1)),
    "г": ("weight", Decimal("0.001")), "g": ("weight", Decimal("0.001")),
    "мг": ("weight", Decimal("0.000001")), "т": ("weight", Decimal(1000)),
    "вт": ("power", Decimal(1)), "w": ("power", Decimal(1)),
    "квт": ("power", Decimal(1000)), "kw": ("power", Decimal(1000)),
    "шт": ("piece", Decimal(1)), "штука": ("piece", Decimal(1)),
    "штук": ("piece", Decimal(1)), "piece": ("piece", Decimal(1)),
    "796": ("piece", Decimal(1)), "ед": ("piece", Decimal(1)),
    "лист": ("sheet", Decimal(1)), "листов": ("sheet", Decimal(1)),
    "г/м²": ("gram_per_area", Decimal(1)), "г/м2": ("gram_per_area", Decimal(1)),
    "кг/м²": ("gram_per_area", Decimal(1000)),
    "пач": ("pack", Decimal(1)), "пачка": ("pack", Decimal(1)),
    "упак": ("pack", Decimal(1)), "упаковка": ("pack", Decimal(1)),
    "компл": ("kit", Decimal(1)), "комплект": ("kit", Decimal(1)),
    "пара": ("pair", Decimal(1)), "пар": ("pair", Decimal(1)),
    "мес": ("month", Decimal(1)), "месяц": ("month", Decimal(1)),
    "м²": ("area", Decimal(1)), "м2": ("area", Decimal(1)),
    "%": ("percent", Decimal(1)),
}


def ratio(source, target):
    a, b = source.strip().casefold().rstrip("."), target.strip().casefold().rstrip(".")
    if a == b:
        return Decimal(1)
    if a in UNITS and b in UNITS and UNITS[a][0] == UNITS[b][0]:
        return UNITS[a][1] / UNITS[b][1]
    return None


def number(value):
    try:
        return Decimal(value.replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None


def compare(req, actual):
    if actual is None or not actual.strip():
        return "unknown" if req.mandatory else "n/a"
    if req.operator == "in":
        return "pass" if key(actual) in {key(x) for x in req.alternatives} else "fail"
    expected_text = req.value.strip()
    expected = number(expected_text)
    if req.operator == "eq" and expected is None:
        if expected_text.casefold().startswith(("не ниже ", "не выше ", "не менее ", "не более ")):
            return "pass" if key(actual) == key(expected_text.split(maxsplit=2)[2]) else "unknown"
        return "pass" if key(actual) == key(expected_text) else "fail"
    matched = re.fullmatch(rf"\s*({NUMERIC})\s*(.*?)\s*", actual)
    if not matched or expected is None:
        return "unknown"
    actual_value = number(matched[1])
    target_unit = req.unit or ""
    if target_unit and not matched[2]:
        return "unknown"
    multiplier = ratio(matched[2], target_unit)
    if multiplier is None:
        return "unknown"
    value = actual_value * multiplier
    upper = number(req.upper) if req.upper is not None else None
    if req.operator == "range":
        return ("pass" if expected <= value <= upper else "fail") if upper is not None else "unknown"
    return "pass" if {"eq": value == expected, "ge": value >= expected, "gt": value > expected,
                      "le": value <= expected, "lt": value < expected}[req.operator] else "fail"


def supplier_id(offer):
    host = urlsplit(str(offer.site or offer.url)).hostname or str(offer.url)
    return offer.inn or host.removeprefix("www.")


def identity(position, offer):
    if offer.position_key and offer.position_key != position.key:
        return False
    if position.sku and position.equivalents is not True:
        return bool(offer.sku and key(position.sku) == key(offer.sku))
    if position.model and position.equivalents is not True:
        return bool(offer.model and key(position.model) == key(offer.model))
    if offer.position_key == position.key and "identity" in offer.evidence:
        return True
    target = set(key(position.name).split())
    candidate = set(key(offer.name).split())
    return bool(target and len(target & candidate) / len(target) >= 0.75)


@dataclass
class Match:
    offer: Offer
    checks: list
    issues: list
    packs: int | None
    full_packs: int | None
    checked_identity: bool

    def price(self, packs):
        if self.offer.wholesale_price and self.offer.wholesale_min_packs and packs >= self.offer.wholesale_min_packs:
            return self.offer.wholesale_price
        return self.offer.price


def fails_specification(position, match):
    if any(check["status"] == "fail" and check["expected"].get("mandatory", True) for check in match.checks):
        return True
    if position.equivalents is True:
        return False
    return any(expected and actual and key(expected) != key(actual) for expected, actual in (
        (position.sku, match.offer.sku), (position.model, match.offer.model),
    ))


def apply_manual_checks(position, match, decisions, settings):
    for check in match.checks:
        if check["status"] != "unknown":
            continue
        offer = match.offer
        expected = {name: value for name, value in check["expected"].items() if name != "evidence"}
        signature = (position.key, position.name, position.ktru, position.okpd2, str(offer.url),
                     offer.supplier, offer.sku, offer.model, offer.name, check["name"], expected)
        review_key = sha256(json.dumps(signature, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        check["review_key"] = review_key
        decision = decisions.get(review_key)
        manual_country = None
        if check.get("requires_country") and isinstance(decision, str) and decision.startswith("country:"):
            manual_country = country_code(decision.removeprefix("country:"))
            if not manual_country:
                continue
            decision = "pass"
        if decision not in {"pass", "fail"}:
            continue
        if check.get("requires_country") and decision == "pass" and manual_country is None:
            continue
        check["status"] = decision
        check["manual"] = True
        name = check["name"]
        unresolved = {f"{name}: нет подтверждения", f"{name}: нет подтверждения или несоответствие", f"Нет документа: {name}"}
        if check.get("requires_country"):
            unresolved.add("Страна происхождения не подтверждена")
        match.issues[:] = [issue for issue in match.issues if issue not in unresolved]
        if manual_country:
            check["actual"] = manual_country
            match.offer = offer.model_copy(update={
                "country": manual_country,
                "origin_evidence": Evidence(quote=manual_country, document="Страна указана вручную", url=offer.url),
            })
            allowed = {country_code(value) for value in settings.allowed_origins.split(",")}
            if ((settings.allowed_origins.strip().casefold() != "all" and manual_country not in allowed)
                    or (not settings.allow_foreign_goods and manual_country not in EAEU)
                    or (position.origin_requirement and country_code(position.origin_requirement)
                        and manual_country != country_code(position.origin_requirement))):
                check["status"] = decision = "fail"
        if decision == "fail" and check["expected"].get("mandatory", True):
            match.issues.append(f"{name}: несоответствие по ручной проверке")
    return match


def inspect(position: Position, offer: Offer, notice, settings, now=None):
    now = now or utcnow()
    issues = []
    attrs = {key(name): value for name, value in offer.attributes.items()}
    checks = []
    for field in position.requirements:
        actual = attrs.get(key(field.name))
        outcome = compare(field, actual)
        checks.append({"name": field.name, "expected": field.model_dump(mode="json"), "actual": actual, "status": outcome})
        if field.mandatory and outcome != "pass":
            issues.append(f"{field.name}: {'несоответствие' if outcome == 'fail' else 'нет подтверждения'}")
    for field, value in (("ГОСТ", position.gost), ("ТУ", position.tu), ("Упаковка", position.packaging),
                         ("Гарантия", position.warranty), ("Страна происхождения", position.origin_requirement)):
        if not value:
            continue
        actual = (offer.country if field == "Страна происхождения" else attrs.get(key(field)))
        result = "pass" if actual and key(actual) == key(value) else "fail" if actual else "unknown"
        checks.append({"name": field, "expected": {"value": value}, "actual": actual, "status": result})
        if result != "pass":
            issues.append(f"{field}: нет подтверждения или несоответствие")
    for certificate in position.certificate_types:
        proof = next((item for name, item in offer.certificates.items() if key(name) == key(certificate)), None)
        checks.append({"name": certificate, "expected": {"value": "Обязательный документ"},
                       "actual": proof.quote if proof else None, "status": "pass" if proof else "unknown"})
        if not proof:
            issues.append(f"Нет документа: {certificate}")
    matched = identity(position, offer)
    if not matched:
        issues.append("Не подтверждена идентичность товара")
    if not offer.price and not (offer.wholesale_price and offer.wholesale_min_packs):
        issues.append("Цена отсутствует, требуется коммерческое предложение")
    if offer.price or offer.wholesale_price:
        if offer.currency not in {"RUB", "RUR"}:
            issues.append("Валюта цены неизвестна или требуется пересчёт")
        if "price" not in offer.evidence:
            issues.append("Нет источника цены")
    if offer.checked_at < now - timedelta(hours=settings.offer_max_age_hours) or offer.checked_at > now + timedelta(minutes=5):
        issues.append("Цена устарела или дата проверки некорректна")
    if offer.availability != "in_stock" or not offer.stock_packs or "stock" not in offer.evidence:
        issues.append("Недостаточно данных о доступном объёме")
    if notice.max_delivery_days is None or offer.delivery_days is None or offer.delivery_days > notice.max_delivery_days:
        issues.append("Срок доставки не подтверждён или превышает срок закупки")
    if settings.delivery_city and (not offer.delivery_destination or key(settings.delivery_city) != key(offer.delivery_destination)):
        issues.append("Доставка в город исполнения не подтверждена")
    if offer.delivery_cost is None or "delivery" not in offer.evidence:
        issues.append("Стоимость и условия доставки не подтверждены")
    if offer.international_direct is True and offer.import_extra_cost is None:
        issues.append("Нет подтверждения таможенных и импортных расходов")
    country = country_code(offer.country)
    allowed = {country_code(x) for x in settings.allowed_origins.split(",")}
    if country is None or not offer.origin_evidence:
        issues.append("Страна происхождения не подтверждена")
        checks.append({"name": "Страна производства", "expected": {"value": "Укажите страну происхождения"},
                       "actual": country, "status": "unknown", "requires_country": True})
    elif (settings.allowed_origins.strip().casefold() != "all" and country not in allowed) or (
        not settings.allow_foreign_goods and country not in EAEU
    ):
        issues.append("Происхождение исключено в настройках")
    unit_ratio = ratio(offer.unit, position.unit) if offer.unit else None
    packs = None
    if unit_ratio and offer.pack_size:
        packs = int((position.quantity / (offer.pack_size * unit_ratio)).to_integral_value(rounding=ROUND_CEILING))
    else:
        issues.append("Количество в упаковке или единица измерения не подтверждены")
    return Match(offer, checks, issues, packs, offer.stock_packs, matched)
