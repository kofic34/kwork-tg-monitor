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

from kwork_parser import KworkProject

logger = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
MAX_CAPTION_LEN = 1024


def _format_rub(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " ₽"


def build_caption(project: KworkProject, parts_count: int) -> str:
    title = html_lib.escape(project.title)
    category = html_lib.escape(project.category_name)
    buyer = html_lib.escape(project.buyer_username)

    price_line = f"💰 <b>Бюджет:</b> до <b>{_format_rub(project.price_limit)}</b>"
    if project.possible_price_limit:
        price_line += f" (допустимый до {_format_rub(project.possible_price_limit)})"

    parts_note = f"\n🖼 Скриншотов: {parts_count} шт." if parts_count > 1 else ""

    lines = [
        f"🆕 <b>{title}</b>",
        "",
        price_line,
        f"📂 <b>Рубрика:</b> {category}",
        f"👤 <b>Заказчик:</b> {buyer} — проектов: <b>{project.wants_count}</b>, нанято: <b>{project.hired_percent}%</b>",
        f"📩 <b>Предложений:</b> {project.offers_count}" + (f" · ⏳ {html_lib.escape(project.time_left)}" if project.time_left else ""),
    ]
    if parts_note:
        lines.append(parts_note.strip())
    lines.append("")
    lines.append(f'🔗 <a href="{project.url}">Открыть проект на Kwork</a>\n{project.url}')

    caption = "\n".join(lines)
    if len(caption) > MAX_CAPTION_LEN:
        caption = caption[: MAX_CAPTION_LEN - 3] + "..."
    return caption


def _post_with_retry(url: str, data: dict, files: dict, retries: int = 3) -> dict:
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

        logger.warning("Ошибка Telegram API (попытка %d/%d): %s", attempt, retries, last_error)
        if attempt < retries:
            time.sleep(2 * attempt)

    raise RuntimeError(f"Не удалось отправить сообщение в Telegram: {last_error}")


def send_project_to_telegram(
    bot_token: str,
    chat_id: str,
    project: KworkProject,
    screenshots: list[bytes],
) -> None:
    """
    Отправляет ОДИН проект отдельным сообщением (фото или медиагруппа, если скринов 2+).
    """
    if not screenshots:
        raise ValueError("Список скриншотов пуст")

    # Telegram sendMediaGroup поддерживает максимум 10 изображений за раз
    images = screenshots[:10]
    caption = build_caption(project, len(images))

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
