from datetime import timedelta
import re

from app.core.models import Regime, utcnow
from app.core.settings import Settings

STAGES = {
    "law": "Закон",
    "nmck": "НМЦК",
    "status": "Статус и срок подачи",
    "region": "Место поставки",
    "subject": "Поставка товаров",
    "regime": "Национальный режим",
    "participant": "Требования к участнику",
    "documents": "Документация",
    "suppliers": "Поставщики найдены",
    "matching": "Проверка характеристик",
    "finance": "Финансовый анализ",
    "cost": "Доля стоимости товаров",
    "capital": "Оборотный капитал",
}


MEDICAL_CODES = frozenset({"21", "26.60", "32.50", "75", "86"})
MEDICAL_CONTENT = re.compile(
    r"\b(?:медицин\w*|медоборудован\w*|медиздел\w*|лекарствен\w*|фармацевт\w*|"
    r"вакцин\w*|стоматолог\w*|офтальмолог\w*|рентген\w*|эндоскоп\w*|"
    r"флюорограф\w*|хирург\w*|анестези\w*|реанима\w*|кардиограф\w*|"
    r"гемодиализ\w*|диализ\w*|глюкометр\w*|тонометр\w*|стетоскоп\w*|"
    r"ветеринар\w*|аптечк\w*|шприц\w*|катетер\w*|инфузи\w*|протез\w*|"
    r"инвалидн\w+\s+коляс\w*|кресл\w*[- ]коляс\w*|"
    r"больниц\w*|поликлиник\w*|госпитал\w*|диспансер\w*|"
    r"родильн\w+\s+дом\w*|скор\w+\s+помощ\w*|здравоохранени\w*|"
    r"(?:гбуз|спбгбуз|гбузсо|гауз|гкуз|фгбуз|фкуз))\b",
    re.IGNORECASE,
)
FUEL_CODES = frozenset({"05", "06.20.10", "16.29.14.192", "19.20.21", "19.20.26.110", "19.20.28.110"})
FUEL_CONTENT = re.compile(
    r"\b(?:бензин(?:а|у|ом|е|ы|ов)?|топлив(?:о|а|у|ом|е|ам|ами|ах)|"
    r"дизтоплив\w*|керосин\w*|мазут\w*|гсм|"
    r"нефтепродукт\w+\s+по\s+.{0,30}карт\w*|топливн\w+\s+(?:карт\w*|талон\w*|брикет\w*|гранул\w*)|"
    r"(?:природн\w+|сжиженн\w+|горюч\w+)\s+газ\w*|пропан[-– ]бутан\w*|"
    r"дров(?:а|ам|ами|ах)?|уголь|угля|пеллет\w*|"
    r"(?:ai|аи|aи|аi)[ -]?(?:80|92|95|98|100))\b",
    re.IGNORECASE,
)
NON_GOODS_TITLE = re.compile(
    r"^\s*(?:(?:оказани\w*|предоставлени\w*|выполнени\w*)\s+"
    r"(?:(?:[а-яе]+)\s+){0,2}(?:услуг\w*|работ\w*)|услуг\w*\s+по\b|работы\s+по\b)",
    re.IGNORECASE,
)


def subject_exclusion(notice, settings, *, strict_goods=False):
    count = max(len(notice.positions), notice.position_count_hint or 0)
    if settings.max_positions is not None and count > settings.max_positions:
        return f"Позиций в закупке: {count}. Лимит: {settings.max_positions}"
    if settings.goods_only and (
        notice.goods_only is False or NON_GOODS_TITLE.search(notice.title)
        or (strict_goods and notice.goods_only is not True)
    ):
        return "Извещение не относится к поставке товаров"
    if settings.exclude_medical or settings.exclude_fuel:
        product_fields = [notice.title, *(position.name for position in notice.positions)]
        codes = [match[0] for position in notice.positions for code in (position.okpd2, position.ktru)
                 if code and (match := re.match(r"\d+(?:\.\d+)*", code.strip()))]
        if settings.exclude_fuel and (
            any(FUEL_CONTENT.search(field) for field in product_fields)
            or any(code == prefix or code.startswith(prefix + ".") for code in codes for prefix in FUEL_CODES)
        ):
            return "Закупка топлива"
        if settings.exclude_medical and (
            any(MEDICAL_CONTENT.search(field) for field in [*product_fields, notice.customer or ""])
            or any(code == prefix or code.startswith(prefix + ".") for code in codes for prefix in MEDICAL_CODES)
        ):
            return "Закупка связана с медициной"
    return None


