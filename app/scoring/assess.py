from collections import Counter
from datetime import timedelta
from decimal import Decimal
from statistics import median, mean

from app.core.models import utcnow
from app.finance.calculate import money, percent
from app.products.extract import key


def competition(notice, positions, contracts, now=None):
    now = now or utcnow()
    codes = {item.okpd2 for item in positions if item.okpd2}
    ktru = {item.ktru for item in positions if item.ktru}
    target_words = set(key(notice.title).split())
    quantities = {item.ktru or item.okpd2: item.quantity for item in positions if item.ktru or item.okpd2}
    comparable = []
    history = []
    for row in contracts:
        if not now - timedelta(days=366) <= row.ended_at <= now or row.price > row.nmck:
            continue
        if notice.customer_inn and row.customer_inn == notice.customer_inn:
            history.append(row.number)
        name_words = set(key(row.title).split())
        same_name = target_words and len(target_words & name_words) / len(target_words | name_words) >= 0.6
        if not (ktru.intersection(row.ktru) or (codes.intersection(row.okpd2) and same_name) or (not codes and same_name)):
            continue
        if any(code in row.quantities and not amount / 4 <= row.quantities[code] <= amount * 4
               for code, amount in quantities.items()):
            continue
        req = {key(r.name): key(r.value) for p in positions for r in p.requirements if r.operator == "eq"}
        if any(key(name) in req and req[key(name)] != key(value) for name, value in row.specification.items()):
            continue
        comparable.append(row)
    drops = [(item.nmck - item.price) * 100 / item.nmck for item in comparable]
    participants = [row.participants for row in comparable if row.participants is not None]
    middle = median(participants) if participants else None
    level = "unknown" if len(participants) < 3 else "low" if middle <= 2 else "high" if middle >= 5 else "medium"
    return {
        "level": level, "sample": len(comparable), "participants_median": middle,
        "accepted_median": median(accepted) if (accepted := [row.accepted for row in comparable if row.accepted is not None]) else None,
        "discount_mean": money(mean(drops)) if drops else None, "discount_median": money(median(drops)) if drops else None,
        "suppliers": Counter(row.supplier for row in comparable if row.supplier).most_common(10),
        "customer_history": history,
        "references": [row.model_dump(mode="json") for row in sorted(comparable, key=lambda item: item.ended_at, reverse=True)[:30]],
    }


def score(notice, positions, scenario, suppliers, history, settings, live=True):
    reasons = []
    difficulty = 1
    if len(positions) > 1:
        difficulty += min(3, len(positions) - 1)
        reasons.append(f"Товарных позиций: {len(positions)}")
    if suppliers < settings.preferred_suppliers_count:
        difficulty += 2 if suppliers <= 1 else 1
        reasons.append(f"Подтверждённых независимых поставщиков по наименее обеспеченной позиции: {suppliers}")
    if any(item.certificate_types or item.installation or item.assembly or item.warranty for item in positions):
        difficulty += 1
        reasons.append("Сертификаты, монтаж, сборка или гарантийные обязательства повышают сложность")
    if scenario["advantage"] is None:
        difficulty += 1
        reasons.append("Применимость преимущества требует подтверждения")
    if notice.max_delivery_days is None or notice.max_delivery_days <= 7:
        difficulty += 1
        reasons.append("Срок поставки короткий или неизвестен")
    projection = scenario["finance"]["projection"]
    capital = Decimal(projection["capital_high"]) if projection["capital_high"] is not None else None
    if capital is None or capital > settings.max_working_capital:
        difficulty += 1
        reasons.append("Потребность в капитале высока или известна только частично")
    if history["level"] == "high":
        difficulty += 1
        reasons.append("В исторической выборке высокая конкуренция")
    if not live:
        reasons.append("Актуальность извещения не проверена повторно")
    if not reasons:
        reasons.append("Одна позиция, достаточное число поставщиков и подтверждённая доставка")
    rating_profit = projection["profit_low"]
    profit = Decimal(rating_profit) if rating_profit is not None else Decimal(0)
    hours = (notice.deadline - utcnow()).total_seconds() / 3600 if notice.deadline else 0
    factors = {
        "profit": float(max(0, min(Decimal(1), profit / settings.target_profit))) if settings.target_profit else int(profit > 0),
        "match": 1.0, "reliability": min(1.0, suppliers / settings.preferred_suppliers_count)
        * (1.0 if all(offer["entity_verified"] is True for offer in scenario["offers"]) else 0.65),
        "competition": {"low": 1.0, "medium": 0.6, "high": 0.25, "unknown": 0.4}[history["level"]],
        "capital": 0.35 if capital is None else float(min(Decimal(1), settings.max_working_capital / max(1, capital))),
        "simplicity": max(0, (11 - difficulty) / 10),
        "timing": max(0, min(1, hours / 72)),
    }
    rating = round(100 * sum(factors[name] * weight for name, weight in settings.weights.items()) / sum(settings.weights.values()))
    ratio = percent(profit, capital) if capital and rating_profit is not None else None
    capital_class = None if capital is None else next(label for boundary, label in
                     ((30000, "до 30 тыс. ₽"), (50000, "30–50 тыс. ₽"), (70000, "50–70 тыс. ₽"),
                      (100000, "70–100 тыс. ₽"), (Decimal("Infinity"), "свыше 100 тыс. ₽")) if capital <= boundary)
    return rating, min(10, difficulty), reasons, ratio, capital_class
