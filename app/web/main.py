from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from io import BytesIO
import json
import os
from pathlib import Path
import logging
from logging.handlers import RotatingFileHandler
import re
import secrets
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from jinja2 import pass_context
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
import yaml

from app.core.models import DocumentRef, ImportBundle, Notice, Offer, Position, utcnow
from app.core.network import MAX_DOCUMENT, SourceError
from app.core.settings import ROOT, Settings, load_settings, save_settings
from app.database.store import Store
from app.filters.rules import STAGES, subject_exclusion
from app.legal.rules import ARTICLE14, DECREE1875, country_code
from app.matching.rules import DELIVERY_ISSUES, apply_manual_checks, fails_specification, inspect as inspect_offer, retail_in_russia
from app.scheduler.pipeline import CASE_LABELS, STATUS_LABELS, Pipeline
from app.scheduler.service import Scheduler
from app.sources.eis import notice_number
from app.web.export import generate

WEB = Path(__file__).parent
TABS = {
    "with_offers": "Найдены предложения", "all": "Все закупки", "in_budget": "Подходящие закупки", "verified": "Перспективные", "domestic": "Россия и ЕАЭС",
    "foreign": "Иностранные", "mixed": "Смешанные", "combined": "Комбинированные меры",
    "anomaly": "Аномально выгодные", "manual": "Ручная проверка", "favorite": "Избранное",
    "excluded": "Истёкшие", "costly": "Сверх бюджета поставки",
}
SOURCE_STATES = {"ok": "Доступен", "error": "Ошибка", "partial": "Частично", "paused": "Приостановлен",
                 "disabled": "Не настроен", "limited": "Лимит"}
REGIME = {"advantage": "Преимущество", "restriction": "Ограничение", "prohibition": "Запрет",
          "combined": "Комбинированные меры", "none": "Отсутствует", "unknown": "Не установлено"}
COMPETITION = {"low": "Низкая", "medium": "Средняя", "high": "Высокая", "unknown": "Недостаточно данных"}
MATCH_STATUS = {"pass": "Соответствует", "fail": "Не соответствует", "unknown": "Недостаточно данных", "n/a": "Не применимо"}
SORTS = {"rating": "По рейтингу", "nmck": "По НМЦК", "merchandise": "По стоимости товаров",
         "share": "По доле НМЦК", "profit": "По прибыли", "capital": "По капиталу", "deadline": "По сроку подачи",
         "suppliers": "По числу поставщиков", "difficulty": "По сложности", "profit_to_capital": "Прибыль / капитал",
         "title": "По названию", "origin": "По происхождению", "competition": "По конкуренции", "status": "По статусу"}


def rub(value):
    if value is None or value == "":
        return "—"
    val = Decimal(str(value)).quantize(Decimal("0.01"))
    return f"{val:,.0f}".replace(",", " ") + " ₽" if val == val.to_integral() else f"{val:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


@pass_context
def dt(context, value):
    if not value:
        return "—"
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return parsed.astimezone(ZoneInfo(context.get("timezone_name", "Europe/Moscow"))).strftime("%d.%m.%Y, %H:%M")


