"""
Voice Task Bot for Telegram — v4
- Uses local system time (no timezone config needed)
- Responds in the same language as the user's voice message
- Fixed .ics calendar format for iPhone/Android/Windows
- Auto-extracts deadlines from voice
- Asks deadline only for important tasks with no time mentioned
"""

import os
import json
import logging
import tempfile
import asyncio
from datetime import datetime, timedelta
from uuid import uuid4
from pathlib import Path
from aiohttp import web

from dotenv import load_dotenv
load_dotenv()

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, MessageHandler, CommandHandler,
    ContextTypes, filters, CallbackQueryHandler
)
from groq import Groq

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]

client = Groq(api_key=GROQ_API_KEY)

user_sessions = {}

DAYS_UK = ["Понеділок", "Вівторок", "Середа", "Четвер", "П'ятниця", "Субота", "Неділя"]
DAYS_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

SYSTEM_PROMPT = """You are a task extraction assistant.

IMPORTANT: Always respond in the SAME language as the transcription. If the user speaks Ukrainian — respond in Ukrainian. If English — in English. Never translate tasks.

Extract all tasks from the transcription and categorize each into:
- important: Urgent, high-priority, time-sensitive
- main: Necessary but not urgent, regular work
- minor: Optional, low-priority, can wait

Also extract any deadline/time mentioned for each task.

Return ONLY valid JSON, no markdown, no extra text:
{
  "important": [
    {"task": "прокинутись", "deadline": "08:00"},
    {"task": "зателефонувати лікарю", "deadline": null}
  ],
  "main": [
    {"task": "закінчити звіт", "deadline": "2026-02-28 17:00"}
  ],
  "minor": [
    {"task": "прибрати стіл", "deadline": null}
  ]
}

Deadline format rules:
- Time only (e.g. "at 8", "о 8:00") → "HH:MM"
- Date + time → "YYYY-MM-DD HH:MM"
- Date only → "YYYY-MM-DD"
- No deadline mentioned → null
"""


def now_local():
    """Use local system time — no timezone config needed"""
    return datetime.now()


def esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def parse_deadline(deadline_str: str, reference_dt: datetime):
    if not deadline_str:
        return None
    try:
        if len(deadline_str) == 5:  # "HH:MM"
            t = datetime.strptime(deadline_str, "%H:%M")
            result = reference_dt.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
            if result < reference_dt:
                result += timedelta(days=1)
            return result
        elif len(deadline_str) == 10:  # "YYYY-MM-DD"
            d = datetime.strptime(deadline_str, "%Y-%m-%d")
            return reference_dt.replace(year=d.year, month=d.month, day=d.day,
                                        hour=9, minute=0, second=0, microsecond=0)
        elif len(deadline_str) == 16:  # "YYYY-MM-DD HH:MM"
            d = datetime.strptime(deadline_str, "%Y-%m-%d %H:%M")
            return reference_dt.replace(year=d.year, month=d.month, day=d.day,
                                        hour=d.hour, minute=d.minute, second=0, microsecond=0)
    except Exception as e:
        logger.warning(f"Could not parse deadline '{deadline_str}': {e}")
    return None


def format_deadline(dt: datetime) -> str:
    day = DAYS_UK[dt.weekday()]
    return f"{day}, {dt.strftime('%d.%m.%Y')} о {dt.strftime('%H:%M')}"


def format_tasks_message(important, main, minor, dt):
    day = DAYS_UK[dt.weekday()]
    parts = [
        f"<i>{day}, {dt.strftime('%d.%m.%Y')} · {dt.strftime('%H:%M')}</i>",
        "",
    ]

    if important:
        parts.append("🔴 <b>Важливо</b>")
        for item in important:
            task = item["task"] if isinstance(item, dict) else item
            deadline = item.get("deadline_parsed") if isinstance(item, dict) else None
            line = f"· {esc(task)}"
            if deadline:
                line += f"  <i>— {deadline.strftime('%d.%m · %H:%M')}</i>"
            parts.append(line)
        parts.append("")

    if main:
        parts.append("🟡 <b>Основне</b>")
        for item in main:
            task = item["task"] if isinstance(item, dict) else item
            deadline = item.get("deadline_parsed") if isinstance(item, dict) else None
            line = f"· {esc(task)}"
            if deadline:
                line += f"  <i>— {deadline.strftime('%d.%m · %H:%M')}</i>"
            parts.append(line)
        parts.append("")

    if minor:
        parts.append("🟢 <b>Другорядне</b>")
        for item in minor:
            task = item["task"] if isinstance(item, dict) else item
            parts.append(f"· {esc(task)}")
        parts.append("")

    total = len(important) + len(main) + len(minor)
    parts.append(f"<i>{total} задач · {len(important)} важливих · {len(main)} основних · {len(minor)} другорядних</i>")

    return "\n".join(parts)