def delivery_region(address):
    if not address:
        return None
    text = address.casefold().replace("ё", "е")
    if re.search(r"ленинградск\w+\s+обл|\bло\b", text):
        return 47
    if re.search(r"санкт[ -]петербург|\bспб\b|^78\s*[-–]", text):
        if re.search(r"москв|\d{2}\s*[-–]\s*[^;]*област", text) and not re.search(r"московск\w+\s+(?:проспект|шоссе|район)", text):
            return None
        return 78
    if re.search(r"\bг\.?\s*москва\b|^москва\b", text):
        return 77
    return None


def screen(notice, settings: Settings, now=None):
    now = now or utcnow()
    stages = {}
    def check(key, decision, reason, status="excluded"):
        stages[key] = {"passed": decision, "reason": reason if decision is not True else ""}
        if decision is not True:
            return ("manual" if decision is None else status, reason, stages)
        return None

    if reason := subject_exclusion(notice, settings):
        return check("subject", False, reason)
    active_deadline = None if notice.deadline is None else notice.deadline > now
    hours_ok = settings.min_hours_until_deadline is None or (
        notice.deadline is not None and notice.deadline >= now + timedelta(hours=settings.min_hours_until_deadline)
    )
    address_region = delivery_region(notice.delivery_address)
    region = address_region if address_region is not None else (notice.delivery_region if notice.delivery_address else None)
    if address_region is not None and notice.delivery_region is not None and address_region != notice.delivery_region:
        region = None
    region_ok = None if region is None else (not settings.regions or region in settings.regions)
    if region_ok is True and settings.delivery_city and region != 78:
        region_ok = settings.delivery_city.casefold() in notice.delivery_address.casefold()
    if region_ok is True and region == 78 and settings.delivery_city.casefold() not in {"", "санкт-петербург", "спб"}:
        region_ok = settings.delivery_city.casefold() in notice.delivery_address.casefold()

    checks = [
        ("law", None if not notice.law else notice.law == settings.procurement_law, "Закон закупки не соответствует фильтру или не установлен"),
        ("nmck", None if notice.nmck is None else settings.min_nmck <= notice.nmck <= settings.max_nmck, "НМЦК вне диапазона или неизвестна"),
    ]
    for key, decision, reason in checks:
        if result := check(key, decision, reason):
            return result
    if notice.status == "cancelled":
        return check("status", False, "Закупка отменена")
    if active_deadline is False:
        return check("status", False, "Срок подачи заявок истёк", "expired")
    if notice.status == "closed":
        return check("status", False, "Подача заявок завершена")
    if settings.active_only and active_deadline is None:
        return check("status", None, "Срок подачи заявок неизвестен")
    if not hours_ok:
        return check("status", None if notice.deadline is None else False, "До окончания подачи меньше заданного времени")
    check("status", True, "")
    if result := check("region", region_ok, "Фактическое место поставки не входит в выбранный регион или неизвестно"):
        return result
    excluded = any(word.casefold() in notice.title.casefold() for word in settings.excluded_keywords if word.strip())
    excluded = excluded or any(position.okpd2 and position.okpd2.startswith(code) for position in notice.positions
                               for code in settings.excluded_okpd2_codes if code.strip())
    subject_ok = False if excluded else notice.goods_only if settings.goods_only else True
    if result := check("subject", subject_ok, "Предмет закупки не подтверждён как поставка или исключён настройками"):
        return result
    regime = notice.regime
    regime_ok = None if regime == Regime.UNKNOWN or (regime != Regime.NONE and not notice.regime_evidence) else (
        (regime == Regime.COMBINED and settings.allow_combined_national_regime)
        or (settings.national_regime in {regime.value, "any"} and (
            regime not in {Regime.COMBINED, Regime.RESTRICTION, Regime.PROHIBITION}
            or (regime == Regime.RESTRICTION and settings.allow_restrictions)
            or (regime == Regime.PROHIBITION and settings.allow_prohibitions)
        ))
    )
    if result := check("regime", regime_ok, "Мера национального режима не проходит фильтр или недостаточно подтверждена"):
        return result
    for enabled, flag, label in (
        (settings.exclude_license_required, notice.requires_license, "лицензия участника"),
        (settings.exclude_sro_required, notice.requires_sro, "членство в СРО"),
        (settings.exclude_special_experience_required, notice.requires_experience, "специальный опыт"),
        (True, None if notice.smp_sonko is None else
         (None if settings.smp_sonko_eligible is None else not settings.smp_sonko_eligible) if notice.smp_sonko else False,
         "допуск СМП/СОНКО"),
    ):
        if enabled and flag is not False:
            return check("participant", None if flag is None else False, f"Нужна проверка или установлено требование: {label}")
    check("participant", True, "")
    return "screened", "", stages
