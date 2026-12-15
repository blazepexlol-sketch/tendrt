from decimal import Decimal, ROUND_HALF_UP

from app.legal.rules import antidumping, evaluated_price

ZERO = Decimal(0)
HUNDRED = Decimal(100)
DISCOUNTS = (0, 5, 10, 15, 20, 25, 30, 40)


def money(amount):
    return str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if amount is not None else None


def percent(numerator, denominator):
    return money(HUNDRED * numerator / denominator) if denominator else None


def worksheet_margin(goods, contract_before_import, *, delivery, inspector, reserve_percent,
                     tax_percent, import_discount_percent):
    """Profit and share from columns G/I/Q/S/T/U of the supplied workbook."""
    contract = contract_before_import * (1 - import_discount_percent / HUNDRED)
    base = goods + (delivery if delivery is not None else ZERO) + (inspector if inspector is not None else ZERO)
    expenses = base * (1 + reserve_percent / HUNDRED)
    tax = contract * tax_percent / HUNDRED
    profit = contract - expenses - tax
    return {
        "goods": money(goods), "delivery": money(delivery) if delivery is not None else None,
        "inspector": money(inspector) if inspector is not None else None,
        "expenses": money(expenses), "contract": money(contract), "tax": money(tax),
        "reserve_percent": str(reserve_percent), "tax_percent": str(tax_percent),
        "import_discount_percent": str(import_discount_percent),
        "profit": money(profit), "margin_percent": percent(profit, contract) if contract else None,
        "estimate": delivery is None or inspector is None,
    }