def interval(value):
    if not value:
        return "—"
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    hours = int((parsed - utcnow()).total_seconds() // 3600)
    if hours < 0:
        return "Срок истёк"
    if hours < 1:
        return "Менее часа"
    return f"{hours // 24} д. {hours % 24} ч." if hours >= 24 else f"{hours} ч."


templates = Jinja2Templates(directory=WEB / "templates")
templates.env.filters.update(rub=rub, dt=dt, interval=interval, tri=lambda v: "Да" if v is True else "Нет" if v is False else "Не подтверждено")
templates.env.globals.update(tabs=TABS, statuses=STATUS_LABELS, source_states=SOURCE_STATES, regime=REGIME,
                             cases=CASE_LABELS, competition=COMPETITION, matches_status=MATCH_STATUS, stages=STAGES, sorts=SORTS)


def ready_for_manual_review(result, row_state):
    budget = result.get("purchase_budget") or {}
    stages = result.get("stages", {})
    required = ("law", "nmck", "status", "region", "subject", "regime", "participant")
    return (row_state == "done" and result["status"] in {"manual", "verified"}
            and all(stages.get(key, {}).get("passed") is True for key in required)
            and stages.get("capital", {}).get("passed") is not False
            and budget.get("policy") == "goods_price" and budget.get("within_limit") is True
            and bool(budget.get("purchases")) and not budget.get("issues"))


SEARCH_BADGES = {
    "deferred": "Поиск отложен · источник недоступен",
    "pending": "Поиск ещё не начат",
    "working": "Идёт поиск товаров",
    "done": "Поиск завершён · есть предложения",
    "no_results": "Поиск завершён · ничего не найдено",
}


def search_progress(rows):
    states = {}
    found = set()
    for row in rows:
        number, stage = row["number"], row["stage"]
        if stage == "started":
            states[number] = "working"
            found.discard(number)
        elif stage in {"found", "saved"}:
            found.add(number)
            states.setdefault(number, "working")
        elif stage == "finished":
            states[number] = "done" if number in found else "no_results"
        elif stage == "deferred":
            states[number] = "deferred"
        elif stage == "no_results":
            states[number] = "no_results"
        else:
            states.setdefault(number, "working")
    return states


def data_entries(store, number=None):
    settings = load_settings()
    delivery_city = settings.delivery_city
    eligible_offers = defaultdict(list)
    with store.db() as db:
        clause, args = (" WHERE number=?", (number,)) if number else ("", ())
        search_states = search_progress(db.execute("SELECT number, stage FROM search_events" + clause + " ORDER BY id", args))
        reviews = defaultdict(dict)
        for decision in db.execute("SELECT number, check_key, decision FROM manual_checks" + clause, args):
            reviews[decision["number"]][decision["check_key"]] = decision["decision"]
        for row in db.execute("SELECT number, payload FROM offers" + clause, args):
            offer = Offer.model_validate_json(row["payload"])
            if retail_in_russia(offer, delivery_city):
                eligible_offers[row["number"]].append(offer)
    rows = []
    source_rows = [store.row(number)] if number else store.rows()
    for row in source_rows:
        if row is None:
            continue
        result = json.loads(row["result"]) if row["result"] else {"status": "queued", "reason": "В очереди на анализ"}
        payload = json.loads(row["payload"])
        notice_data = result.get("notice") or payload
        if subject_exclusion(Notice.model_validate(payload), settings, strict_goods=row["origin"].startswith("eis")):
            continue
        if result.get("positions") or notice_data is not payload:
            analyzed = Notice.model_validate({**notice_data, "positions": result.get("positions") or notice_data["positions"]})
            if subject_exclusion(analyzed, settings):
                continue
        # Apply the same selection to results saved before strict matching.
        result.pop("supplier_links", None)
        result.pop("supplier_title_links", None)
        item = {"notice": notice_data, "result": result}
        accepted, rejected_count = load_supplier_matches(
            item, eligible_offers[row["number"]], settings, reviews[row["number"]]
        )
        result["scenarios"] = [scenario for scenario in result.get("scenarios", [])
                               if all((part["position"], part["url"]) in accepted
                                      for part in scenario.get("purchase", []))]
        if result.get("best") and result["best"] not in result["scenarios"]:
            result.update(best=None, rating=None)
            if result["status"] in {"verified", "costly", "anomaly"}:
                result.update(status="manual", reason="Требуется пересчёт по рублёвым предложениям в России")
        budget = result.get("purchase_budget") or {}
        if budget and budget.get("policy") != "goods_price":
            result["purchase_budget"] = {"max_percent": str(settings.purchase_cost_max_percent),
                                         "maximum": str(Decimal(notice_nmck) * settings.purchase_cost_max_percent / 100)
                                         if (notice_nmck := (result.get("notice") or json.loads(row["payload"])).get("nmck")) else None}
        elif budget.get("purchases") and (budget.get("issues") != [] or
                                        any((purchase["position"], purchase["url"]) not in accepted for purchase in budget["purchases"])):
            result["purchase_budget"] = {key: budget[key] for key in
                                         ("min_percent", "max_percent", "minimum", "maximum") if key in budget}
        margin = budget.get("worksheet_margin") or {}
        if any((purchase["position"], purchase["url"]) not in accepted for purchase in margin.get("purchases", [])):
            (result.get("purchase_budget") or {}).pop("worksheet_margin", None)
        notice = notice_data
        notice["checked_at"] = payload["checked_at"]
        if (notice.get("status") == "unknown" and result.get("reason") == "Подача заявок не подтверждена"):
            result["reason"] = "Ожидает пересчёта по цене товаров"
        if row["excluded"]:
            result = {**result, "status": "excluded", "reason": "Исключена пользователем", "rating": None}
        elif notice["deadline"] and datetime.fromisoformat(notice["deadline"]) <= utcnow() and result["status"] != "excluded":
            result = {**result, "status": "expired", "reason": "Срок подачи заявок истёк", "rating": None}
        elif result["status"] == "verified" and result.get("analysis_at") and (
                utcnow() - datetime.fromisoformat(result["analysis_at"])).total_seconds() > 7200:
            result = {**result, "status": "manual", "reason": "Требуется повторная проверка актуальности", "rating": None}
        if result["status"] != "excluded":
            rows.append({"notice": notice, "result": result, "favorite": bool(row["favorite"]),
                         "excluded": bool(row["excluded"]), "offer_count": sum(map(len, result["matches"].values())), "rejected_offer_count": rejected_count,
                         "manual_rejections": item["manual_rejections"],
                         "ready_for_review": ready_for_manual_review(result, row["state"]),
                         "search_state": search_states.get(row["number"], "pending")})
    return rows


def load_supplier_matches(item, offers, settings, reviews):
    notice = Notice.model_validate(item["notice"])
    result = item["result"]
    positions = [Position.model_validate(row) for row in result.get("positions") or notice.positions]
    accepted, rejected_count = set(), 0
    result["matches"] = {}
    item["manual_rejections"] = []
    for position in positions:
        candidates = []
        quality = {}
        for offer in offers:
            if offer.position_key not in {None, position.key}:
                continue
            match = inspect_offer(position, offer, notice, settings)
            if not match.checked_identity and offer.position_key != position.key:
                continue
            apply_manual_checks(position, match, reviews, settings)
            if fails_specification(position, match):
                rejected_count += 1
                item["manual_rejections"].extend({
                    "position": position.name, "product": offer.name, "supplier": offer.supplier,
                    "name": check["name"], "review_key": check["review_key"],
                } for check in match.checks if check.get("manual") and check["status"] == "fail")
                continue
            quality[id(match)] = ("Подтверждённое соответствие" if (
                not match.issues and notice.positions_complete and position.evidence and match.packs
                and match.full_packs and match.full_packs >= match.packs and all(
                    req.evidence for req in position.requirements if req.mandatory))
                else "Вероятное соответствие" if match.checked_identity and any(c["status"] == "pass" for c in match.checks)
                else "Частичное соответствие")
            accepted.add((position.key, str(offer.url)))
            match.issues[:] = [issue for issue in match.issues if issue not in DELIVERY_ISSUES]
            candidates.append(match)
        candidates.sort(key=lambda match: (bool(match.issues), len(match.issues), match.offer.price is None))
        result["matches"][position.key] = [
            {"offer": match.offer.model_dump(mode="json"), "checks": match.checks, "issues": match.issues, "quality":quality[id(match)],
             "packs": match.packs, "stock": match.full_packs}
            for match in candidates
        ]
    if positions and not result.get("positions"):
        result["positions"] = [position.model_dump(mode="json") for position in positions]
    return accepted, rejected_count


def matches_tab(row, tab, settings):
    result = row["result"]
    state = result["status"]
    if tab == "all":
        return settings.show_below_minimum_cost or state != "anomaly"
    if tab == "with_offers":
        return state not in {"excluded", "expired"} and bool(row.get("offer_count"))
    if tab == "in_budget":
        stages = result.get("stages", {})
        passed_filters = all(stages.get(key, {}).get("passed") is not False
                             for key in ("law", "nmck", "status", "region", "subject", "regime", "participant", "capital"))
        budget = result.get("purchase_budget") or {}
        return (passed_filters and not row["excluded"] and state not in {"excluded", "expired", "queued", "error"}
                and budget.get("policy") == "goods_price" and budget.get("within_limit") is True
                and bool(budget.get("purchases")))
    if tab in {"domestic", "foreign", "mixed"}:
        return state not in {"excluded", "expired"} and any(item["type"] == tab and (
            tab != "domestic" or item["advantage"] is True) for item in result.get("scenarios", []))
    if tab == "manual":
        return state in {"manual", "insufficient", "quote", "queued", "error"}
    if tab == "favorite":
        return row["favorite"]
    if tab == "excluded":
        return state in {"excluded", "expired"}
    if tab == "combined":
        return settings.allow_combined_national_regime and row["notice"]["regime"] == "combined"
    if tab == "anomaly":
        return settings.show_below_minimum_cost and state == "anomaly"
    return tab == state


def table_fields(row):
    result, notice = row["result"], row["notice"]
    best = result.get("best") or {}
    finance = best.get("finance", {})
    project = finance.get("projection", {})
    budget = result.get("purchase_budget") or {}
    if budget.get("policy") == "goods_price" and budget.get("purchases"):
        finance = {**finance, "merchandise": budget["total"], "share": budget["share"]}
        project = {"profit_low": project.get("profit_low")}
    margin = budget.get("worksheet_margin") or {}
    return {
        "rating": result.get("rating"), "nmck": notice["nmck"], "merchandise": finance.get("merchandise"),
        "share": finance.get("share"), "profit": margin.get("profit", project.get("profit_low")), "capital": project.get("capital_high"),
        "deadline": notice["deadline"], "suppliers": result.get("suppliers_count"), "difficulty": result.get("difficulty"),
        "profit_to_capital": result.get("profit_to_capital"), "title": notice["title"],
        "origin": ",".join(best.get("origins", [])), "competition": (result.get("competition") or {}).get("level"),
        "status": result["status"],
    }


def filter_entries(rows, query, settings, default_tab="all"):
    tab = query.get("tab", default_tab)
    if tab not in TABS:
        tab = default_tab
    sort = query.get("sort", "rating")
    if sort not in SORTS:
        sort = "rating"
    q = query.get("q", "").casefold().strip()
    candidates = []
    for row in rows:
        values = table_fields(row)
        notice = row["notice"]
        haystack = " ".join(str(notice.get(k) or "") for k in ("title", "number", "customer", "delivery_address")).casefold()
        if not matches_tab(row, tab, settings) or (q and q not in haystack):
            continue
        if any(query.get(name) and str(values[name] or "").casefold().find(query[name].casefold()) < 0
               for name in ("origin", "competition", "status")):
            continue
        if query.get("advantage") in {"yes", "no", "unknown"}:
            actual = (row["result"].get("best") or {}).get("advantage")
            if actual is not {"yes": True, "no": False, "unknown": None}[query["advantage"]]:
                continue
        passes = True
        for numeric in ("rating", "nmck", "merchandise", "share", "profit", "capital", "suppliers", "difficulty"):
            for name, op in (("min", lambda a, b: a >= b), ("max", lambda a, b: a <= b)):
                value = query.get(f"{numeric}_{name}")
                if value:
                    try:
                        passes &= values[numeric] is not None and op(Decimal(str(values[numeric])), Decimal(value.replace(",", ".")))
                    except ArithmeticError:
                        passes = False
        for label, relation in (("min", lambda a, b: a >= b), ("max", lambda a, b: a <= b)):
            if query.get("deadline_" + label):
                deadline = datetime.fromisoformat(values["deadline"]).astimezone(ZoneInfo(settings.timezone)) if values["deadline"] else None
                passes &= deadline is not None and relation(deadline.date().isoformat(), query["deadline_" + label])
        if passes:
            candidates.append({**row, "values": values})
    textual = {"deadline", "title", "origin", "competition", "status"}
    known = [row for row in candidates if row["values"][sort] is not None]
    known.sort(key=lambda row: str(row["values"][sort]).casefold() if sort in textual else Decimal(str(row["values"][sort])),
               reverse=query.get("direction", "desc") == "desc")
    return known + [row for row in candidates if row["values"][sort] is None]


def create_app(store=None, run_scheduler=True):
    store = store or Store()
    scheduler = Scheduler(store)
    @asynccontextmanager
    async def life(app):
        if run_scheduler:
            log_dir = ROOT / "logs"
            log_dir.mkdir(exist_ok=True)
            logger = logging.getLogger("tender")
            if not logger.handlers:
                log = RotatingFileHandler(log_dir / "scanner.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
                log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
                logger.addHandler(log)
            scheduler.start()
        yield
        scheduler.stop()

    app = FastAPI(title="Tender Scanner", lifespan=life)
    app.state.store = store
    app.state.scheduler = scheduler
    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")
    release = os.getenv("TENDER_RELEASE_ARCHIVE")

    def render(request, name, **values):
        csrf = request.cookies.get("tender_csrf") or secrets.token_urlsafe(32)
        response = templates.TemplateResponse(request, name, {
            "request": request, "csrf": csrf, "release": bool(release), "search_badges": SEARCH_BADGES, "timezone_name": load_settings().timezone, **values,
        })
        if not request.cookies.get("tender_csrf"):
            response.set_cookie("tender_csrf", csrf, httponly=True, samesite="strict")
        response.headers["Cache-Control"] = "no-store"
        return response

    def protect(request, csrf):
        cookie = request.cookies.get("tender_csrf")
        if not cookie or not secrets.compare_digest(csrf, cookie):
            raise HTTPException(403, "Обновите страницу перед повторной отправкой формы")

    def redirect(path="/", message=None):
        from urllib.parse import urlencode
        return RedirectResponse(path + ("?" + urlencode({"message": message}) if message else ""), status_code=303)

    def usage():
        day = utcnow().astimezone(ZoneInfo(load_settings().timezone)).date().isoformat()
        with store.db() as db:
            rows = db.execute("SELECT input,output,usd FROM llm_usage WHERE day=?", (day,)).fetchall()
        return {"tokens": sum(row["input"] + row["output"] for row in rows),
                "usd": str(sum((Decimal(row["usd"]) for row in rows), Decimal(0)).quantize(Decimal("0.0001")))}

    @app.get("/")
    def dashboard(request: Request):
        settings = load_settings()
        rows = data_entries(store)
        counts = {tab: sum(matches_tab(row, tab, settings) for row in rows) for tab in TABS}
        stage_counts = Counter(key for row in rows for key, value in row["result"].get("stages", {}).items()
                               if value["passed"] is True)
        tab = request.query_params.get("tab", "all")
        tab = tab if tab in TABS else "all"
        visible_rows = filter_entries(rows, request.query_params, settings)
        show_partial = tab == "in_budget" and not visible_rows and not counts["in_budget"]
        if show_partial:
            visible_rows = filter_entries(rows, {**request.query_params, "tab": "with_offers"}, settings)
        show_inline = tab in {"all", "with_offers"} or show_partial
        if show_inline:
            for item in visible_rows:
                if item["search_state"] != "pending":
                    item["recent_search"] = store.search_events(item["notice"]["number"], limit=3)
        return render(request, "dashboard.html", tab=tab,
                      rows=visible_rows, show_inline=show_inline, show_partial=show_partial, counts=counts, stage_counts=stage_counts,
                      source_records=store.sources(), run=store.last_run(), usage=usage(), config=settings,
                      active="dashboard")

    @app.get("/notice/{number}")
    def detail(request: Request, number: str):
        item = next(iter(data_entries(store, number)), None)
        if item is None:
            raise HTTPException(404, "Извещение отсутствует")
        return render(request, "detail.html", item=item, documents=store.documents(number), history=store.history(number),
                      art14=ARTICLE14, decree=DECREE1875, active="dashboard")

    @app.post("/notice/{number}/action")
    def action(request: Request, number: str, action: str = Form(), csrf: str = Form()):
        protect(request, csrf)
        if store.row(number) is None:
            raise HTTPException(404)
        if action in {"favorite", "excluded"}:
            store.update_flag(number, action)
        elif action in {"refresh", "products"}:
            if not scheduler.submit(number, acquire=False, refresh=action == "products"):
                return redirect(f"/notice/{number}", "Выполняется другое обновление")
        else:
            raise HTTPException(400)
        return redirect(f"/notice/{number}")

    @app.post("/notice/{number}/review")
    def review_requirement(request: Request, number: str, review_key: str = Form(),
                           decision: str = Form(), csrf: str = Form(), country: str = Form("")):
        protect(request, csrf)
        if decision not in {"pass", "fail", "reset"} or not re.fullmatch(r"[a-f0-9]{64}", review_key):
            raise HTTPException(422, "Некорректная отметка")
        item = next(iter(data_entries(store, number)), None)
        if item is None:
            raise HTTPException(404, "Закупка отсутствует или скрыта")
        checks = {check.get("review_key"): check for rows in item["result"]["matches"].values()
                  for match in rows for check in match["checks"]}
        rejected = {entry["review_key"] for entry in item["manual_rejections"]}
        if review_key not in checks and not (decision == "reset" and review_key in rejected):
            raise HTTPException(409, "Характеристика изменилась. Обновите карточку.")
        if decision == "pass" and checks[review_key].get("requires_country"):
            code = country_code(country)
            if code is None:
                return redirect(f"/notice/{number}", "Укажите страну производства для подтверждения")
            decision = f"country:{code}"
        store.set_manual_check(number, review_key, decision)
        scheduler.submit(acquire=False)
        return RedirectResponse(f"/notice/{number}#supplier-offers", status_code=303)

    @app.get("/notice/{number}/documents.zip")
    def document_zip(number: str):
        item = store.row(number)
        if item is None:
            raise HTTPException(404)
        files = [doc for doc in store.documents(number) if doc["sha"] and (store.blobs / doc["sha"]).exists()]
        if not files:
            raise HTTPException(404, "Документы не сохранены")
        output = BytesIO()
        with ZipFile(output, "w", ZIP_DEFLATED) as archive:
            for index, file in enumerate(files, 1):
                name = Path(file["name"].replace(chr(92), "/")).name
                archive.write(store.blobs / file["sha"], f"{index:02d}-{name}")
        return Response(output.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="documents-{number}.zip"'})

    @app.get("/notice/{number}/file/{sha}")
    def document(number: str, sha: str):
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise HTTPException(404)
        entry = next((doc for doc in store.documents(number) if doc["sha"] == sha), None)
        if not entry or not (store.blobs / sha).exists():
            raise HTTPException(404)
        return FileResponse(store.blobs / sha, filename=entry["name"], media_type="application/octet-stream")

    @app.post("/scan")
    def scan(request: Request, csrf: str = Form()):
        protect(request, csrf)
        started = scheduler.submit()
        return redirect("/", "Обновление запущено" if started else "Обновление уже выполняется")

    @app.get("/sources")
    def sources(request: Request):
        return render(request, "sources.html", sources=store.sources(), run=store.last_run(), usage=usage(),
                      config=load_settings(), active="sources")

    @app.post("/sources/resume")
    def resume(request: Request, csrf: str = Form(), source: str = Form()):
        protect(request, csrf)
        if not store.paused(source):
            return redirect("/sources", "Источник не приостановлен")
        store.set_source(source, "partial", "Возобновлён вручную. Ожидается обновление.", resume=True)
        return redirect("/sources", "Источник возобновлён")

    @app.get("/settings")
    def settings_page(request: Request):
        settings = load_settings()
        raw = yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False, allow_unicode=True)
        return render(request, "settings.html", config=settings, raw=raw, active="settings")

    @app.post("/settings")
    def settings_change(request: Request, csrf: str = Form(), raw: str = Form()):
        protect(request, csrf)
        try:
            if len(raw) > 40000:
                raise ValueError("Размер настроек превышает лимит")
            settings = Settings.model_validate(yaml.safe_load(raw))
            save_settings(settings)
            store.enqueue()
        except (ValueError, yaml.YAMLError, OSError, KeyError) as exc:
            return render(request, "settings.html", raw=raw, error=str(exc)[:650], config=load_settings(), active="settings")
        scheduler.submit(acquire=False)
        return redirect("/settings", "Настройки сохранены")

    @app.get("/import")
    def import_page(request: Request):
        return render(request, "import.html", active="import")

    @app.get("/import/schema.json")
    def schema():
        return ImportBundle.model_json_schema()

    @app.post("/import")
    async def import_data(request: Request, csrf: str = Form(), eis_url: str = Form(""), number: str = Form(""),
                          bundle: UploadFile | None = File(None), documents: list[UploadFile] = File(default_factory=list)):
        protect(request, csrf)
        cfg = load_settings()
        try:
            payload = ImportBundle()
            if bundle and bundle.filename:
                body = await bundle.read(MAX_DOCUMENT + 1)
                if len(body) > MAX_DOCUMENT:
                    raise ValueError("Файл импорта превышает 24 МБ")
                payload = ImportBundle.model_validate_json(body)
            if eis_url.strip():
                if not notice_number(eis_url.strip()):
                    raise ValueError("Укажите ссылку на карточку извещения ЕИС")
                def fetch():
                    pipeline = Pipeline(store, cfg)
                    try:
                        return pipeline.fetch_eis(eis_url.strip())
                    finally:
                        pipeline.close()
                payload.notices.append(await run_in_threadpool(fetch))
            if documents and documents[0].filename:
                if not number and len(payload.notices) == 1:
                    number = payload.notices[0].number
                target = next((n for n in payload.notices if n.number == number), None)
                if not target:
                    stored = store.row(number)
                    if stored:
                        target = Notice.model_validate_json(stored["payload"])
                        payload.notices.append(target)
                if not target:
                    raise ValueError("Документы необходимо привязать к импортированному извещению")
                if len(documents) > 24:
                    raise ValueError("За один раз можно приложить 24 документа")
                total = 0
                for file in documents:
                    body = await file.read(MAX_DOCUMENT + 1)
                    total += len(body)
                    if not body or len(body) > MAX_DOCUMENT or total > MAX_DOCUMENT * 3:
                        raise ValueError("Файл пуст или превышен лимит 24 МБ на файл и 72 МБ на пакет")
                    name = Path((file.filename or "document").replace(chr(92), "/")).name
                    target.documents.append(DocumentRef(name=name, blob=store.save_blob(body)))
            if not (payload.notices or payload.offers or payload.contracts):
                raise ValueError("Добавьте ссылку, структурированный файл или документы к сохранённому извещению")
            for notice in payload.notices:
                store.put_notice(notice, "manual", force=True)
            for reference, offers in payload.offers.items():
                if not re.fullmatch(r"[0-9]{10,25}", reference):
                    raise ValueError("Ключ в offers должен быть номером извещения")
                store.put_offers(reference, offers)
                store.enqueue(reference)
            store.put_contracts(payload.contracts)
        except (ValidationError, ValueError, SourceError) as exc:
            error = str(exc)[:1200]
            store.set_source("Ручной импорт", "error", "Проверьте ссылку и формат файла")
            return render(request, "import.html", error=error, active="import")
        store.set_source("Ручной импорт", "ok", f"Принято извещений: {len(payload.notices)}. Групп предложений: {len(payload.offers)}")
        scheduler.submit(acquire=False)
        return redirect("/", "Импорт завершён. Данные поставлены в очередь")

    @app.get("/export/{extension}")
    def export(request: Request, extension: str, number: str | None = None):
        if extension not in {"xlsx", "csv", "html", "json"}:
            raise HTTPException(404)
        entries = data_entries(store)
        entries = [item for item in entries if item["notice"]["number"] == number] if number else filter_entries(
            entries, request.query_params, load_settings(), default_tab="all")
        content, kind = generate(entries, extension)
        return Response(content, media_type=kind, headers={
            "Content-Disposition": f'attachment; filename="tender-scanner.{extension}"',
            "X-Content-Type-Options": "nosniff",
        })

    @app.get("/download-project")
    def download_project():
        if not release or not Path(release).is_file():
            raise HTTPException(404)
        return FileResponse(release, filename="tender-scanner.zip", media_type="application/zip")

    @app.get("/search-log")
    def search_log(request: Request, number: str | None = None):
        return render(request, "search_log.html", number=number, active="search_log")

    @app.get("/api/search-log")
    def search_log_data(number: str | None = None, limit: int = Query(60, ge=1, le=100)):
        return {"events": store.search_events(number, limit)}

    @app.post("/api/mcp/notices/{number}/progress")
    def mcp_search_progress(request: Request, number: str, event: dict):
        protect(request, request.headers.get("X-Tender-CSRF", ""))
        row = store.row(number)
        if row is None or row["excluded"]:
            raise HTTPException(404, "Закупка отсутствует или скрыта")
        stage, note, position = event.get("stage"), event.get("note"), event.get("position")
        if not isinstance(stage, str) or stage not in {
            "started", "requirements", "searching", "checking", "found", "gap", "finished", "no_results",
        }:
            raise HTTPException(422, "Неизвестный этап поиска")
        if not isinstance(note, str) or not 1 <= len(note.strip()) <= 500:
            raise HTTPException(422, "Опишите этап в 1–500 символах")
        if position is not None and (not isinstance(position, str) or len(position) > 160):
            raise HTTPException(422, "Название позиции должно занимать до 160 символов")
        store.record_search_event(number, stage, note.strip(), position)
        return {"recorded": True, "url": f"http://127.0.0.1:3000/search-log?number={number}"}

    @app.get("/api/mcp/notices")
    def mcp_notices(category: str = "with_offers", query: str = Query("", max_length=250),
                    offset: int = Query(0, ge=0), limit: int = Query(10, ge=1, le=30)):
        if category not in {"with_offers", "in_budget", "all"}:
            raise HTTPException(422, "Неизвестная категория")
        entries = filter_entries(data_entries(store), {"tab": category, "q": query}, load_settings())
        return {"total": len(entries), "offset": offset, "notices": [
            {"number": row["notice"]["number"], "title": row["notice"]["title"],
             "eis_url": row["notice"]["url"], "deadline": row["notice"]["deadline"],
             "nmck": row["notice"]["nmck"], "status": row["result"]["status"],
             "offer_count": row["offer_count"], "rejected_offer_count": row["rejected_offer_count"],
             "goods_price": row["values"]["merchandise"],
             "ready_for_review": row["ready_for_review"], "search_state": row["search_state"]}
            for row in entries[offset:offset + limit]
        ]}

    @app.get("/api/mcp/notices/{number}")
    def mcp_notice(number: str, position_offset: int = Query(0, ge=0),
                   position_limit: int = Query(5, ge=1, le=10),
                   offer_limit: int = Query(5, ge=1, le=20), offer_offset: int = Query(0, ge=0)):
        item = next(iter(data_entries(store, number)), None)
        if item is None:
            raise HTTPException(404, "Извещение отсутствует")
        result = item["result"]
        notice = item["notice"]
        positions = result.get("positions", [])
        matches = result.get("matches", {})
        output = []
        for position in positions[position_offset:position_offset + position_limit]:
            offers = matches.get(position["key"], [])
            output.append({
                "position": position, "offer_count": len(offers), "offer_offset": offer_offset,
                "offers": [{"product": entry["offer"]["name"], "supplier": entry["offer"]["supplier"],
                            "url": entry["offer"]["url"], "price": entry["offer"]["price"],
                            "currency": entry["offer"]["currency"], "sku": entry["offer"]["sku"],
                            "pack_size": entry["offer"]["pack_size"], "stock": entry["stock"],
                            "issues": entry["issues"], "checks": entry["checks"]}
                           for entry in offers[offer_offset:offer_offset + offer_limit]],
            })
        return {"number": number, "title": notice["title"], "eis_url": notice["url"],
                "nmck": notice["nmck"], "deadline": notice["deadline"], "status": result["status"],
                "reason": result.get("reason"), "ready_for_review": item["ready_for_review"],
                "search_state": item["search_state"],
                "purchase_budget": result.get("purchase_budget"),
                "position_count": len(positions), "position_offset": position_offset, "positions": output,
                "rejected_offer_count": item["rejected_offer_count"]}

    @app.post("/api/mcp/notices/{number}/offers")
    def mcp_save_offers(request: Request, number: str, package: dict):
        protect(request, request.headers.get("X-Tender-CSRF", ""))
        row = store.row(number)
        if row is None or row["excluded"]:
            raise HTTPException(404, "Закупка отсутствует или скрыта")
        result = json.loads(row["result"]) if row["result"] else {}
        if result.get("status") in {"excluded", "expired"}:
            raise HTTPException(404, "Закупка скрыта или срок подачи истёк")
        notice = Notice.model_validate_json(row["payload"])
        if notice.deadline and notice.deadline <= utcnow():
            raise HTTPException(409, "Срок подачи истёк")
        positions = result.get("positions") or [position.model_dump() for position in notice.positions]
        keys = {position["key"] for position in positions}
        items = package.get("offers")
        if not isinstance(items, list) or not 1 <= len(items) <= 30:
            raise HTTPException(422, "Передайте от 1 до 30 предложений")
        settings = load_settings()
        try:
            offers = [Offer.model_validate(item) for item in items]
        except ValidationError as exc:
            raise HTTPException(422, "Предложение не соответствует схеме Offer") from exc
        for offer in offers:
            if offer.position_key not in keys:
                raise HTTPException(422, f"Ключ позиции {offer.position_key} отсутствует в закупке")
            if not retail_in_russia(offer, settings.delivery_city) or "price" not in offer.evidence:
                raise HTTPException(422, "Нужны цена в рублях, её источник и признаки продажи в России")
        store.put_offers(number, offers)
        store.record_search_event(number, "saved", f"Сохранено предложений: {len(offers)}. Закупка поставлена на пересчёт.")
        store.enqueue(number)
        scheduler.submit(acquire=False)
        return {"number": number, "saved": len(offers), "url": f"http://127.0.0.1:3000/notice/{number}#supplier-offers"}

    @app.get("/api/run")
    def run_api():
        return {"run": store.last_run()}

    @app.get("/api/status")
    def status_api():
        return {"run": store.last_run(), "sources": store.sources(), "llm": usage()}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


app = create_app()
