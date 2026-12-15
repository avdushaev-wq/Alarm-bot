"""Telegram-бот напоминаний в Google Calendar (инлайн-режим).

Использование в любом чате:
    @ваш_бот Иван 25.10.2026 14:30 обсудить проект
    @ваш_бот Иван 25.10.2026 14:30 Europe/Berlin обсудить проект

Часовой пояс по умолчанию берётся из Google Calendar, его можно переопределить
в запросе (IANA-имя, короткий алиас MSK/UTC или смещение +2/-5:30).

Бот приватный: работает только для владельца (OWNER_ID из .env).
"""
import asyncio
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import NamedTuple, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
)

from calendar_client import CalendarError, create_event, get_calendar_timezone

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
GOOGLE_KEY_FILE = os.getenv("GOOGLE_KEY_FILE", "google_key.json")
CALENDAR_ID = os.getenv("CALENDAR_ID")
OWNER_ID = os.getenv("OWNER_ID")
TZ_NAME = os.getenv("TZ", "Europe/Moscow")
REMINDER_MINUTES = int(os.getenv("REMINDER_MINUTES", "30"))

EXAMPLE = "25.10.2026 14:30 обсудить проект"
CALENDAR_URL = "https://calendar.google.com"

# «25.10.2026 14:30 [пояс] [описание]» — без имени
QUERY_RE = re.compile(
    r"^(?P<date>\d{1,2}\.\d{1,2}\.\d{2,4})\s+"
    r"(?P<time>\d{1,2}:\d{2})"
    r"(?:\s+(?P<rest>.+))?$"
)
PREFIX_RE = re.compile(r"^/?alarm\s+", re.IGNORECASE)
OFFSET_RE = re.compile(r"^(?P<sign>[+-])(?P<hours>\d{1,2})(?::(?P<minutes>\d{2}))?$")
TZ_ALIASES = {
    "MSK": "Europe/Moscow",
    "UTC": "UTC",
    "GMT": "UTC",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


class Reminder(NamedTuple):
    """Разобранное напоминание из инлайн-запроса."""

    start: datetime
    description: str
    tz_name: Optional[str]  # IANA-пояс для Google API
    tz_label: str  # как показать пользователю


def _parse_owner_id(raw: Optional[str]) -> Optional[int]:
    """Преобразует OWNER_ID из .env в число."""
    if not raw:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


OWNER_ID_INT = _parse_owner_id(OWNER_ID)


@lru_cache(maxsize=1)
def default_timezone() -> Tuple[tzinfo, Optional[str], str]:
    """Пояс календаря Google; при ошибке — TZ из .env."""
    tz_name = get_calendar_timezone(GOOGLE_KEY_FILE, CALENDAR_ID)
    if tz_name:
        try:
            return ZoneInfo(tz_name), tz_name, tz_name
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("Неизвестный пояс календаря: %s", tz_name)
    zone = ZoneInfo(TZ_NAME)
    return zone, TZ_NAME, TZ_NAME


def resolve_timezone(token: str) -> Optional[Tuple[tzinfo, Optional[str], str]]:
    """Разбирает пояс: IANA (Europe/Berlin), алиас (MSK) или смещение (+2)."""
    raw = token.strip()
    raw = TZ_ALIASES.get(raw.upper(), raw)

    offset = OFFSET_RE.match(raw)
    if offset:
        delta = timedelta(
            hours=int(offset.group("hours")),
            minutes=int(offset.group("minutes") or 0),
        )
        if offset.group("sign") == "-":
            delta = -delta
        zone = timezone(delta, token)  # фиксированное смещение
        return zone, None, token

    try:
        return ZoneInfo(raw), raw, raw
    except (ZoneInfoNotFoundError, ValueError):
        return None


def parse_when(text: str, zone: tzinfo) -> Optional[datetime]:
    """Разбирает ДД.ММ.ГГГГ ЧЧ:ММ в datetime с указанным поясом."""
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%y %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=zone)
        except ValueError:
            continue
    return None


def parse_inline_query(query: str) -> Optional[Reminder]:
    """Разбирает «ДД.ММ.ГГГГ ЧЧ:ММ [пояс] [описание]»."""
    text = (query or "").strip()
    text = PREFIX_RE.sub("", text)
    match = QUERY_RE.match(text)
    if not match:
        return None

    rest = (match.group("rest") or "").strip()
    zone_info = None
    if rest:
        first, _, tail = rest.partition(" ")
        zone_info = resolve_timezone(first)
        if zone_info:
            rest = tail.strip()
    if not zone_info:
        zone_info = default_timezone()
    zone, tz_name, tz_label = zone_info

    start = parse_when(f"{match.group('date')} {match.group('time')}", zone)
    if not start:
        return None
    return Reminder(start, rest, tz_name, tz_label)


