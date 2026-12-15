import os
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from app.database.store import digest


def send(store, settings, notice, result):
    if not settings.telegram_enabled or result["status"] != "verified":
        return
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        store.set_source("Telegram", "disabled", "Не настроены токен или чат")
        return
    scenario = result["best"]
    finance = scenario["finance"]
    projection = finance["projection"]
    stable = digest(str((notice.deadline, scenario["origins"], finance["merchandise"], finance["cost_high"],
                         scenario["advantage"], projection["profit_low"])))
    with store.db() as db:
        past = db.execute("SELECT fingerprint FROM notifications WHERE number=?", (notice.number,)).fetchone()
        if past and past[0] == stable:
            return
    report_base = (os.getenv("TENDER_PUBLIC_URL") or "").rstrip("/")
    report = f"\n{report_base}/notice/{notice.number}" if urlsplit(report_base).scheme in {"http", "https"} else ""
    capital = projection["capital_high"] or projection["capital_low"] or "недостаточно данных"
    advantage = {True: "да", False: "нет", None: "требует проверки"}[scenario["advantage"]]
    message = (
        f"Перспективная закупка\n\n{notice.title[:550]}\nНМЦК: {notice.nmck} ₽\n"
        f"Товары: {finance['merchandise']} ₽ ({finance['share']}%)\nПроисхождение: {', '.join(scenario['origins'])}\n"
        f"Преимущество: {advantage}\nСебестоимость, верхняя оценка: {finance['cost_high']} ₽\n"
        f"Прибыль до налогов при снижении на {projection['discount']}%: от {projection['profit_low']} ₽\n"
        f"Оборотный капитал: {capital} ₽\nСложность: {result['difficulty']}/10\nПоставщики: {result['suppliers_count']}\n"
        f"Окончание подачи: {notice.deadline.astimezone(ZoneInfo(settings.timezone)):%d.%m.%Y %H:%M}\n"
        f"Проверена по доступным данным\n{notice.url}{report}"
    )
    try:
        with httpx.Client(timeout=settings.timeout_seconds) as client:
            response = client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                   json={"chat_id": chat, "text": message, "link_preview_options": {"is_disabled": True}})
        if response.status_code != 200 or response.json().get("ok") is not True:
            store.set_source("Telegram", "error", f"HTTP {response.status_code}")
            return
    except (httpx.RequestError, ValueError) as exc:
        store.set_source("Telegram", "error", type(exc).__name__)
        return
    with store.db() as db:
        db.execute("INSERT OR REPLACE INTO notifications VALUES(?,?,datetime('now'))", (notice.number, stable))
    store.set_source("Telegram", "ok", "Уведомление отправлено")