def calculate(notice, settings, merchandise, delivery, eligibility):
    costs = notice.costs
    variables = ("unloading", "packaging", "marking", "installation", "platform_fee",
                 "bank_guarantee_fee", "financing", "other")
    unknown = [name for name in variables if getattr(costs, name) is None]
    base = merchandise + delivery + sum((getattr(costs, name) or ZERO for name in variables), ZERO)
    reserve = Decimal(1) + settings.reserve_percent / HUNDRED
    cost_low = (base + (settings.unknown_extra_cost_min if unknown else ZERO)) * reserve
    cost_high = None if unknown and settings.unknown_extra_cost_max is None else (
        base + ((settings.unknown_extra_cost_max or ZERO) if unknown else ZERO)) * reserve
    source_low, source_high = cost_low, cost_high
    vat_rate = settings.vat_percent
    tax_rate = settings.tax_rate_percent
    vat_ratio = (vat_rate / (HUNDRED + vat_rate)) if vat_rate is not None else None
    income_ratio = tax_rate / HUNDRED if tax_rate is not None else None
    projected = settings.projection_discount
    capital_fields = (costs.refundable_bid, costs.refundable_contract, costs.refundable_warranty,
                      costs.buyer_advance_percent, costs.supplier_prepayment_percent,
                      costs.supplier_balance_after_customer_payment)
    capital_complete = all(item is not None for item in capital_fields)
    cash_bid = costs.refundable_bid or ZERO
    cash_contract = costs.refundable_contract or ZERO
    cash_warranty = costs.refundable_warranty or ZERO
    advance_rate = (costs.buyer_advance_percent or ZERO) / HUNDRED

    def vat(actual):
        return max(ZERO, actual * vat_ratio - settings.vat_input_credit) if vat_ratio is not None else None

    def post_tax(actual, cost):
        if cost is None or settings.tax_mode == "npd" or income_ratio is None or vat_ratio is None:
            return None
        net_revenue = actual - vat(actual)
        taxable = net_revenue if settings.tax_mode == "usn_income" else max(ZERO, net_revenue - cost)
        # Пользователь определяет применимую ставку и входящий НДС; расходы считаются в заданной модели.
        tax = taxable * income_ratio
        if settings.tax_mode == "usn_profit":
            tax = max(tax, net_revenue * Decimal("0.01"))
        return net_revenue - cost - tax

    def target_price(cost, target, net=False):
        if cost is None:
            return None
        if not net:
            return cost + target
        if post_tax(notice.nmck, cost) is None:
            return None
        lower, upper = ZERO, max(notice.nmck, cost + target + Decimal(1))
        for _ in range(20):
            if post_tax(upper, cost) >= target:
                break
            upper *= 2
        else:
            return None
        for _ in range(45):
            middle = (lower + upper) / 2
            if post_tax(middle, cost) < target:
                lower = middle
            else:
                upper = middle
        from decimal import ROUND_CEILING
        return upper.quantize(Decimal("0.01"), rounding=ROUND_CEILING)

    def peak_cash(actual, cost, contract_security):
        if cost is None:
            return None
        prepayment = merchandise * ((costs.supplier_prepayment_percent if costs.supplier_prepayment_percent is not None else HUNDRED) / HUNDRED)
        outstanding = merchandise - prepayment if costs.supplier_balance_after_customer_payment else ZERO
        advance = actual * advance_rate
        return max(cash_bid, contract_security, cash_warranty, prepayment + contract_security - advance,
                   cost - outstanding + contract_security + cash_warranty - advance)

    bids = []
    for discount in sorted(set(DISCOUNTS) | {projected}):
        actual = notice.nmck * (1 - Decimal(discount) / HUNDRED)
        anti = antidumping(notice, discount)
        secured = cash_contract
        if anti and settings.procurement_law == "44-FZ":
            baseline = max(cash_contract * Decimal("1.5"), actual * Decimal("0.10"), actual * advance_rate)
            if notice.smp_sonko is not True:
                baseline = max(baseline, notice.nmck * Decimal("0.10"))
            secured = baseline
        capital_low = peak_cash(actual, cost_low, secured)
        capital_high = peak_cash(actual, cost_high, secured)
        eval_price = evaluated_price(actual, eligibility, notice)
        upper_profit, lower_profit = actual - cost_low, actual - cost_high if cost_high is not None else None
        bids.append({
            "discount": discount, "contract_price": money(actual), "evaluated_price": money(eval_price),
            "profit_low": money(lower_profit), "profit_high": money(upper_profit),
            "net_profit_low": money(post_tax(actual, cost_high)), "net_profit_high": money(post_tax(actual, cost_low)),
            "margin_low": percent(lower_profit, actual) if lower_profit is not None else None,
            "return_on_cost_low": percent(lower_profit, cost_high) if lower_profit is not None else None,
            "capital_low": money(capital_low), "capital_high": money(capital_high),
            "antidumping": anti, "contract_security_model": money(secured), "vat_estimate": money(vat(actual)),
            "foreign_parity_against_eligible_same_bid": money(evaluated_price(actual, True, notice)) if eligibility is False else None,
        })
    break_even = target_price(cost_high, ZERO)
    break_even_net = target_price(cost_high, ZERO, True)
    warnings = []
    if unknown:
        warnings.append("Часть сопутствующих затрат неизвестна")
    if not capital_complete:
        warnings.append("Не все условия обеспечения и движения денежных средств подтверждены")
    if notice.price_only is not True:
        warnings.append("Ценовая модель не учитывает неценовые критерии")
    if settings.tax_mode == "npd":
        warnings.append("НПД не применяется к перепродаже закупленных товаров")
    elif tax_rate is None or vat_rate is None:
        warnings.append("Ставки пользователя не заданы. Прибыль после налогов не рассчитана")
    elif settings.tax_mode in {"manual", "osno_ip", "company"}:
        warnings.append("Налог рассчитан по заданной единой ставке и не заменяет полный расчёт режима")
    if any(bid["antidumping"] for bid in bids):
        warnings.append("При снижении от 25% проверяются ст. 37, добросовестность, обеспечение и специальные правила предмета закупки")
    return {
        "merchandise": money(merchandise), "delivery": money(delivery), "share": percent(merchandise, notice.nmck),
        "cost_low": money(source_low), "cost_high": money(source_high), "capital_complete": capital_complete,
        "break_even": money(break_even), "break_even_net": money(break_even_net),
        "max_discount": percent(notice.nmck - break_even, notice.nmck) if break_even is not None else None,
        "target_bid": money(target_price(cost_high, settings.target_profit)),
        "target_bid_net": money(target_price(cost_high, settings.target_profit, True)),
        "unknown_costs": unknown, "warnings": warnings, "bids": bids,
        "projection": next(bid for bid in bids if bid["discount"] == projected),
    }