def make_ics(tasks_with_deadlines: list) -> str:
    """Generate valid .ics file compatible with iPhone, Android, Windows"""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//VoiceTaskBot//UA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Voice Tasks",
        "X-WR-TIMEZONE:Europe/Kiev",
    ]
    for item in tasks_with_deadlines:
        uid = str(uuid4())
        deadline: datetime = item["deadline"]
        summary = item["task"]
        priority = item.get("priority", "important")

        # Format datetime for .ics — local time with no timezone suffix
        due_str = deadline.strftime("%Y%m%dT%H%M%S")
        end_str = (deadline + timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
        now_str = now_local().strftime("%Y%m%dT%H%M%SZ")
        emoji = "🔴" if priority == "important" else "🟡"

        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}@voicetaskbot",
            f"DTSTAMP:{now_str}",
            f"DTSTART:{due_str}",
            f"DTEND:{end_str}",
            f"SUMMARY:{emoji} {summary}",
            f"DESCRIPTION:Задача з Voice Task Bot",
            "STATUS:NEEDS-ACTION",
            "BEGIN:VALARM",
            "TRIGGER:-PT60M",
            "ACTION:DISPLAY",
            f"DESCRIPTION:⏰ Нагадування: {summary}",
            "END:VALARM",
            "END:VEVENT",
        ]

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines)


# ── Google Calendar ───────────────────────────────────────────────

import json as _json
from pathlib import Path

GOOGLE_TOKENS_FILE = "google_tokens.json"  # stores per-user tokens


def get_google_auth_url(user_id: int) -> str:
    """Generate Google OAuth URL for user"""
    try:
        from google_auth_oauthlib.flow import Flow
        flow = Flow.from_client_secrets_file(
            "google_credentials.json",
            scopes=["https://www.googleapis.com/auth/calendar.events"],
            redirect_uri="urn:ietf:wg:oauth:2.0:oob"
        )
        auth_url, _ = flow.authorization_url(
            prompt="consent",
            state=str(user_id),
            access_type="offline"
        )
        # Save flow for later
        flows[user_id] = flow
        return auth_url
    except Exception as e:
        logger.error(f"Google auth error: {e}")
        return None


def save_google_token(user_id: int, token_data: dict):
    tokens = {}
    if Path(GOOGLE_TOKENS_FILE).exists():
        with open(GOOGLE_TOKENS_FILE) as f:
            tokens = _json.load(f)
    tokens[str(user_id)] = token_data
    with open(GOOGLE_TOKENS_FILE, "w") as f:
        _json.dump(tokens, f)


def load_google_token(user_id: int) -> dict | None:
    if not Path(GOOGLE_TOKENS_FILE).exists():
        return None
    with open(GOOGLE_TOKENS_FILE) as f:
        tokens = _json.load(f)
    return tokens.get(str(user_id))


def add_to_google_calendar(user_id: int, tasks_with_deadlines: list) -> tuple[int, int]:
    """Add tasks to Google Calendar. Returns (success_count, fail_count)"""
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        token_data = load_google_token(user_id)
        if not token_data:
            return 0, 0

        creds = Credentials(
            token=token_data.get("token"),
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=token_data.get("client_id"),
            client_secret=token_data.get("client_secret"),
        )

        service = build("calendar", "v3", credentials=creds)
        success, fail = 0, 0

        for item in tasks_with_deadlines:
            deadline: datetime = item["deadline"]
            summary = item["task"]
            priority = item.get("priority", "important")
            emoji = "🔴" if priority == "important" else "🟡"

            end_time = deadline + timedelta(hours=1)
            event = {
                "summary": f"{emoji} {summary}",
                "description": "Задача з Voice Task Bot",
                "start": {"dateTime": deadline.isoformat(), "timeZone": "Europe/Kiev"},
                "end": {"dateTime": end_time.isoformat(), "timeZone": "Europe/Kiev"},
                "reminders": {
                    "useDefault": False,
                    "overrides": [{"method": "popup", "minutes": 60}]
                }
            }
            try:
                service.events().insert(calendarId="primary", body=event).execute()
                success += 1
            except Exception as e:
                logger.error(f"Failed to add event: {e}")
                fail += 1

        # Save refreshed token
        if creds.token != token_data.get("token"):
            token_data["token"] = creds.token
            save_google_token(user_id, token_data)

        return success, fail

    except Exception as e:
        logger.error(f"Google Calendar error: {e}")
        return 0, len(tasks_with_deadlines)


