"""
Отправка уведомлений в Telegram (личный чат) через Bot API.
Каждый проект уходит ОТДЕЛЬНЫМ сообщением:
- 1 скриншот -> sendPhoto с подписью и ссылкой;
- 2+ скриншота (если карточка длинная) -> sendMediaGroup (альбом одного проекта) с подписью.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import time

import requests

from email_monitor import KworkEmail
from kwork_inbox import InboxMessage
from kwork_parser import KworkProject

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
MAX_CAPTION_LEN = 1024
MAX_TEXT_LEN = 4000


def _format_rub(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " ₽"


def build_caption(project: KworkProject, parts_count: int, is_vip: bool = False) -> str:
    title = html_lib.escape(project.title)
    category = html_lib.escape(project.category_name)
    buyer = html_lib.escape(project.buyer_username)

    price_line = f"💰 <b>Бюджет:</b> до <b>{_format_rub(project.price_limit)}</b>"
    if project.possible_price_limit:
        price_line += f" (допустимый до {_format_rub(project.possible_price_limit)})"

    parts_note = f"🖼 Скриншотов: {parts_count} шт." if parts_count > 1 else ""

    if is_vip:
        inbox_url = f"https://kwork.ru/inbox/{project.buyer_username}"
        lines = [
            "⭐🔥 <b>ЗНАКОМЫЙ КЛИЕНТ ВЫЛОЖИЛ ЗАКАЗ!</b> 🔥⭐",
            "",
            f"📌 <b>{title}</b>",
            "",
            f"🤝 <b>Из твоей лички:</b> <b>{buyer}</b> — проектов: <b>{project.wants_count}</b>, нанято: <b>{project.hired_percent}%</b>",
            price_line,
            f"📂 <b>Рубрика:</b> {category}",
            f"📩 <b>Предложений:</b> {project.offers_count}" + (f" · ⏳ {html_lib.escape(project.time_left)}" if project.time_left else ""),
        ]
        if parts_note:
            lines.append(parts_note)
        lines.append("")
        lines.append(f'💬 <a href="{inbox_url}">Написать сразу в личку</a>: {inbox_url}')
        lines.append(f'🔗 <a href="{project.url}">Открыть заказ на бирже</a>: {project.url}')
    else:
        lines = [
            f"🆕 <b>{title}</b>",
            "",
            price_line,
            f"📂 <b>Рубрика:</b> {category}",
            f"👤 <b>Заказчик:</b> {buyer} — проектов: <b>{project.wants_count}</b>, нанято: <b>{project.hired_percent}%</b>",
            f"📩 <b>Предложений:</b> {project.offers_count}" + (f" · ⏳ {html_lib.escape(project.time_left)}" if project.time_left else ""),
        ]
        if parts_note:
            lines.append(parts_note)
        lines.append("")
        lines.append(f'🔗 <a href="{project.url}">Открыть проект на Kwork</a>\n{project.url}')

    caption = "\n".join(lines)
    if len(caption) > MAX_CAPTION_LEN:
        caption = caption[: MAX_CAPTION_LEN - 3] + "..."
    return caption


def _post_with_retry(url: str, data: dict, files: dict | None = None, retries: int = 3) -> dict:
    last_error = ""
    for attempt in range(1, retries + 1):
        resp = requests.post(url, data=data, files=files, timeout=40)
        if resp.status_code == 429:
            retry_after = 5
            try:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
            except Exception:
                pass
            logger.warning("Telegram 429 rate limit, жду %d сек...", retry_after)
            time.sleep(retry_after + 1)
            continue

        if resp.ok:
            payload = resp.json()
            if payload.get("ok"):
                return payload
            last_error = str(payload)
        else:
            last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in (400, 401, 403):
                break

        logger.warning("Ошибка Telegram API (попытка %d/%d): %s", attempt, retries, last_error)
        if attempt < retries:
            time.sleep(2 * attempt)

    raise RuntimeError(f"Не удалось отправить сообщение в Telegram: {last_error}")


def send_text_message(
    bot_token: str,
    chat_id: str,
    text: str,
    disable_web_page_preview: bool = True,
) -> None:
    url = TELEGRAM_API_BASE.format(token=bot_token, method="sendMessage")
    if len(text) > MAX_TEXT_LEN:
        text = text[: MAX_TEXT_LEN - 3] + "..."
    data = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true" if disable_web_page_preview else "false",
    }
    _post_with_retry(url, data=data)


def send_inbox_message_to_telegram(
    bot_token: str,
    chat_id: str,
    msg: InboxMessage,
) -> None:
    sender = html_lib.escape(msg.username)
    order_badge = " · 🟢 активный заказ" if msg.has_active_order else ""
    unread_badge = f" (непрочитанных: {msg.unread_count})" if msg.unread_count > 1 else ""

    lines = [
        f"💬 <b>Новое личное сообщение на Kwork!</b>{unread_badge}",
        "",
        f"👤 <b>От:</b> {sender}{order_badge}",
    ]

    if msg.text:
        preview = msg.text if len(msg.text) <= 3000 else msg.text[:2997] + "..."
        lines.append("")
        lines.append(f"📝 {html_lib.escape(preview)}")

    extras: list[str] = []
    if msg.files_count:
        extras.append(f"📎 Прикреплено файлов: {msg.files_count}")
    if msg.has_voice:
        extras.append("🎤 Голосовое сообщение")
    if extras:
        lines.append("")
        lines.extend(extras)

    lines.append("")
    lines.append(f'🔗 <a href="{msg.url}">Ответить в чате Kwork</a>\n{msg.url}')
    send_text_message(bot_token, chat_id, "\n".join(lines), disable_web_page_preview=True)


def send_kwork_email_to_telegram(
    bot_token: str,
    chat_id: str,
    mail: KworkEmail,
) -> None:
    if mail.is_invite:
        header = "🎁🔥 <b>ПРИГЛАШЕНИЕ НА ПРОЕКТ БЕЗ КОННЕКТОВ! (из почты)</b> 🔥🎁"
    else:
        header = "📧 <b>Новое письмо от Kwork (из почты)</b>"

    lines = [
        header,
        "",
        f"📌 <b>Тема:</b> {html_lib.escape(mail.subject)}",
    ]
    if mail.body_preview:
        preview = mail.body_preview if len(mail.body_preview) <= 1400 else mail.body_preview[:1397] + "..."
        lines.append("")
        lines.append(html_lib.escape(preview))
    if mail.links:
        lines.append("")
        for url in mail.links:
            lines.append(f"🔗 {url}")

    send_text_message(bot_token, chat_id, "\n".join(lines), disable_web_page_preview=True)


def register_bot_commands(bot_token: str) -> None:
    """
    Регистрирует кнопки меню команд в Telegram.
    """
    url = TELEGRAM_API_BASE.format(token=bot_token, method="setMyCommands")
    commands = [
        {"command": "start", "description": "Включить заказы и прислать 5 последних"},
        {"command": "stop", "description": "Приостановить обычные заказы с биржи"},
        {"command": "status", "description": "Показать статус бота и статистику"},
        {"command": "ban_word", "description": "Добавить стоп-слово (напр. /ban_word бесплатно)"},
        {"command": "ban_user", "description": "Забанить заказчика (напр. /ban_user ник)"},
        {"command": "unban_word", "description": "Убрать стоп-слово из ЧС"},
        {"command": "unban_user", "description": "Разбанить заказчика"},
        {"command": "banlist", "description": "Показать чёрный список слов и заказчиков"},
    ]
    try:
        requests.post(url, data={"commands": json.dumps(commands, ensure_ascii=False)}, timeout=15)
    except requests.RequestException as exc:
        logger.debug("Не удалось зарегистрировать команды бота: %s", exc)


def fetch_tg_commands(
    bot_token: str,
    allowed_chat_id: str,
    last_update_id: int,
) -> tuple[list[tuple[str, str]], int]:
    """
    Читает новые команды из Telegram только от владельца (allowed_chat_id).
    Возвращает (список (команда, аргумент), новый_last_update_id).
    """
    url = TELEGRAM_API_BASE.format(token=bot_token, method="getUpdates")
    params: dict[str, str | int] = {"timeout": 0, "limit": 50}
    if last_update_id > 0:
        params["offset"] = last_update_id + 1

    try:
        resp = requests.get(url, params=params, timeout=15)
        if not resp.ok:
            return [], last_update_id
        payload = resp.json()
        if not payload.get("ok"):
            return [], last_update_id
    except requests.RequestException as exc:
        logger.debug("Ошибка getUpdates: %s", exc)
        return [], last_update_id

    commands: list[tuple[str, str]] = []
    new_last = last_update_id

    for upd in payload.get("result") or []:
        uid = int(upd.get("update_id") or 0)
        if uid > new_last:
            new_last = uid

        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        if chat_id != str(allowed_chat_id):
            continue

        raw_text = str(msg.get("text") or "").strip()
        if not raw_text:
            continue

        parts = raw_text.split(maxsplit=1)
        token = parts[0].lower().split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if token in ("/start", "старт", "start"):
            commands.append(("start", arg))
        elif token in ("/stop", "стоп", "stop"):
            commands.append(("stop", arg))
        elif token in ("/status", "статус", "status"):
            commands.append(("status", arg))
        elif token in ("/ban_word", "/banword"):
            commands.append(("ban_word", arg))
        elif token in ("/unban_word", "/unbanword"):
            commands.append(("unban_word", arg))
        elif token in ("/ban_user", "/banuser"):
            commands.append(("ban_user", arg))
        elif token in ("/unban_user", "/unbanuser"):
            commands.append(("unban_user", arg))
        elif token in ("/banlist", "/bans", "чс"):
            commands.append(("banlist", arg))

    return commands, new_last


def send_project_to_telegram(
    bot_token: str,
    chat_id: str,
    project: KworkProject,
    screenshots: list[bytes],
    is_vip: bool = False,
) -> None:
    """
    Отправляет ОДИН проект отдельным сообщением (фото или медиагруппа, если скринов 2+).
    Если is_vip=True — оформляет яркой пометкой «ЗНАКОМЫЙ КЛИЕНТ» + ссылкой в личку.
    """
    if not screenshots:
        raise ValueError("Список скриншотов пуст")

    # Telegram sendMediaGroup поддерживает максимум 10 изображений за раз
    images = screenshots[:10]
    caption = build_caption(project, len(images), is_vip=is_vip)

    if len(images) == 1:
        url = TELEGRAM_API_BASE.format(token=bot_token, method="sendPhoto")
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
        files = {
            "photo": (f"kwork_{project.id}.png", images[0], "image/png"),
        }
        _post_with_retry(url, data=data, files=files)
        return

    url = TELEGRAM_API_BASE.format(token=bot_token, method="sendMediaGroup")
    media = []
    files = {}
    for idx, img_bytes in enumerate(images, start=1):
        attach_key = f"photo_{idx}"
        item: dict[str, str] = {
            "type": "photo",
            "media": f"attach://{attach_key}",
        }
        if idx == 1:
            item["caption"] = caption
            item["parse_mode"] = "HTML"
        media.append(item)
        files[attach_key] = (f"kwork_{project.id}_part{idx}.png", img_bytes, "image/png")

    data = {
        "chat_id": chat_id,
        "media": json.dumps(media, ensure_ascii=False),
    }
    _post_with_retry(url, data=data, files=files)
