from decimal import Decimal, InvalidOperation
import re

from app.core.models import Evidence, Position, Requirement

QUANTITY = re.compile(r"^[\d\s]+(?:[.,]\d+)?$")
NUMERIC = r"[-+]?\d+(?:[.,]\d+)?"
RANGE = re.compile(rf"^(?:от\s*)?({NUMERIC})\s*(?:до|[–—-])\s*({NUMERIC})(?:\s+(.+))?$", re.I)


def requirement(name, raw, evidence=None):
    raw = raw.strip()
    if matched := RANGE.fullmatch(raw):
        return Requirement(name=name, operator="range", value=matched[1], upper=matched[2],
                           unit=matched[3], evidence=evidence)
    pattern = rf"^(не менее|не более|более|менее|>=|<=|>|<|равно|точно)?\s*({NUMERIC})(?:\s*([^\d].*))?$"
    if matched := re.fullmatch(pattern, raw, re.I):
        operators = {"не менее": "ge", "не более": "le", "более": "gt", "менее": "lt",
                     ">=": "ge", "<=": "le", ">": "gt", "<": "lt"}
        return Requirement(name=name, operator=operators.get((matched[1] or "").lower(), "eq"),
                           value=matched[2], unit=matched[3], evidence=evidence)
    if re.search(r"\s+или\s+|\s*;\s*", raw, re.I):
        alternatives = [part.strip() for part in re.split(r"\s+или\s+|\s*;\s*", raw, flags=re.I) if part.strip()]
        return Requirement(name=name, operator="in", value=raw, alternatives=alternatives, evidence=evidence)
    return Requirement(name=name, operator="eq", value=raw, evidence=evidence)


def key(text):
    return re.sub(r"[^\w]+", " ", text.casefold().replace("ё", "е")).strip()


def from_sections(sections):
    specs = [s for s in sections if re.search(r"техническ|спецификац|описан.{0,14}объект|\b(?:тз|ооз)\b", s.document, re.I)]
    positions = {}
    incomplete = False
    totals = set()
    for section in specs:
        totals.update(int(i) for i in re.findall(r"(?:всего|итого)\s+(?:товарных\s+)?позиц\w*\s*[:=]?\s*(\d+)", section.text, re.I))
        if not section.table:
            continue
        for index, row in enumerate(section.table):
            headers = [key(value) for value in row]
            name_col = next((idx for idx, text in enumerate(headers) if re.search(r"^(наименование|товар|позиция)\b", text)), None)
            qty_col = next((idx for idx, text in enumerate(headers) if re.search(r"^(кол во|количество|объем)\b", text)), None)
            unit_col = next((idx for idx, text in enumerate(headers) if re.search(r"^(ед изм|единица|ед измерения)\b", text)), None)
            if None in {name_col, qty_col, unit_col}:
                continue
            for line_number, cells in enumerate(section.table[index + 1:], index + 2):
                if not any(cells):
                    continue
                if len(cells) <= max(name_col, qty_col, unit_col):
                    incomplete = True
                    continue
                name, number, unit = cells[name_col].strip(), cells[qty_col].strip(), cells[unit_col].strip()
                if not name or not unit or not QUANTITY.fullmatch(number):
                    if name and not re.match(r"итого|всего", name, re.I):
                        incomplete = True
                    continue
                try:
                    quantity = Decimal(re.sub(r"\s", "", number).replace(",", "."))
                except InvalidOperation:
                    incomplete = True
                    continue
                if quantity <= 0:
                    incomplete = True
                    continue
                identity = key(name)
                prior = positions.get(identity)
                if prior:
                    if (prior.quantity, key(prior.unit)) != (quantity, key(unit)):
                        incomplete = True
                    continue
                ev = Evidence(quote=" | ".join(cells)[:4000], document=section.document, url=section.url,
                              section=f"{section.location}, строка {line_number}")
                attrs, meta = [], {}
                for col, label in enumerate(headers):
                    value = cells[col].strip() if col < len(cells) else ""
                    if not value or col in {name_col, qty_col, unit_col} or not label or label in {"п п", "номер", "код", "n"}:
                        continue
                    if label in {"окпд2", "ктру", "артикул", "модель", "гост", "ту", "производитель"}:
                        meta[{"артикул": "sku", "модель": "model", "гост": "gost", "производитель": "manufacturer",
                              "ту": "tu"}.get(label, label)] = value
                    elif re.search(r"характеристик|параметр", label):
                        for line in value.splitlines():
                            if ":" in line:
                                attr, raw = line.split(":", 1)
                                if attr.strip() and raw.strip():
                                    attrs.append(requirement(attr.strip(), raw.strip(), ev))
                            elif line.strip():
                                incomplete = True
                    elif not re.search(r"цен[аы]|стоимост|сумма|номер|примечание", label):
                        attrs.append(requirement(row[col], value, ev))
                positions[identity] = Position(key=str(len(positions) + 1), name=name, quantity=quantity, unit=unit,
                                               evidence=ev, requirements=attrs, **meta)
            break
    return list(positions.values()), bool(positions) and totals == {len(positions)} and not incomplete