# Stores OAuth flows in progress
flows = {}


def schedule_reminder(context, user_id, task, deadline, index):
    remind_at = deadline - timedelta(hours=1)
    if remind_at > now_local():
        context.job_queue.run_once(
            send_reminder,
            when=remind_at,
            data={"user_id": user_id, "task": task, "deadline": deadline, "type": "before"},
            name=f"reminder_{user_id}_{index}"
        )
    if deadline > now_local():
        context.job_queue.run_once(
            send_reminder,
            when=deadline,
            data={"user_id": user_id, "task": task, "deadline": deadline, "type": "deadline"},
            name=f"deadline_{user_id}_{index}"
        )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        "🎙 <b>Voice Task Bot</b>\n"
        "┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n\n"
        "Надішли голосове повідомлення і я:\n\n"
        "🔴 Виділю <b>важливі</b> задачі\n"
        "🟡 Визначу <b>основні</b> задачі\n"
        "🟢 Помічу <b>другорядні</b> задачі\n"
        "⏰ Автоматично витягну <b>дедлайни</b> з тексту\n"
        "🗓 Згенерую файл <b>календаря</b> (.ics)\n"
        "🔔 Нагадаю <b>за годину</b> до дедлайну\n\n"
        "┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        "<i>Powered by Groq — безкоштовно ⚡</i>",
        parse_mode="HTML"
    )

async def subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📅 <b>Підписка на календар</b>\n\n"
        "Ця функція активується після деплою бота на сервер.\n\n"
        "Як це працюватиме:\n"
        "1. Бот згенерує твоє унікальне посилання <code>webcal://...</code>\n"
        "2. Ти додаси підписку один раз в iPhone / Mac / Windows\n"
        "3. Кожна нова задача з дедлайном <b>автоматично</b> з'являтиметься в календарі\n\n"
        "<i>Задеплой бота і напиши /subscribe ще раз — все налаштуємо.</i>",
        parse_mode="HTML"
    )


