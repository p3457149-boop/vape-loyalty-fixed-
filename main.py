
from __future__ import annotations

import asyncio
import html
import json
import os
import random
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "5823290314"))
BASE_URL = os.getenv("BASE_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "change_me_webhook_secret")
PAYMENT_PRICE_RUB = int(os.getenv("PAYMENT_PRICE_RUB", "499"))
CURRENCY = os.getenv("CURRENCY", "RUB")
APP_NAME = os.getenv("APP_NAME", "TrustCheck Premium")
APPROVAL_THRESHOLD = int(os.getenv("APPROVAL_THRESHOLD", "72"))
MANUAL_THRESHOLD = int(os.getenv("MANUAL_THRESHOLD", "48"))
ANALYSIS_MIN_SEC = int(os.getenv("ANALYSIS_MIN_SEC", "9"))
ANALYSIS_MAX_SEC = int(os.getenv("ANALYSIS_MAX_SEC", "14"))
WEBHOOK_ENABLED = env_bool("WEBHOOK_ENABLED", True)
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "trustcheck.db")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if BOT_TOKEN else None
dp = Dispatcher()

FORM_STEPS = [
    ("consent", "Подтвердите согласие на обработку персональных данных.\n\nНапишите: <b>СОГЛАСЕН</b>"),
    ("full_name", "Введите ФИО клиента полностью:"),
    ("phone", "Введите номер телефона клиента:"),
    ("birth_year", "Введите год рождения клиента:"),
    ("city", "Введите город проживания:"),
    ("employment", "Где работает клиент / чем занимается:"),
    ("income", "Укажите ежемесячный доход клиента:"),
    ("purpose", "Цель проверки / зачем нужна оценка:"),
    ("notes", "Дополнительные сведения о клиенте или пусто, если нет:"),
]
active_forms: dict[int, dict[str, Any]] = {}

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db() -> None:
    conn = db_connect()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT,
            phone TEXT,
            birth_year TEXT,
            city TEXT,
            employment TEXT,
            income TEXT,
            purpose TEXT,
            notes TEXT,
            consent INTEGER DEFAULT 0,
            payment_status TEXT DEFAULT 'unpaid',
            payment_id TEXT,
            payment_url TEXT,
            score INTEGER,
            decision TEXT,
            approval_percent INTEGER,
            risk_percent INTEGER,
            report_text TEXT,
            created_at TEXT,
            analyzed_at TEXT
        )
    """)
    conn.commit()
    conn.close()

def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID

def clean_phone(phone: str) -> str:
    return re.sub(r"\D+", "", phone or "")

def parse_income(value: str) -> int:
    digits = re.sub(r"\D+", "", value or "")
    return int(digits) if digits else 0

def decision_title(decision: str) -> str:
    return {
        "approved": "ОДОБРЕНО",
        "manual": "РУЧНАЯ ПРОВЕРКА",
        "declined": "НЕ ОДОБРЕНО",
    }.get(decision, "НЕИЗВЕСТНО")

def main_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🆕 Новая проверка"), KeyboardButton(text="📜 Мои проверки")],
        [KeyboardButton(text="ℹ️ О сервисе")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛡 Админка")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

def payment_menu(user_id: int, paid: bool) -> ReplyKeyboardMarkup:
    rows = []
    if paid or is_admin(user_id):
        rows.append([KeyboardButton(text="🚀 Запустить анализ")])
    else:
        rows.append([KeyboardButton(text=f"💳 Оплатить {PAYMENT_PRICE_RUB} ₽"), KeyboardButton(text="✅ Проверить оплату")])
    rows.append([KeyboardButton(text="✏️ Заполнить заново"), KeyboardButton(text="📜 Мои проверки")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

def admin_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📊 Статистика"), KeyboardButton(text="🧾 Последние заявки")],
            [KeyboardButton(text="⏳ Ждут оплату"), KeyboardButton(text="⚠️ Самые рискованные")],
            [KeyboardButton(text="⚙️ Настройки"), KeyboardButton(text="📤 Экспорт JSON")],
            [KeyboardButton(text="🆕 Новая проверка"), KeyboardButton(text="📜 Мои проверки")],
        ],
        resize_keyboard=True,
    )

def start_form(user_id: int) -> None:
    active_forms[user_id] = {"step": 0, "data": {}}

def form_prompt(user_id: int) -> str:
    return FORM_STEPS[active_forms[user_id]["step"]][1]

def save_check(user_id: int, username: str | None, data: dict[str, Any]) -> int:
    conn = db_connect()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO checks (
            user_id, username, full_name, phone, birth_year, city, employment, income,
            purpose, notes, consent, payment_status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id, username or "", data.get("full_name",""), data.get("phone",""), data.get("birth_year",""),
            data.get("city",""), data.get("employment",""), data.get("income",""), data.get("purpose",""),
            data.get("notes",""), 1 if data.get("consent") else 0, "paid" if is_admin(user_id) else "unpaid", now_iso()
        ),
    )
    cid = int(cur.lastrowid)
    conn.commit(); conn.close()
    return cid

def get_check(check_id: int):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT * FROM checks WHERE id = ?", (check_id,))
    row = cur.fetchone(); conn.close(); return row

def get_latest_user_check(user_id: int):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT * FROM checks WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,))
    row = cur.fetchone(); conn.close(); return row

def list_user_checks(user_id: int, limit: int = 10):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT * FROM checks WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit))
    rows = cur.fetchall(); conn.close(); return rows

def list_recent_checks(limit: int = 12):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT * FROM checks ORDER BY id DESC LIMIT ?", (limit,))
    rows = cur.fetchall(); conn.close(); return rows

def list_unpaid_checks(limit: int = 12):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT * FROM checks WHERE payment_status != 'paid' ORDER BY id DESC LIMIT ?", (limit,))
    rows = cur.fetchall(); conn.close(); return rows

def list_risky_checks(limit: int = 12):
    conn = db_connect(); cur = conn.cursor()
    cur.execute("SELECT * FROM checks WHERE score IS NOT NULL ORDER BY score ASC, id DESC LIMIT ?", (limit,))
    rows = cur.fetchall(); conn.close(); return rows

def get_stats() -> dict[str, int]:
    conn = db_connect(); cur = conn.cursor()
    def one(query: str) -> int:
        cur.execute(query); row = cur.fetchone(); return int(row[0] or 0)
    data = {
        "all": one("SELECT COUNT(*) FROM checks"),
        "paid": one("SELECT COUNT(*) FROM checks WHERE payment_status = 'paid'"),
        "approved": one("SELECT COUNT(*) FROM checks WHERE decision = 'approved'"),
        "manual": one("SELECT COUNT(*) FROM checks WHERE decision = 'manual'"),
        "declined": one("SELECT COUNT(*) FROM checks WHERE decision = 'declined'"),
    }
    conn.close(); return data

def mark_paid(check_id: int, payment_id: str = "", payment_url: str = "") -> None:
    conn = db_connect(); cur = conn.cursor()
    cur.execute("UPDATE checks SET payment_status='paid', payment_id=?, payment_url=? WHERE id=?", (payment_id, payment_url, check_id))
    conn.commit(); conn.close()

def set_payment_pending(check_id: int, payment_id: str = "", payment_url: str = "") -> None:
    conn = db_connect(); cur = conn.cursor()
    cur.execute("UPDATE checks SET payment_status='pending', payment_id=?, payment_url=? WHERE id=?", (payment_id, payment_url, check_id))
    conn.commit(); conn.close()

def save_report(check_id: int, score: int, decision: str, approval_percent: int, risk_percent: int, report_text: str) -> None:
    conn = db_connect(); cur = conn.cursor()
    cur.execute("""
        UPDATE checks SET score=?, decision=?, approval_percent=?, risk_percent=?, report_text=?, analyzed_at=?
        WHERE id=?
    """, (score, decision, approval_percent, risk_percent, report_text, now_iso(), check_id))
    conn.commit(); conn.close()

async def create_payment(check_id: int, user_id: int):
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        payment_id = f"demo_{check_id}_{uuid.uuid4().hex[:8]}"
        payment_url = f"demo://payment/{payment_id}"
        set_payment_pending(check_id, payment_id, payment_url)
        return payment_id, payment_url
    url = "https://api.yookassa.ru/v3/payments"
    idem = str(uuid.uuid4())
    payload = {
        "amount": {"value": f"{PAYMENT_PRICE_RUB:.2f}", "currency": CURRENCY},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": BASE_URL or "https://example.com"},
        "description": f"Проверка клиента #{check_id}",
        "metadata": {"check_id": str(check_id), "user_id": str(user_id)},
    }
    auth = aiohttp.BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    async with aiohttp.ClientSession(auth=auth) as session:
        async with session.post(url, json=payload, headers={"Idempotence-Key": idem}) as response:
            data = await response.json(content_type=None)
            if response.status >= 400:
                raise RuntimeError(f"YooKassa error: {data}")
            payment_id = str(data.get("id", ""))
            payment_url = str(((data.get("confirmation") or {}).get("confirmation_url")) or "")
            set_payment_pending(check_id, payment_id, payment_url)
            return payment_id, payment_url

async def check_remote_payment(payment_id: str) -> str:
    if not payment_id:
        return "unpaid"
    if payment_id.startswith("demo_"):
        return "paid"
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return "pending"
    url = f"https://api.yookassa.ru/v3/payments/{payment_id}"
    auth = aiohttp.BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    async with aiohttp.ClientSession(auth=auth) as session:
        async with session.get(url) as response:
            data = await response.json(content_type=None)
            if response.status >= 400:
                return "pending"
            return str(data.get("status") or "pending")

def build_report(row):
    positives, risks, requests = [], [], []
    score = 46
    full_name = (row["full_name"] or "").strip()
    phone_raw = row["phone"] or ""
    phone = clean_phone(phone_raw)
    birth_year_text = (row["birth_year"] or "").strip()
    city = (row["city"] or "").strip()
    employment = (row["employment"] or "").strip()
    income_text = (row["income"] or "").strip()
    purpose = (row["purpose"] or "").strip()
    notes = (row["notes"] or "").strip()
    income = parse_income(income_text)

    if row["consent"]:
        score += 7; positives.append("Подтверждено согласие на обработку персональных данных.")
    else:
        score -= 35; risks.append("Нет подтвержденного согласия на обработку данных."); requests.append("Получить корректное согласие клиента.")
    if len(full_name.split()) >= 2:
        score += 6; positives.append("ФИО заполнено достаточно полно.")
    else:
        score -= 10; risks.append("ФИО заполнено неполно или слишком коротко."); requests.append("Уточнить полное ФИО.")
    if len(phone) >= 10:
        score += 8; positives.append("Номер телефона введён в полном формате.")
    else:
        score -= 12; risks.append("Номер телефона неполный или выглядит сомнительно."); requests.append("Проверить корректность телефона.")

    current_year = datetime.now().year
    age_text = "не определён"
    try:
        birth_year = int(birth_year_text)
    except Exception:
        birth_year = 0
    if 1940 <= birth_year <= current_year - 18:
        age = current_year - birth_year
        age_text = f"{age} лет"
        positives.append(f"Возраст клиента выглядит допустимым: около {age} лет.")
        score += 8 if 23 <= age <= 55 else 3
    else:
        score -= 15; risks.append("Год рождения отсутствует или введён некорректно."); requests.append("Уточнить дату рождения клиента.")
    if city:
        score += 4; positives.append("Указан город проживания.")
    else:
        score -= 6; risks.append("Не указан город проживания."); requests.append("Уточнить город проживания.")
    if len(employment) >= 4:
        score += 10; positives.append("Есть информация о занятости или источнике дохода.")
    else:
        score -= 10; risks.append("Нет достаточной информации о занятости."); requests.append("Уточнить место работы или сферу деятельности.")
    if income >= 120000:
        score += 12; positives.append("Доход высокий относительно базового скорингового порога.")
    elif income >= 70000:
        score += 8; positives.append("Доход выглядит приемлемым.")
    elif income >= 40000:
        score += 2; positives.append("Доход указан, но без большого запаса надежности."); risks.append("Доход средний, лучше запросить подтверждение.")
    elif income > 0:
        score -= 8; risks.append("Указанный доход низкий для уверенного одобрения."); requests.append("Запросить подтверждение дохода.")
    else:
        score -= 18; risks.append("Доход не указан или указан непонятно."); requests.append("Получить данные о доходе.")
    if len(purpose) >= 6:
        score += 4; positives.append("Цель проверки указана и понятна.")
    else:
        risks.append("Цель проверки описана слишком кратко."); requests.append("Уточнить цель и контекст сделки.")
    if notes and len(notes) >= 10:
        score += 4; positives.append("Есть дополнительные данные по клиенту.")
    else:
        risks.append("Дополнительных сведений мало, профиль клиента неполный."); requests.append("При необходимости запросить документы и дополнительные сведения.")

    random.seed(int(row["id"]))
    score += random.randint(-3, 3)
    score = max(3, min(97, score))
    decision = "approved" if score >= APPROVAL_THRESHOLD else "manual" if score >= MANUAL_THRESHOLD else "declined"
    approval_percent = max(3, min(99, score))
    risk_percent = max(1, min(99, 100 - score))
    summary = {
        "approved": "Профиль клиента выглядит достаточно стабильным по анкете.",
        "manual": "Есть спорные моменты, лучше провести ручную проверку и запросить подтверждения.",
        "declined": "Риск-профиль клиента слабый, автоматическое одобрение не рекомендуется.",
    }[decision]
    lines = [
        "🔎 <b>Подробный итог проверки</b>","",
        f"✅ <b>Статус:</b> {decision_title(decision)}",
        f"📊 <b>Балл доверия:</b> {score} / 100",
        f"📈 <b>Вероятность одобрения:</b> {approval_percent}%",
        f"📉 <b>Индекс риска:</b> {risk_percent}%",
        f"🧠 <b>Краткий вывод:</b> {html.escape(summary)}","",
        "👤 <b>Данные клиента</b>",
        f"• ФИО: {html.escape(full_name or 'не указано')}",
        f"• Телефон: {html.escape(phone_raw or 'не указано')}",
        f"• Возраст: {html.escape(age_text)}",
        f"• Год рождения: {html.escape(birth_year_text or 'не указано')}",
        f"• Город: {html.escape(city or 'не указано')}",
        f"• Занятость: {html.escape(employment or 'не указано')}",
        f"• Доход: {html.escape(income_text or 'не указано')}",
        f"• Цель проверки: {html.escape(purpose or 'не указано')}",
        f"• Доп. сведения: {html.escape(notes or 'не указано')}","",
        "🟢 <b>Положительные сигналы</b>",
    ]
    lines.extend([f"• {html.escape(x)}" for x in positives[:8]] or ["• Явных положительных сигналов недостаточно."])
    lines += ["", "🔴 <b>Факторы риска</b>"]
    lines.extend([f"• {html.escape(x)}" for x in risks[:8]] or ["• Критичных рисков не выявлено по текущей анкете."])
    lines += ["", "📌 <b>Что желательно запросить дополнительно</b>"]
    deduped = []
    for item in requests:
        if item not in deduped:
            deduped.append(item)
    lines.extend([f"• {html.escape(x)}" for x in deduped[:6]] or ["• Дополнительные подтверждения не обязательны."])
    lines += ["", "ℹ️ <b>Как читать результат</b>",
              "• ОДОБРЕНО — анкетный риск низкий, можно двигаться дальше.",
              "• РУЧНАЯ ПРОВЕРКА — нужны подтверждающие документы и ручная оценка.",
              "• НЕ ОДОБРЕНО — автоматическое решение выдавать не рекомендуется.","",
              "⚖️ <b>Примечание</b>",
              "Отчёт сформирован по анкете, полноте данных и внутренней риск-логике. Это не поиск скрытых баз и не нелегальный сбор персональной информации."]
    return score, decision, approval_percent, risk_percent, "\n".join(lines)

async def send_long_message(message: Message, text: str, reply_markup=None) -> None:
    limit = 3900
    chunks = [text[i:i+limit] for i in range(0, len(text), limit)] or [text]
    for i, chunk in enumerate(chunks):
        await message.answer(chunk, reply_markup=reply_markup if i == len(chunks)-1 else None)

async def run_analysis(message: Message, row) -> None:
    total = random.randint(ANALYSIS_MIN_SEC, ANALYSIS_MAX_SEC)
    chunk = max(1, total // 4)
    checkpoints = [
        ("⏳ Сверяю полноту анкеты...", chunk),
        ("🔎 Анализирую риск-профиль клиента...", chunk),
        ("🧠 Считаю индекс доверия и вероятность одобрения...", chunk),
        ("📄 Формирую подробный отчёт...", max(1, total - 3 * chunk)),
    ]
    for text, delay in checkpoints:
        await message.answer(text)
        await asyncio.sleep(delay)
    score, decision, approval_percent, risk_percent, report = build_report(row)
    save_report(int(row["id"]), score, decision, approval_percent, risk_percent, report)
    latest = get_check(int(row["id"]))
    await send_long_message(message, latest["report_text"] or report, reply_markup=admin_menu() if is_admin(message.from_user.id) else main_menu(message.from_user.id))

async def setup_webhook() -> None:
    if not bot or not BASE_URL or not WEBHOOK_ENABLED:
        return
    await bot.set_webhook(f"{BASE_URL}/telegram/{WEBHOOK_SECRET}")

async def process_update(data: dict[str, Any]) -> None:
    if not bot:
        return
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)

@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    text = (
        f"👋 <b>Добро пожаловать в {html.escape(APP_NAME)}</b>\n\n"
        "Заполните анкету клиента, оплатите проверку и получите подробный скоринговый отчёт "
        "с итогом: одобрено, ручная проверка или не одобрено.\n\n"
        "Нажмите <b>🆕 Новая проверка</b>, чтобы начать."
    )
    await message.answer(text, reply_markup=admin_menu() if is_admin(message.from_user.id) else main_menu(message.from_user.id))

@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await message.answer("Доступ закрыт.")
        return
    await message.answer("🛡 <b>Админ-панель открыта</b>", reply_markup=admin_menu())

@dp.message(F.text == "ℹ️ О сервисе")
async def about_service(message: Message) -> None:
    await message.answer(
        "ℹ️ <b>О сервисе</b>\n\n"
        "Сервис проводит скоринговую оценку по анкете клиента, полноте данных, логике заполнения и риск-профилю.\n\n"
        f"Для обычных пользователей одна проверка стоит <b>{PAYMENT_PRICE_RUB} ₽</b>.",
        reply_markup=admin_menu() if is_admin(message.from_user.id) else main_menu(message.from_user.id),
    )

@dp.message(F.text == "🆕 Новая проверка")
async def new_check(message: Message) -> None:
    start_form(message.from_user.id)
    await message.answer("Запускаю новую анкету клиента.\n\n" + FORM_STEPS[0][1], reply_markup=ReplyKeyboardRemove())

@dp.message(F.text == "✏️ Заполнить заново")
async def refill_form(message: Message) -> None:
    start_form(message.from_user.id)
    await message.answer("Анкета сброшена.\n\n" + FORM_STEPS[0][1], reply_markup=ReplyKeyboardRemove())

@dp.message(F.text == "📜 Мои проверки")
async def my_checks(message: Message) -> None:
    rows = list_user_checks(message.from_user.id)
    if not rows:
        await message.answer("Пока нет проверок. Нажмите <b>🆕 Новая проверка</b>.", reply_markup=admin_menu() if is_admin(message.from_user.id) else main_menu(message.from_user.id))
        return
    lines = ["📜 <b>Ваши последние проверки</b>", ""]
    for row in rows:
        decision = decision_title(row["decision"]) if row["decision"] else "ещё не анализировалась"
        lines.append(f"• <b>#{row['id']}</b> — {html.escape(row['full_name'] or 'без имени')} | оплата: {row['payment_status']} | итог: {decision}")
    await send_long_message(message, "\n".join(lines), reply_markup=admin_menu() if is_admin(message.from_user.id) else main_menu(message.from_user.id))

@dp.message(F.text == "📊 Статистика")
async def stats_view(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    stats = get_stats()
    await message.answer(
        "📊 <b>Статистика бота</b>\n\n"
        f"• Всего заявок: <b>{stats['all']}</b>\n"
        f"• Оплачено: <b>{stats['paid']}</b>\n"
        f"• Одобрено: <b>{stats['approved']}</b>\n"
        f"• Ручная проверка: <b>{stats['manual']}</b>\n"
        f"• Не одобрено: <b>{stats['declined']}</b>",
        reply_markup=admin_menu()
    )

@dp.message(F.text == "🧾 Последние заявки")
async def recent_requests(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    rows = list_recent_checks()
    lines = ["🧾 <b>Последние заявки</b>", ""]
    for row in rows:
        lines.append(f"• #{row['id']} — {html.escape(row['full_name'] or 'без имени')} | оплата: {row['payment_status']} | итог: {decision_title(row['decision']) if row['decision'] else 'ожидает анализа'}")
    await send_long_message(message, "\n".join(lines), reply_markup=admin_menu())

@dp.message(F.text == "⏳ Ждут оплату")
async def unpaid_requests(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    rows = list_unpaid_checks()
    if not rows:
        await message.answer("Нет заявок, ожидающих оплату.", reply_markup=admin_menu())
        return
    lines = ["⏳ <b>Заявки, ожидающие оплату</b>", ""]
    for row in rows:
        lines.append(f"• #{row['id']} — {html.escape(row['full_name'] or 'без имени')} | статус: {row['payment_status']}")
    await send_long_message(message, "\n".join(lines), reply_markup=admin_menu())

@dp.message(F.text == "⚠️ Самые рискованные")
async def riskiest_requests(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    rows = list_risky_checks()
    if not rows:
        await message.answer("Пока нет проанализированных заявок.", reply_markup=admin_menu())
        return
    lines = ["⚠️ <b>Самые рискованные проверки</b>", ""]
    for row in rows:
        lines.append(f"• #{row['id']} — {html.escape(row['full_name'] or 'без имени')} | балл: {row['score'] or '—'}/100 | итог: {decision_title(row['decision']) if row['decision'] else '—'}")
    await send_long_message(message, "\n".join(lines), reply_markup=admin_menu())

@dp.message(F.text == "⚙️ Настройки")
async def settings_view(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "⚙️ <b>Текущие настройки</b>\n\n"
        f"• Цена проверки: <b>{PAYMENT_PRICE_RUB} ₽</b>\n"
        f"• Порог одобрения: <b>{APPROVAL_THRESHOLD}</b>\n"
        f"• Порог ручной проверки: <b>{MANUAL_THRESHOLD}</b>\n"
        f"• Анализ: <b>{ANALYSIS_MIN_SEC}-{ANALYSIS_MAX_SEC} сек</b>\n"
        f"• YooKassa подключена: <b>{'да' if (YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY) else 'нет'}</b>\n"
        f"• Webhook включён: <b>{'да' if WEBHOOK_ENABLED else 'нет'}</b>",
        reply_markup=admin_menu(),
    )

@dp.message(F.text == "📤 Экспорт JSON")
async def export_json(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    rows = list_recent_checks(limit=100)
    payload = [{k: row[k] for k in row.keys()} for row in rows]
    text = "<pre>" + html.escape(json.dumps(payload, ensure_ascii=False, indent=2)[:3900]) + "</pre>"
    await send_long_message(message, text, reply_markup=admin_menu())

@dp.message(F.text == f"💳 Оплатить {PAYMENT_PRICE_RUB} ₽")
async def start_payment(message: Message) -> None:
    row = get_latest_user_check(message.from_user.id)
    if not row:
        await message.answer("Сначала заполните анкету через <b>🆕 Новая проверка</b>.")
        return
    if row["payment_status"] == "paid":
        await message.answer("Оплата уже подтверждена. Запускаю анализ.", reply_markup=payment_menu(message.from_user.id, paid=True))
        await run_analysis(message, row)
        return
    try:
        payment_id, payment_url = await create_payment(int(row["id"]), message.from_user.id)
    except Exception as exc:
        await message.answer(f"Не удалось создать платёж: <code>{html.escape(str(exc))}</code>")
        return
    if payment_url.startswith("demo://"):
        mark_paid(int(row["id"]), payment_id=payment_id, payment_url=payment_url)
        latest = get_check(int(row["id"]))
        await message.answer("💳 Тестовая оплата подтверждена. Сразу запускаю проверку…", reply_markup=payment_menu(message.from_user.id, paid=True))
        await run_analysis(message, latest)
        return
    await message.answer(
        "💳 Платёж создан.\n\n"
        f"Оплатите проверку по ссылке:\n{html.escape(payment_url)}\n\n"
        "После оплаты нажмите <b>✅ Проверить оплату</b> — и бот покажет итоговый отчёт.",
        reply_markup=payment_menu(message.from_user.id, paid=False),
    )

@dp.message(F.text == "✅ Проверить оплату")
async def check_payment_handler(message: Message) -> None:
    row = get_latest_user_check(message.from_user.id)
    if not row:
        await message.answer("Сначала создайте новую проверку.")
        return
    if row["payment_status"] == "paid":
        await message.answer("Оплата уже подтверждена. Запускаю анализ…", reply_markup=payment_menu(message.from_user.id, paid=True))
        await run_analysis(message, row)
        return
    status = await check_remote_payment(row["payment_id"] or "")
    if status in {"succeeded", "paid", "waiting_for_capture"}:
        mark_paid(int(row["id"]), payment_id=row["payment_id"] or "", payment_url=row["payment_url"] or "")
        latest = get_check(int(row["id"]))
        await message.answer("✅ Оплата найдена. Запускаю анализ…", reply_markup=payment_menu(message.from_user.id, paid=True))
        await run_analysis(message, latest)
        return
    await message.answer(
        "Пока оплата не подтверждена.\n\n"
        "Если вы уже оплатили, подождите немного и нажмите ещё раз <b>✅ Проверить оплату</b>.",
        reply_markup=payment_menu(message.from_user.id, paid=False),
    )

@dp.message(F.text == "🚀 Запустить анализ")
async def launch_analysis(message: Message) -> None:
    row = get_latest_user_check(message.from_user.id)
    if not row:
        await message.answer("Сначала создайте проверку через <b>🆕 Новая проверка</b>.")
        return
    if not is_admin(message.from_user.id) and row["payment_status"] != "paid":
        await message.answer(f"Для запуска анализа сначала нужна оплата <b>{PAYMENT_PRICE_RUB} ₽</b>.", reply_markup=payment_menu(message.from_user.id, paid=False))
        return
    await run_analysis(message, row)

@dp.message(F.text)
async def handle_text(message: Message) -> None:
    user_id = message.from_user.id
    text = (message.text or "").strip()
    state = active_forms.get(user_id)
    if state:
        key = FORM_STEPS[state["step"]][0]
        if key == "consent":
            if text.upper() != "СОГЛАСЕН":
                await message.answer("Для продолжения напишите именно: <b>СОГЛАСЕН</b>")
                return
            state["data"]["consent"] = True
        else:
            state["data"][key] = text
        state["step"] += 1
        if state["step"] >= len(FORM_STEPS):
            data = state["data"]
            check_id = save_check(user_id, message.from_user.username, data)
            active_forms.pop(user_id, None)
            paid = is_admin(user_id)
            await message.answer(
                "✅ Анкета сохранена.\n\n"
                f"Номер проверки: <b>#{check_id}</b>\n"
                f"Клиент: <b>{html.escape(data.get('full_name', ''))}</b>\n\n"
                + ("Для вас анализ бесплатный. Можно сразу запускать." if paid else f"Стоимость проверки: <b>{PAYMENT_PRICE_RUB} ₽</b>."),
                reply_markup=payment_menu(user_id, paid=paid),
            )
            return
        await message.answer(form_prompt(user_id))
        return
    if text == "🛡 Админка" and is_admin(user_id):
        await message.answer("🛡 <b>Админ-панель открыта</b>", reply_markup=admin_menu()); return
    if text.startswith("/"):
        return
    await message.answer("Используйте кнопки ниже: создать новую проверку, посмотреть историю или открыть админку.", reply_markup=admin_menu() if is_admin(user_id) else main_menu(user_id))

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if bot and WEBHOOK_ENABLED and BASE_URL:
        await setup_webhook()
    yield
    if bot:
        await bot.session.close()

app = FastAPI(title=APP_NAME, lifespan=lifespan)

@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    return "<h2>TrustCheck Premium is running</h2><p>Use <code>/health</code> for service status.</p>"

@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": APP_NAME, "webhook_enabled": WEBHOOK_ENABLED}

@app.post("/telegram/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    data = await request.json()
    await process_update(data)
    return JSONResponse({"ok": True})

@app.post("/payments/yookassa")
async def yookassa_webhook(request: Request):
    data = await request.json()
    event = data.get("event")
    obj = data.get("object") or {}
    status = str(obj.get("status") or "")
    payment_id = str(obj.get("id") or "")
    metadata = obj.get("metadata") or {}
    check_id_raw = str(metadata.get("check_id") or "").strip()
    if check_id_raw.isdigit():
        check_id = int(check_id_raw)
        if event == "payment.succeeded" or status == "succeeded":
            mark_paid(check_id, payment_id=payment_id, payment_url="")
        else:
            set_payment_pending(check_id, payment_id=payment_id, payment_url="")
    return JSONResponse({"ok": True})
