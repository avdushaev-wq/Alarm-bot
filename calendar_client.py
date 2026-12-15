"""Создание событий в Google Calendar через сервисный аккаунт.

Файл JSON-ключа вашего сервисного аккаунта скачивается из Google Cloud Console
(см. SETUP.md). Ваш календарь расшаривается на email сервисного аккаунта,
после чего бот может создавать в нём события.
"""
import logging
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Optional

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
]

EVENT_DURATION = timedelta(minutes=30)


class CalendarError(Exception):
    """Ошибка при обращении к Google Calendar."""


@lru_cache(maxsize=1)
def get_service(key_file: str):
    """Создаёт клиент Google Calendar API (кэшируется после первого вызова)."""
    try:
        creds = service_account.Credentials.from_service_account_file(
            key_file, scopes=SCOPES
        )
    except FileNotFoundError as exc:
        raise CalendarError(
            f"Не найден файл ключа «{key_file}». "
            "Скачайте JSON-ключ сервисного аккаунта из Google Cloud Console "
            "и укажите путь к нему в GOOGLE_KEY_FILE."
        ) from exc
    except ValueError as exc:
        raise CalendarError(f"Некорректный JSON-ключ: {exc}") from exc
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


@lru_cache(maxsize=1)
def get_calendar_timezone(key_file: str, calendar_id: str) -> Optional[str]:
    """Возвращает часовой пояс календаря (IANA), например Europe/Samara."""
    try:
        service = get_service(key_file)
        info = service.calendars().get(  # pylint: disable=no-member
            calendarId=calendar_id
        ).execute()
    except (HttpError, CalendarError) as exc:
        logger.warning("Не удалось получить часовой пояс календаря: %s", exc)
        return None
    return info.get("timeZone")


# pylint: disable=too-many-arguments,too-many-positional-arguments
def create_event(
    key_file: str,
    calendar_id: str,
    summary: str,
    start: datetime,
    tz_name: Optional[str],
    reminder_minutes: int,
    description: str = "",
) -> str:
    """Создаёт событие в календаре и возвращает ссылку на него.

    tz_name — IANA-пояс для Google (например, Europe/Samara). Если None
    (событие задано фиксированным смещением), timeZone не передаётся.
    """
    end = start + EVENT_DURATION
    start_body = {"dateTime": start.isoformat()}
    end_body = {"dateTime": end.isoformat()}
    if tz_name:
        start_body["timeZone"] = tz_name
        end_body["timeZone"] = tz_name
    body = {
        "summary": summary,
        "description": description,
        "start": start_body,
        "end": end_body,
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": reminder_minutes}],
        },
    }
    service = get_service(key_file)
    try:
        event = service.events().insert(  # pylint: disable=no-member
            calendarId=calendar_id, body=body
        ).execute()
    except HttpError as exc:
        status = getattr(exc.resp, "status", "?")
        if status == 404:
            raise CalendarError(
                f"Календарь «{calendar_id}» не найден. Проверьте CALENDAR_ID "
                "в .env и то, что календарь расшарен сервисному аккаунту."
            ) from exc
        raise CalendarError(f"Google Calendar вернул ошибку {status}: {exc}") from exc
    logger.info("Создано событие: %s (%s)", summary, start.isoformat())
    return event.get("htmlLink", "")