def is_owner(update: Update) -> bool:
    """Проверяет, что запрос пришёл от владельца бота."""
    user = update.effective_user
    return bool(user and user.id == OWNER_ID_INT)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Справка по использованию бота."""
    if is_owner(update):
        text = (
            "Привет! Ставлю напоминания в Google Calendar.\n\n"
            "Напишите в любом чате:\n"
            f"@{context.bot.username} {EXAMPLE}\n\n"
            "Выберите карточку — и я создам событие.\n"
            "Текст после времени попадёт в описание события.\n"
            "Часовой пояс — из календаря; можно указать свой: "
            "Europe/Berlin, MSK или +2."
        )
    else:
        text = "Бот приватный и работает только для своего владельца."
    await update.effective_message.reply_text(text)


async def inline_query(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обрабатывает инлайн-запрос и показывает карточку напоминания."""
    inline = update.inline_query
    logger.info(
        "inline_query: user=%s query=%r",
        update.effective_user.id if update.effective_user else None,
        inline.query,
    )
    if not is_owner(update):
        await inline.answer(
            [],
            button=InlineQueryResultsButton(
                text="Бот приватный", start_parameter="private"
            ),
            cache_time=0,
        )
        return

    reminder = parse_inline_query(inline.query)
    if not reminder:
        await inline.answer(
            [],
            button=InlineQueryResultsButton(
                text=f"Формат: {EXAMPLE}", start_parameter="help"
            ),
            cache_time=0,
        )
        return

    if reminder.start < datetime.now(reminder.start.tzinfo):
        await inline.answer(
            [],
            button=InlineQueryResultsButton(
                text="Дата уже прошла — укажите будущую", start_parameter="help"
            ),
            cache_time=0,
        )
        return

    text = (
        f"🔔 Напоминание: "
        f"{reminder.start:%d.%m.%Y %H:%M} ({reminder.tz_label})"
    )
    if reminder.description:
        text += f"\n{reminder.description}"
    details = reminder.description or (
        f"Напоминание в Google Calendar за {REMINDER_MINUTES} мин"
    )
    result = InlineQueryResultArticle(
        id=f"alarm-{int(reminder.start.timestamp())}",
        title=(
            f"{reminder.start:%d.%m.%Y %H:%M} ({reminder.tz_label})"
        ),
        description=details[:100],
        input_message_content=InputTextMessageContent(text),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📅 Открыть Google Calendar", url=CALENDAR_URL)]]
        ),
    )
    await inline.answer([result], cache_time=0, is_personal=True)


async def chosen_inline_result(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Создаёт событие, когда владелец выбрал карточку."""
    chosen = update.chosen_inline_result
    logger.info(
        "chosen_inline_result: user=%s query=%r inline_message_id=%s",
        update.effective_user.id if update.effective_user else None,
        chosen.query,
        chosen.inline_message_id,
    )
    if not is_owner(update):
        return

    reminder = parse_inline_query(chosen.query)
    if not reminder:
        return

    summary = "Задача"
    event_description = reminder.description or (
        "Напоминание из Telegram (инлайн-режим)"
    )
    try:
        link = await asyncio.to_thread(
            create_event,
            GOOGLE_KEY_FILE,
            CALENDAR_ID,
            summary,
            reminder.start,
            reminder.tz_name,
            REMINDER_MINUTES,
            event_description,
        )
    except CalendarError as exc:
        logger.exception("Ошибка календаря")
        text = f"⚠️ Не удалось создать событие: {exc}"
    else:
        text = (
            f"✅ {summary}\n"
            f"{reminder.start:%d.%m.%Y %H:%M} ({reminder.tz_label})\n"
            f"Напомню в календаре за {REMINDER_MINUTES} мин."
        )
        if reminder.description:
            text += f"\n{reminder.description}"
        if link:
            text += f"\n{link}"

    if not chosen.inline_message_id:
        logger.warning("Нет inline_message_id — сообщение не обновлено")
        return
    try:
        await context.bot.edit_message_text(
            text=text, inline_message_id=chosen.inline_message_id
        )
    except TelegramError:
        logger.exception("Не удалось обновить инлайн-сообщение")


async def on_error(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Логирует любые необработанные ошибки в хендлерах."""
    logger.error("Ошибка обработки update %s", update.update_id, exc_info=context.error)


def main() -> None:
    """Проверяет конфиг и запускает бота в режиме polling."""
    if not BOT_TOKEN:
        print("Не задан BOT_TOKEN в .env — возьмите токен у @BotFather")
        sys.exit(1)
    if not CALENDAR_ID:
        print("Не задан CALENDAR_ID в .env — укажите ваш Gmail-адрес")
        sys.exit(1)
    if not OWNER_ID_INT:
        print(
            "Не задан OWNER_ID в .env — это ваш числовой Telegram ID "
            "(узнать можно у @userinfobot). Бот приватный, без него не работает."
        )
        sys.exit(1)

    _, default_tz_name, _ = default_timezone()
    logger.info("Часовой пояс событий по умолчанию: %s", default_tz_name)

    application = Application.builder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(InlineQueryHandler(inline_query))
    application.add_handler(ChosenInlineResultHandler(chosen_inline_result))
    application.add_error_handler(on_error)

    logger.info("Бот запущен (инлайн-режим). Остановка: Ctrl+C")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