async def connect_google(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start Google OAuth flow"""
    user_id = update.message.from_user.id

    if not Path("google_credentials.json").exists():
        await update.message.reply_text(
            "⚙️ <b>Налаштування Google Calendar</b>\n\n"
            "Для підключення потрібен файл <code>google_credentials.json</code>.\n\n"
            "<b>Як отримати:</b>\n"
            "1. Зайди на <a href='https://console.cloud.google.com'>console.cloud.google.com</a>\n"
            "2. Створи проєкт → увімкни <b>Google Calendar API</b>\n"
            "3. Credentials → Create → OAuth 2.0 Client ID → Desktop app\n"
            "4. Завантаж JSON і поклади поруч з bot.py як <code>google_credentials.json</code>\n"
            "5. Введи /connect_google ще раз",
            parse_mode="HTML",
            disable_web_page_preview=True
        )
        return

    auth_url = get_google_auth_url(user_id)
    if not auth_url:
        await update.message.reply_text("❌ Помилка генерації посилання. Перевір google_credentials.json")
        return

    await update.message.reply_text(
        f"🔗 <b>Авторизація Google Calendar</b>\n\n"
        f"1. Відкрий це посилання:\n{auth_url}\n\n"
        f"2. Увійди в Google і дозволь доступ\n"
        f"3. Скопіюй код і надішли його мені командою:\n"
        f"<code>/google_code ВАШ_КОД</code>",
        parse_mode="HTML",
        disable_web_page_preview=True
    )


async def google_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle Google OAuth code"""
    user_id = update.message.from_user.id

    if not context.args:
        await update.message.reply_text("Введи: <code>/google_code КОД_З_ГУГЛ</code>", parse_mode="HTML")
        return

    code = context.args[0]
    flow = flows.get(user_id)

    if not flow:
        await update.message.reply_text("⚠️ Спочатку введи /connect_google")
        return

    try:
        flow.fetch_token(code=code)
        creds = flow.credentials
        token_data = {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
        }
        save_google_token(user_id, token_data)
        flows.pop(user_id, None)

        await update.message.reply_text(
            "✅ <b>Google Calendar підключено!</b>\n\n"
            "Тепер після обробки голосового з'явиться кнопка 📅 Google Calendar — задачі будуть додаватись автоматично.",
            parse_mode="HTML"
        )
    except Exception as e:
        logger.error(f"Google token error: {e}")
        await update.message.reply_text("❌ Невірний код. Спробуй /connect_google ще раз.")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user_id = message.from_user.id
    dt = now_local()

    msg1 = await message.reply_text("🎧 Отримав! Обробляю...")

    voice_file = await context.bot.get_file(message.voice.file_id)
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        tmp_path = tmp.name
    await voice_file.download_to_drive(tmp_path)

    msg2 = await message.reply_text("📝 Транскрибую голос...")
    try:
        with open(tmp_path, "rb") as f:
            transcription = client.audio.transcriptions.create(
                model="whisper-large-v3-turbo",
                file=f,
                response_format="text"
            )
    except Exception as e:
        logger.error(f"Transcription error: {e}")
        await message.reply_text("❌ Помилка транскрипції. Спробуй ще раз.")
        os.unlink(tmp_path)
        return
    os.unlink(tmp_path)

    msg3 = await message.reply_text("🤖 Аналізую задачі...")
    try:
        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Today is {dt.strftime('%Y-%m-%d %H:%M')}. Transcription:\n\n{transcription}"}
            ],
            temperature=0.2
        )
        raw = response.choices[0].message.content.strip()
        raw = raw.replace("```json", "").replace("```", "").strip()
        tasks = json.loads(raw)
    except Exception as e:
        logger.error(f"Categorization error: {e}")
        await message.reply_text("❌ Помилка аналізу. Спробуй ще раз.")
        return

    all_deadlines = []

    def enrich(task_list, priority):
        enriched = []
        for item in task_list:
            if isinstance(item, str):
                item = {"task": item, "deadline": None}
            deadline_str = item.get("deadline")
            deadline_parsed = parse_deadline(deadline_str, dt)
            item["deadline_parsed"] = deadline_parsed
            item["priority"] = priority
            if deadline_parsed:
                all_deadlines.append({
                    "task": item["task"],
                    "deadline": deadline_parsed,
                    "priority": priority
                })
                schedule_reminder(context, user_id, item["task"], deadline_parsed, len(all_deadlines))
            enriched.append(item)
        return enriched

    important = enrich(tasks.get("important", []), "important")
    main = enrich(tasks.get("main", []), "main")
    minor = enrich(tasks.get("minor", []), "minor")

    if not (important or main or minor):
        await message.reply_text("🤔 Не знайшов жодних задач. Спробуй сформулювати чіткіше!")
        return

    # Delete interim messages
    for m in [msg1, msg2, msg3]:
        try:
            await m.delete()
        except Exception:
            pass

    needs_deadline = [item for item in important if not item["deadline_parsed"]]

    user_sessions[user_id] = {
        "important": important,
        "main": main,
        "minor": minor,
        "dt": dt,
        "deadlines": all_deadlines,
        "needs_deadline": needs_deadline,
        "needs_deadline_index": 0,
    }

    # Update webcal store
    if user_id not in calendar_store:
        calendar_store[user_id] = []
    calendar_store[user_id].extend(all_deadlines)

    msg = format_tasks_message(important, main, minor, dt)
    summary_msg = await message.reply_text(msg, parse_mode="HTML")

    # Pin the summary
    try:
        await context.bot.pin_chat_message(
            chat_id=message.chat_id,
            message_id=summary_msg.message_id,
            disable_notification=True
        )
    except Exception as e:
        logger.warning(f"Could not pin message: {e}")

    if needs_deadline:
        await ask_deadline(update, context, user_id, 0)
    else:
        await send_action_buttons(update, context, user_id)


