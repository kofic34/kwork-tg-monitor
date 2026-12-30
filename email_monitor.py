"""
Монитор почты (Gmail IMAP) для писем от Kwork.
Главная задача — моментально ловить:
1. 🎁 Приглашения на проекты БЕЗ траты коннектов (приходят на почту!).
2. Важные сервисные письма от Kwork (заказы, споры, уведомления),
   при этом пропуская обычную часовую рассылку «Новые проекты на бирже» (news@kwork.ru),
   чтобы не дублировать основную ленту бота.

Работает через стандартный Python imaplib (никаких лишних зависимостей).
Требует GitHub Secrets: GMAIL_USER и GMAIL_APP_PASSWORD (пароль приложения Google).
"""

from __future__ import annotations

import email
import html as html_lib
import imaplib
import logging
import os
import re
from dataclasses import dataclass
from email.header import decode_header
from email.message import Message

logger = logging.getLogger(__name__)

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\n{3,}")
KWORK_LINK_RE = re.compile(r"https?://(?:www\.)?kwork\.ru/[^\s\"'<>)\]]+", re.IGNORECASE)

# Обычный часовой дайджест проектов (бот и так шлёт их каждые 2 минуты)
DIGEST_SUBJECT_MARKERS = (
    "новые проекты",
    "подборка проектов",
    "свежие проекты на бирже",
)

# Маркеры приглашений на проект без траты коннектов
INVITE_MARKERS = (
    "приглаш",
    "без траты коннектов",
    "без коннектов",
    "вас пригласили",
    "приглашение на проект",
)


@dataclass
class KworkEmail:
    uid: int
    sender: str
    subject: str
    body_preview: str
    links: list[str]
    is_invite: bool
    is_unseen: bool


def _decode_mime_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    decoded: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                decoded.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                decoded.append(chunk.decode("utf-8", errors="replace"))
        else:
            decoded.append(str(chunk))
    return "".join(decoded).strip()


def _extract_body_and_links(msg: Message) -> tuple[str, list[str]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")

            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    raw_for_links = "\n".join(html_parts + plain_parts)
    links: list[str] = []
    for url in KWORK_LINK_RE.findall(raw_for_links):
        clean_url = html_lib.unescape(url).rstrip(".,;)")
        # Отсекаем картинки/стили/отписку
        low = clean_url.lower()
        if any(skip in low for skip in (".png", ".jpg", ".gif", ".svg", "unsubscribe", "/images/", "cdn-edge")):
            continue
        if clean_url not in links:
            links.append(clean_url)

    # Приоритет ссылкам прямо на проекты / заказы / входящие
    priority_links = [u for u in links if any(p in u.lower() for p in ("/projects/", "/track", "/inbox", "/orders"))]
    final_links = (priority_links + [u for u in links if u not in priority_links])[:4]

    if plain_parts:
        body = "\n".join(plain_parts).strip()
    elif html_parts:
        h = "\n".join(html_parts)
        h = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", h)
        h = h.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n").replace("</p>", "\n")
        body = html_lib.unescape(TAG_RE.sub(" ", h))
    else:
        body = ""

    # Чистим лишние пробелы и пустые строки
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in body.splitlines()]
    body = WS_RE.sub("\n\n", "\n".join(ln for ln in lines if ln)).strip()
    return body[:1600], final_links


def is_email_configured() -> bool:
    return bool(os.environ.get("GMAIL_USER", "").strip() and os.environ.get("GMAIL_APP_PASSWORD", "").strip())


def fetch_kwork_emails(max_check: int = 25) -> list[KworkEmail]:
    """
    Читает последние письма от kwork.ru в INBOX (readonly=True — не помечает прочитанными).
    """
    user = os.environ.get("GMAIL_USER", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").strip().replace(" ", "")
    host = os.environ.get("IMAP_HOST", "imap.gmail.com").strip() or "imap.gmail.com"
    if not user or not password:
        return []

    results: list[KworkEmail] = []
    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(host, 993, timeout=25)
        imap.login(user, password)
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            return []

        status, data = imap.uid("SEARCH", None, "FROM", '"kwork.ru"')
        if status != "OK" or not data or not data[0]:
            return []

        all_uids = [int(x) for x in data[0].split() if x.isdigit()]
        recent_uids = all_uids[-max_check:]
        if not recent_uids:
            return []

        # Узнаём, какие из них сейчас непрочитанные
        unseen_set: set[int] = set()
        st_u, data_u = imap.uid("SEARCH", None, "UNSEEN", "FROM", '"kwork.ru"')
        if st_u == "OK" and data_u and data_u[0]:
            unseen_set = {int(x) for x in data_u[0].split() if x.isdigit()}

        for uid in recent_uids:
            st_f, msg_data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if st_f != "OK" or not msg_data:
                continue
            raw_bytes = None
            for part in msg_data:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], bytes):
                    raw_bytes = part[1]
                    break
            if not raw_bytes:
                continue

            msg = email.message_from_bytes(raw_bytes)
            sender = _decode_mime_header(msg.get("From"))
            subject = _decode_mime_header(msg.get("Subject"))
            body_preview, links = _extract_body_and_links(msg)

            subj_low = subject.lower()
            full_low = f"{subj_low}\n{body_preview.lower()}"

            is_invite = any(m in full_low for m in INVITE_MARKERS)

            # Пропускаем обычную часовую рассылку «Новые проекты» (если это не приглашение!)
            if not is_invite and "news@kwork.ru" in sender.lower() and any(m in subj_low for m in DIGEST_SUBJECT_MARKERS):
                continue

            results.append(
                KworkEmail(
                    uid=uid,
                    sender=sender,
                    subject=subject or "(без темы)",
                    body_preview=body_preview,
                    links=links,
                    is_invite=is_invite,
                    is_unseen=(uid in unseen_set),
                )
            )
    except Exception as exc:
        logger.warning("Ошибка проверки почты IMAP (%s): %s", host, exc)
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass

    results.sort(key=lambda e: e.uid)
    return results
