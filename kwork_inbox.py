"""
Парсер входящих личных сообщений (чата) на Kwork (https://kwork.ru/inbox).
Извлекает:
1. Входящие сообщения (где последнее сообщение в диалоге пришло НЕ от нас).
2. Список всех ников пользователей, с которыми уже открыта личка (для VIP-радара заказов).
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import requests

from config import USER_AGENT

logger = logging.getLogger(__name__)

INBOX_URL = "https://kwork.ru/inbox"
CHAT_LIST_RE = re.compile(r"window\.chatList\s*=\s*(\[.*?\]);\s*", re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class InboxMessage:
    mid: int
    username: str
    text: str
    unread_count: int
    files_count: int
    has_voice: bool
    has_active_order: bool
    timestamp: int
    url: str


@dataclass
class InboxSnapshot:
    incoming: list[InboxMessage] = field(default_factory=list)
    contact_usernames: set[str] = field(default_factory=set)


def _clean_text(raw: Any) -> str:
    if not raw:
        return ""
    text = str(raw).replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = TAG_RE.sub("", text)
    text = html_lib.unescape(text)
    return text.strip()


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def _extract_chat_list(page_html: str) -> list[dict[str, Any]] | None:
    match = CHAT_LIST_RE.search(page_html)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
        return data if isinstance(data, list) else None
    except json.JSONDecodeError as exc:
        logger.warning("Не удалось разобрать window.chatList: %s", exc)
        return None


def fetch_inbox_snapshot(retries: int = 2) -> InboxSnapshot:
    """
    Загружает https://kwork.ru/inbox с KWORK_COOKIE и возвращает:
    - incoming: входящие сообщения (последнее сообщение пришло от собеседника);
    - contact_usernames: все ники пользователей (в нижнем регистре), с которыми открыт диалог.
    """
    kwork_cookie = os.environ.get("KWORK_COOKIE", "").strip()
    if not kwork_cookie:
        return InboxSnapshot()

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://kwork.ru/",
        "Cookie": kwork_cookie,
    }

    page_html = ""
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(INBOX_URL, headers=headers, timeout=25)
            resp.raise_for_status()
            page_html = resp.text
            break
        except requests.RequestException as exc:
            logger.warning("Ошибка загрузки %s (попытка %d/%d): %s", INBOX_URL, attempt, retries, exc)
            if attempt < retries:
                time.sleep(2)
            else:
                return InboxSnapshot()

    chat_list = _extract_chat_list(page_html)
    if chat_list is None:
        logger.warning("На странице /inbox не найден window.chatList (возможно, истекла KWORK_COOKIE)")
        return InboxSnapshot()

    incoming: list[InboxMessage] = []
    contacts: set[str] = set()

    for dialog in chat_list:
        if not isinstance(dialog, dict):
            continue
        if dialog.get("is_support") or dialog.get("is_moderator"):
            continue

        username = str(dialog.get("username") or "").strip()
        if not username:
            continue

        # Сохраняем контакт для VIP-радара (даже если последнее сообщение было от нас или чат в архиве)
        if not dialog.get("blocked"):
            contacts.add(username.lower())

        if dialog.get("is_archived") or dialog.get("blocked"):
            continue

        member_id = _parse_int(dialog.get("member_id"))
        last_msg = dialog.get("lastMessage") if isinstance(dialog.get("lastMessage"), dict) else {}
        msg_from = _parse_int(last_msg.get("MSGFROM") or dialog.get("MSGFROM"))
        mid = _parse_int(last_msg.get("MID") or dialog.get("MID"))

        # Игнорируем диалоги, где последнее сообщение отправили мы сами
        if not mid or (member_id and msg_from == member_id):
            continue

        raw_text = last_msg.get("message") or dialog.get("message") or ""
        text = _clean_text(raw_text)
        files = last_msg.get("files") if isinstance(last_msg.get("files"), list) else []
        has_voice = bool(last_msg.get("voiceMessage"))
        unread_count = _parse_int(dialog.get("unread_count"))
        has_active_order = bool(dialog.get("has_active_order"))
        ts = _parse_int(last_msg.get("time") or dialog.get("time"))

        incoming.append(
            InboxMessage(
                mid=mid,
                username=username,
                text=text,
                unread_count=unread_count,
                files_count=len(files),
                has_voice=has_voice,
                has_active_order=has_active_order,
                timestamp=ts,
                url=f"https://kwork.ru/inbox/{username}",
            )
        )

    incoming.sort(key=lambda m: (m.timestamp, m.mid))
    return InboxSnapshot(incoming=incoming, contact_usernames=contacts)


def fetch_incoming_messages(retries: int = 2) -> list[InboxMessage]:
    return fetch_inbox_snapshot(retries=retries).incoming