async def ask_deadline(update, context, user_id, index):
    session = user_sessions.get(user_id)
    if not session:
        return

    needs_deadline = session["needs_deadline"]
    if index >= len(needs_deadline):
        await send_action_buttons(update, context, user_id)
        return

    item = needs_deadline[index]
    task = item["task"]
    session["needs_deadline_index"] = index

    keyboard = [
        [
            InlineKeyboardButton("⏰ Сьогодні 18:00", callback_data=f"dl_today18_{user_id}"),
            InlineKeyboardButton("🌅 Завтра 9:00", callback_data=f"dl_tomorrow9_{user_id}"),
        ],
        [
            InlineKeyboardButton("📅 Через тиждень", callback_data=f"dl_week_{user_id}"),
            InlineKeyboardButton("✏️ Ввести вручну", callback_data=f"dl_manual_{user_id}"),
        ],
        [
            InlineKeyboardButton("⏭ Пропустити", callback_data=f"dl_skip_{user_id}"),
        ]
    ]

    msg = (
        f"📅 <b>Дедлайн для задачі {index+1}/{len(needs_deadline)}:</b>\n\n"
        f"🔴 <i>{esc(task)}</i>\n\n"
        f"Коли потрібно виконати?"
    )

    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_text(msg, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")


async def send_action_buttons(update, context, user_id):
    session = user_sessions.get(user_id, {})
    deadlines = session.get("deadlines", [])

    keyboard = [
        [
            InlineKeyboardButton("📁 Системний календар (.ics)", callback_data=f"export_cal_{user_id}"),
            InlineKeyboardButton("📅 Google Calendar", callback_data=f"export_google_{user_id}"),
        ],
        [
            InlineKeyboardButton("🔄 Новий запис", callback_data=f"new_record_{user_id}"),
            InlineKeyboardButton("📋 Показати всі", callback_data=f"show_all_{user_id}"),
        ]
    ]

    if deadlines:
        text = f"✨ <b>Готово!</b> Встановлено {len(deadlines)} дедлайн(и). Що далі?"
    else:
        text = "✨ <b>Готово!</b> Що далі?\n<i>Дедлайни не встановлено — календар буде порожній</i>"

    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    try:
        user_id = int(data.rsplit("_", 1)[-1])
    except:
        return

    session = user_sessions.get(user_id)
    if not session:
        await query.message.reply_text("⚠️ Сесія закінчилась. Надішли нове голосове.")
        return

    dt = now_local()
    index = session.get("needs_deadline_index", 0)
    needs_deadline = session.get("needs_deadline", [])

    if data.startswith("dl_today18_"):
        deadline = dt.replace(hour=18, minute=0, second=0, microsecond=0)
        if deadline < dt:
            deadline += timedelta(days=1)
        await save_deadline(update, context, user_id, index, deadline)

    elif data.startswith("dl_tomorrow9_"):
        deadline = (dt + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        await save_deadline(update, context, user_id, index, deadline)

    elif data.startswith("dl_week_"):
        deadline = (dt + timedelta(days=7)).replace(hour=9, minute=0, second=0, microsecond=0)
        await save_deadline(update, context, user_id, index, deadline)

    elif data.startswith("dl_manual_"):
        session["awaiting_manual_deadline"] = True
        await query.message.reply_text(
            "✏️ Введи дату та час у форматі:\n<code>DD.MM.YYYY HH:MM</code>\n\nНаприклад: <code>25.02.2026 14:30</code>",
            parse_mode="HTML"
        )

    elif data.startswith("dl_skip_"):
        await query.message.reply_text(f"⏭ Пропустив задачу {index+1}")
        next_index = index + 1
        if next_index < len(needs_deadline):
            await ask_deadline(update, context, user_id, next_index)
        else:
            await send_action_buttons(update, context, user_id)

    elif data.startswith("export_cal_"):
        deadlines = session.get("deadlines", [])
        if not deadlines:
            await query.message.reply_text("📭 Немає задач з дедлайнами.\nВстанови дедлайни для важливих задач!")
            return
        ics_content = make_ics(deadlines)
        with tempfile.NamedTemporaryFile(suffix=".ics", delete=False, mode="w", encoding="utf-8", newline="") as f:
            f.write(ics_content)
            ics_path = f.name
        with open(ics_path, "rb") as doc:
            await query.message.reply_document(
                document=doc,
                filename="tasks.ics",
                caption=(
                    "🗓 <b>Файл готовий</b>\n\n"
                    "💻 <b>Windows Calendar:</b>\n"
                    "Двічі клікни на файл → відкриється і додасться автоматично\n\n"
                    "📱 <b>iPhone / Mac:</b>\n"
                    "Відкрий файл → натисни «Додати всі» в Apple Calendar\n\n"
                    "🤖 <b>Android:</b>\n"
                    "Відкрий файл через Google Calendar\n\n"
                    "🔔 <i>Нагадування за 1 годину до кожного дедлайну</i>"
                ),
                parse_mode="HTML"
            )
        os.unlink(ics_path)

        # Subscription hint
        await query.message.reply_text(
            "💡 <b>Хочеш автооновлення?</b>\n\n"
            "Після деплою бота на сервер — зможеш підписатись на календар і задачі будуть з'являтись автоматично без файлів.\n\n"
            "<i>Напиши /subscribe коли задеплоїш — налаштуємо.</i>",
            parse_mode="HTML"
        )

    elif data.startswith("export_google_"):
        deadlines = session.get("deadlines", [])
        if not deadlines:
            await query.message.reply_text("📭 Немає задач з дедлайнами.")
            return

        # Check if user has Google token
        token_data = load_google_token(user_id)
        if not token_data:
            await query.message.reply_text(
                "🔗 <b>Google Calendar не підключено</b>\n\n"
                "Введи /connect_google щоб авторизуватись — це займе 1 хвилину.",
                parse_mode="HTML"
            )
            return

        await query.message.reply_text("⏳ Додаю в Google Calendar...")
        success, fail = add_to_google_calendar(user_id, deadlines)

        if success > 0:
            await query.message.reply_text(
                f"✅ <b>Додано в Google Calendar!</b>\n\n"
                f"📅 {success} подій створено\n"
                f"🔔 Нагадування за 1 годину до кожного\n"
                + (f"⚠️ {fail} не вдалось додати" if fail else ""),
                parse_mode="HTML"
            )
        else:
            await query.message.reply_text(
                "❌ Не вдалось додати. Спробуй /connect_google щоб переавторизуватись."
            )

    elif data.startswith("new_record_"):
        await query.message.reply_text("🎤 Надсилай нове голосове повідомлення!")

    elif data.startswith("show_all_"):
        imp = session.get("important", [])
        mn = session.get("main", [])
        minor = session.get("minor", [])
        d = session.get("dt", now_local())
        msg = format_tasks_message(imp, mn, minor, d)
        await query.message.reply_text(msg, parse_mode="HTML")


async def save_deadline(update, context, user_id, index, deadline: datetime):
    session = user_sessions[user_id]
    needs_deadline = session["needs_deadline"]
    item = needs_deadline[index]
    task = item["task"]

    session["deadlines"].append({
        "task": task,
        "deadline": deadline,
        "priority": "important"
    })

    # Update webcal store
    if user_id not in calendar_store:
        calendar_store[user_id] = []
    calendar_store[user_id].append({"task": task, "deadline": deadline, "priority": "important"})

    schedule_reminder(context, user_id, task, deadline, index)

    day = DAYS_UK[deadline.weekday()]
    target = update.callback_query.message if update.callback_query else update.message
    await target.reply_text(
        f"✅ <b>Дедлайн збережено!</b>\n\n"
        f"🔴 <i>{esc(task)}</i>\n"
        f"📅 {day}, {deadline.strftime('%d.%m.%Y')} о {deadline.strftime('%H:%M')}\n"
        f"🔔 <i>Нагадування за 1 годину</i>",
        parse_mode="HTML"
    )

    next_index = index + 1
    if next_index < len(needs_deadline):
        await ask_deadline(update, context, user_id, next_index)
    else:
        await send_action_buttons(update, context, user_id)


async def send_reminder(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    user_id = data["user_id"]
    task = data["task"]
    deadline: datetime = data["deadline"]
    msg_type = data.get("type", "before")

    if msg_type == "before":
        await context.bot.send_message(
            chat_id=user_id,
            text=(
                f"🔔 <b>Нагадування</b>\n\n"
                f"<i>{esc(task)}</i>\n\n"
                f"⏰ Дедлайн через 1 годину — о {deadline.strftime('%H:%M')}"
            ),
            parse_mode="HTML"
        )
    else:
        await context.bot.send_message(
            chat_id=user_id,
            text=(
                f"🚨 <b>Дедлайн!</b>\n\n"
                f"<i>{esc(task)}</i>\n\n"
                f"Час вийшов — {deadline.strftime('%H:%M, %d.%m.%Y')}"
            ),
            parse_mode="HTML"
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    session = user_sessions.get(user_id, {})

    if session.get("awaiting_manual_deadline"):
        text = update.message.text.strip()
        try:
            deadline = datetime.strptime(text, "%d.%m.%Y %H:%M")
            session["awaiting_manual_deadline"] = False
            index = session.get("needs_deadline_index", 0)
            await save_deadline(update, context, user_id, index, deadline)
        except ValueError:
            await update.message.reply_text(
                "❌ Неправильний формат. Спробуй так:\n<code>25.02.2026 14:30</code>",
                parse_mode="HTML"
            )
        return

    await update.message.reply_text(
        "🎤 Надішли <b>голосове повідомлення</b> і я розберу твої задачі!\n\n"
        "Або введи /start для довідки.",
        parse_mode="HTML"
    )



# ── Webcal server for Apple Calendar subscription ─────────────────

# Stores all tasks with deadlines per user for webcal
# {user_id: [{"task": ..., "deadline": ..., "priority": ...}]}
calendar_store: dict[int, list] = {}

PORT = int(os.environ.get("PORT", 8080))
BASE_URL = os.environ.get("BASE_URL", "")  # e.g. https://your-app.railway.app


async def handle_webcal(request: web.Request) -> web.Response:
    """Serve .ics file for Apple Calendar subscription"""
    user_id_str = request.match_info.get("user_id", "")
    try:
        user_id = int(user_id_str)
    except ValueError:
        return web.Response(status=404, text="Not found")

    tasks = calendar_store.get(user_id, [])
    ics_content = make_ics(tasks) if tasks else (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//VoiceTaskBot//UA\r\nEND:VCALENDAR"
    )

    return web.Response(
        text=ics_content,
        content_type="text/calendar",
        headers={"Content-Disposition": "inline; filename=tasks.ics"}
    )


async def start_webcal_server():
    web_app = web.Application()
    web_app.router.add_get("/calendar/{user_id}.ics", handle_webcal)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"📅 Webcal server running on port {PORT}")


async def subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id

    if not BASE_URL:
        await update.message.reply_text(
            "⚙️ <b>Підписка на календар</b>\n\n"
            "Функція доступна після деплою на сервер.\n\n"
            "Після деплою додай змінну середовища:\n"
            "<code>BASE_URL=https://твій-домен.railway.app</code>\n\n"
            "І введи /subscribe ще раз.",
            parse_mode="HTML"
        )
        return

    webcal_url = f"webcal://{BASE_URL.replace('https://', '').replace('http://', '')}/calendar/{user_id}.ics"
    https_url = f"{BASE_URL}/calendar/{user_id}.ics"

    await update.message.reply_text(
        f"📅 <b>Підписка на Apple Calendar</b>\n\n"
        f"<b>Крок 1.</b> Натисни посилання нижче — iPhone автоматично відкриє Calendar і запропонує підписатись:\n"
        f"<a href='{webcal_url}'>Підписатись на календар</a>\n\n"
        f"<b>Крок 2.</b> Натисни «Додати підписку» → «Додати»\n\n"
        f"<b>Готово!</b> Тепер кожна нова задача з дедлайном автоматично з'являтиметься в Apple Calendar 🎉\n\n"
        f"<i>Календар оновлюється кожні 15 хв на iPhone</i>",
        parse_mode="HTML",
        disable_web_page_preview=True
    )


if __name__ == "__main__":
    async def run():
        tg_app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
        tg_app.add_handler(CommandHandler("start", start))
        tg_app.add_handler(CommandHandler("subscribe", subscribe))
        tg_app.add_handler(CommandHandler("connect_google", connect_google))
        tg_app.add_handler(CommandHandler("google_code", google_code))
        tg_app.add_handler(MessageHandler(filters.VOICE, handle_voice))
        tg_app.add_handler(CallbackQueryHandler(handle_callback))
        tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

        logger.info("🤖 Voice Task Bot v5 is running...")
        await start_webcal_server()
        async with tg_app:
            await tg_app.initialize()
            await tg_app.start()
            await tg_app.updater.start_polling()
            await asyncio.sleep(float("inf"))

    asyncio.run(run())