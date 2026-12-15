from decimal import Decimal
from functools import lru_cache
import gettext
import re

import pycountry

from app.core.models import Evidence, Notice, Offer, Regime

ARTICLE14 = "https://www.consultant.ru/document/cons_doc_LAW_144624/c360930e35e7953c74744ed45738094d9503d732/"
DECREE1875 = "https://www.consultant.ru/document/cons_doc_LAW_494318/92d969e26a4326c5d02fa79b8f9cf4994ee5633b/"
ARTICLE37 = "https://www.consultant.ru/document/cons_doc_LAW_144624/61657e3f731b9c26e662efa54b60c51fd48fded0/"
EAEU = {"RU", "BY", "KZ", "AM", "KG"}
COUNTRIES = {
    "россия": "RU", "российская федерация": "RU", "рф": "RU", "russia": "RU",
    "беларусь": "BY", "белоруссия": "BY", "belarus": "BY", "казахстан": "KZ", "kazakhstan": "KZ",
    "армения": "AM", "armenia": "AM", "кыргызстан": "KG", "киргизия": "KG", "kyrgyzstan": "KG",
    "китай": "CN", "кнр": "CN", "china": "CN", "турция": "TR", "turkey": "TR", "индия": "IN",
    "india": "IN", "германия": "DE", "germany": "DE", "вьетнам": "VN", "япония": "JP",
}


@lru_cache(maxsize=256)
def country_code(value):
    if not value:
        return None
    clean = value.strip().casefold()
    if clean in COUNTRIES:
        return COUNTRIES[clean]
    localized = gettext.translation("iso3166-1", pycountry.LOCALES_DIR, languages=["ru"], fallback=True)
    by_translation = next((country.alpha_2 for country in pycountry.countries
                           if localized.gettext(country.name).casefold() == clean), None)
    if by_translation:
        return by_translation
    try:
        return pycountry.countries.lookup(clean).alpha_2
    except LookupError:
        return None


def classify_regime(parts: list[Evidence]):
    found = set()
    explicit_none = False
    used = []
    for source in parts:
        text = re.sub(r"\s+", " ", source.quote.casefold()).replace("ё", "е")
        isolated = re.fullmatch(r"(преимущество|ограничение|запрет)", text.strip(" .:"))
        national = isolated or re.search(r"национальн\w+ режим|\b1875\b|(?:стать\w+|ст\.)\s*14\b|российск\w+ происхожд", text)
        if not national:
            continue
        if re.search(r"(условия,?\s*)?запреты,?\s*ограничения\s*(и|,)?\s*преимущества|запрет,\s*ограничение,\s*преимущество", text):
            continue
        if re.search(r"(?:национальн\w+ режим|меры национального режима).{0,55}(?:не применяется|не применяются|не установлены)", text):
            explicit_none = True
            used.append(source)
            continue
        for word, regime in (("преимуществ", Regime.ADVANTAGE), ("ограничен", Regime.RESTRICTION), ("запрет", Regime.PROHIBITION)):
            for match in re.finditer(rf"\b{word}\w*", text):
                before, after = text[:match.start()], text[match.end():]
                if re.search(r"(без|отсутствие|не устанавливается)\s+(?:(?:и|или)\s+|запрет\w*\s*[,и]+\s*)?$", before):
                    continue
                if re.match(r"[\s:—–-]*(не установлен\w*|не применя\w*|отсутству\w*|нет)\b", after):
                    continue
                if regime == Regime.ADVANTAGE and re.match(r".{0,28}\b(смп|сонко|инвалидов|уголовно-исполнительн)", after):
                    continue
                found.add(regime)
                if source not in used:
                    used.append(source)
    if len(found) > 1:
        return Regime.COMBINED, used
    if found:
        return next(iter(found)), used
    return (Regime.NONE if explicit_none else Regime.UNKNOWN), used


def bidder_requirement(lines, category):
    names = {
        "license": r"лицензи\w*",
        "sro": r"(?:\bсро\b|саморегулируем\w+ организаци\w*)",
        "experience": r"(?:опыт\w*|постановлени\w*\s*(?:№|n)?\s*2571|дополнительн\w+ требования)",
        "smp": r"(?:\bсмп\b|\bсонко\b|субъект\w* малого предпринимательства)",
    }
    possible_false = None
    for evidence in lines:
        text = evidence.quote.casefold()
        if not re.search(names[category], text):
            continue
        if re.search(r"не требу\w*|не установл\w*|не предъявл\w*|не применя\w*|отсутству\w*", text):
            possible_false = evidence
        elif category == "license" and re.search(r"лицензи\w*\s+на программн|лицензионн\w+ соглашени|лицензи\w* (изготовителя|производителя)", text):
            continue
        elif category == "smp":
            if re.search(r"только|исключительно|ограничение участия", text):
                return True, evidence
        elif re.search(r"участник|наличие|обязан|требуется|обязательно|2571|членство", text):
            return True, evidence
    return (False, possible_false) if possible_false else (None, None)


def advantage_eligibility(notice: Notice, offers: list[Offer]):
    if notice.regime not in {Regime.ADVANTAGE, Regime.COMBINED} or not notice.regime_evidence:
        return False if notice.regime == Regime.NONE else None
    if any(country_code(offer.country) not in EAEU and country_code(offer.country) for offer in offers):
        return False
    if notice.position_regimes_reviewed is not True:
        return None
    if not offers or any(country_code(item.country) is None or item.origin_eligible is not True or not item.origin_evidence
                         for item in offers):
        return None
    return True


def evaluated_price(actual: Decimal, eligibility: bool | None, notice: Notice):
    if eligibility is None or notice.law != "44-FZ":
        return None
    if not notice.method or not re.search(r"аукцион|конкурс|запрос котировок", notice.method, re.I):
        return None
    return actual * Decimal("0.85") if eligibility else actual


def antidumping(notice: Notice, discount: int):
    if notice.law != "44-FZ" or not notice.method:
        return None
    if not re.search(r"аукцион|конкурс", notice.method, re.I) or discount < 25:
        return False
    return True
