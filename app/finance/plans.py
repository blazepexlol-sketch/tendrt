from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING

from app.core.models import utcnow

from app.legal.rules import EAEU, advantage_eligibility, country_code
from app.matching.rules import Match, ratio, supplier_id
from app.suppliers.service import TYPE_PRIORITY

BEAM_WIDTH = 72
OFFER_LIMIT = 14
PAIR_LIMIT = 8


@dataclass
class Purchase:
    position: str
    match: Match
    packs: int
    unit_price: Decimal

    @property
    def offer(self):
        return self.match.offer

    @property
    def total(self):
        return self.packs * self.unit_price


def coverage_options(position, candidates, *, most_expensive=False):
    available = [item for item in candidates if not item.issues and item.packs and item.full_packs]
    def rank(item):
        price = item.price(min(item.packs, item.full_packs))
        if most_expensive:
            return (price is None, -(price or Decimal(0)), TYPE_PRIORITY[item.offer.supplier_type])
        return ((item.price(item.packs) or Decimal("Infinity")) * item.packs + (item.offer.delivery_cost or 0),
                TYPE_PRIORITY[item.offer.supplier_type])
    available.sort(key=rank)
    if not most_expensive:
        available = available[:OFFER_LIMIT]
    options = []
    for item in available:
        if item.packs <= item.full_packs and (price := item.price(item.packs)):
            options.append([Purchase(position.key, item, item.packs, price)])
    for first in available[:PAIR_LIMIT]:
        if first.packs <= 1:
            continue
        per_pack = first.offer.pack_size * ratio(first.offer.unit, position.unit)
        for second in available[:PAIR_LIMIT]:
            if supplier_id(first.offer) == supplier_id(second.offer):
                continue
            per_second = second.offer.pack_size * ratio(second.offer.unit, position.unit)
            pack_choices = {min(first.full_packs, first.packs - 1)}
            if first.offer.wholesale_min_packs and first.offer.wholesale_min_packs < first.packs:
                pack_choices.add(min(first.offer.wholesale_min_packs, first.full_packs))
            for n in sorted(pack_choices):
                remaining = position.quantity - n * per_pack
                m = int((remaining / per_second).to_integral_value(rounding=ROUND_CEILING))
                if not n or not 1 <= m <= second.full_packs:
                    continue
                a, b = first.price(n), second.price(m)
                if a and b:
                    options.append([Purchase(position.key, first, n, a), Purchase(position.key, second, m, b)])
    return options


def cost(purchases, enforce):
    merchandise = sum((item.total for item in purchases), Decimal(0))
    shipping = {}
    totals, minimum = defaultdict(Decimal), defaultdict(Decimal)
    inventory, stock = Counter(), {}
    extra_cost = Decimal(0)
    for index, item in enumerate(purchases):
        offer = item.offer
        seller = supplier_id(offer)
        sku = (seller, offer.sku or str(offer.url))
        inventory[sku] += item.packs
        if offer.stock_packs is not None:
            stock[sku] = min(stock.get(sku, offer.stock_packs), offer.stock_packs)
        totals[seller] += item.total
        minimum[seller] = max(minimum[seller], offer.order_min or Decimal(0))
        shipment = (seller, offer.delivery_group or index)
        shipping[shipment] = max(shipping.get(shipment, Decimal(0)), offer.delivery_cost or Decimal(0))
        extra_cost += offer.import_extra_cost or Decimal(0)
    if any(count > stock[sku] for sku, count in inventory.items() if sku in stock) or (
        enforce and any(totals[seller] < floor for seller, floor in minimum.items())
    ):
        return None
    return merchandise, sum(shipping.values(), extra_cost)


def origin_group(items):
    origins = {country_code(item.offer.country) in EAEU for item in items}
    return "mixed" if len(origins) > 1 else "domestic" if True in origins else "foreign"


def budget_rank(amount, notice, settings):
    lower = notice.nmck * settings.purchase_cost_min_percent / 100
    upper = notice.nmck * settings.purchase_cost_max_percent / 100
    return (not lower <= amount <= upper, max(Decimal(0), lower - amount, amount - upper))


def plans(notice, positions, matches, settings, *, cheapest=False, most_expensive=False):
    pool = {(): [[]]}
    for position in positions:
        options = coverage_options(position, matches[position.key], most_expensive=most_expensive)
        if not options:
            return []
        extended = defaultdict(list)
        for current in (part for paths in pool.values() for part in paths):
            for option in options:
                candidate = current + option
                price = cost(candidate, False)
                if price is None:
                    continue
                group = origin_group(candidate)
                if group == "mixed" and not settings.allow_mixed_origin:
                    continue
                inclusion = (group, len({supplier_id(item.offer) for item in candidate}) == 1)
                extended[inclusion].append((sum(price), candidate))
        pool = {group: [items for _, items in sorted(rows, key=lambda row: row[0], reverse=most_expensive)[:BEAM_WIDTH]]
                for group, rows in extended.items()}
    ranked = defaultdict(list)
    for candidate in (part for paths in pool.values() for part in paths):
        price = cost(candidate, True)
        if price is None:
            continue
        offers = [item.offer for item in candidate]
        group = origin_group(candidate)
        eligibility = advantage_eligibility(notice, offers)
        if settings.require_national_advantage_eligibility and eligibility is not True:
            continue
        criterion = group, len({supplier_id(item) for item in offers}) == 1
        ranked[criterion].append((sum(price), price, candidate, eligibility))
    result = []
    for (group, single), candidates in ranked.items():
        if most_expensive:
            ranking = lambda row: (-row[1][0],)
        elif cheapest:
            ranking = lambda row: (row[0],)
        else:
            ranking = lambda row: (*budget_rank(row[1][0], notice, settings), row[0])
        _, price, candidate, eligibility = min(candidates, key=ranking)
        result.append((group, single, price, candidate, eligibility))
    return sorted(result, key=lambda row: sum(row[2]))


def budget_purchase(notice, positions, matches, settings):
    """Price a full basket using published product prices and known purchase units."""
    if not notice.nmck or not positions:
        return None
    upper = notice.nmck * settings.purchase_cost_max_percent / 100
    fresh_after = utcnow() - timedelta(hours=settings.offer_max_age_hours)
    pool = [(Decimal(0), [])]
    for position in positions:
        options = []
        for match in matches.get(position.key, ()):
            offer = match.offer
            if (not match.checked_identity or not match.packs or offer.currency not in {"RUB", "RUR"}
                or "price" not in offer.evidence or offer.checked_at < fresh_after
                or offer.availability == "out_of_stock"
                or (match.full_packs is not None and match.packs > match.full_packs)
                or any(check["status"] == "fail" for check in match.checks)
                or "Происхождение исключено в настройках" in match.issues):
                continue
            if price := match.price(match.packs):
                options.append(Purchase(position.key, match, match.packs, price))
        extended = [(subtotal + purchase.total, items + [purchase])
                    for subtotal, items in pool for purchase in options if subtotal + purchase.total <= upper]
        if not extended:
            return None
        ordered = sorted(extended, key=lambda candidate: candidate[0])
        pool = ordered if len(ordered) <= BEAM_WIDTH else [
            ordered[index * (len(ordered) - 1) // (BEAM_WIDTH - 1)] for index in range(BEAM_WIDTH)
        ]
    eligible = [(checked, items) for amount, items in pool
                if not budget_rank(amount, notice, settings)[0] and (checked := cost(items, True)) is not None]
    return min(eligible, key=lambda entry: (not all(not x.match.issues for x in entry[1]), sum(entry[0]))) if eligible else None
