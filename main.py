"""
Точка входа для монитора Kwork -> Telegram:
1. Новые заказы с биржи (вкладка «♥ Любимые») — со скриншотами, ценой, % найма и ссылкой.
2. Входящие личные сообщения на Kwork (/inbox) — проверка каждую минуту, мгновенное уведомление в TG.
3. ⭐ VIP-радар знакомых клиентов — отслеживает все ники из открытой лички (/inbox) по ВСЕЙ бирже
   (?c=all) и присылает их заказы отдельным ярко помеченным сообщением со ссылкой сразу в личку.
   Работает независимо от /stop и фильтра рубрик!
4. Команды управления прямо в Telegram:
   - /stop (или «стоп») — приостановить обычную рассылку заказов (личные сообщения и VIP-радар работают);
   - /start (или «старт») — возобновить рассылку и сразу прислать 5 последних заказов;
   - /status (или «статус») — показать текущее состояние бота.
"""

from __future__ import annotations

import argparse
import html as html_lib
import logging
import os
import re
import sys
import time
from pathlib import Path

from config import (
    INBOX_CHECK_INTERVAL_SECONDS,
    INITIAL_SEND_LIMIT,
    MAX_SEND_PER_RUN,
    PAGES_TO_CHECK,
    START_SEND_LIMIT,
    TG_POLL_INTERVAL_SECONDS,
)
from email_monitor import fetch_kwork_emails, is_email_configured
from kwork_inbox import fetch_inbox_snapshot
from kwork_parser import KworkProject, fetch_all_projects, fetch_matching_projects
from screenshotter import KworkScreenshotter, save_debug_slices
from state import BotState, load_state, save_state
from telegram_sender import (
    build_caption,
    fetch_tg_commands,
    register_bot_commands,
    send_inbox_message_to_telegram,
    send_kwork_email_to_telegram,
    send_project_to_telegram,
    send_text_message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("kwork_monitor")


def _send_projects_batch(
    bot_token: str,
    chat_id: str,
    projects_to_send: list[KworkProject],
    state: BotState,
    is_vip: bool = False,
) -> int:
    if not projects_to_send:
        return 0

    # Отправляем от более старого к самому свежему, чтобы самый новый был внизу чата
    ordered = list(reversed(projects_to_send))
    sent_count = 0

    with KworkScreenshotter() as shotter:
        for idx, project in enumerate(ordered):
            try:
                tag = "VIP-проекта" if is_vip else "проекта"
                logger.info("Снимаю скриншот %s #%d: %s", tag, project.id, project.title)
                slices = shotter.capture_project(project)
                logger.info(
                    "Отправляю %s #%d в Telegram (%d скрин.)",
                    tag,
                    project.id,
                    len(slices),
                )
                send_project_to_telegram(bot_token, chat_id, project, slices, is_vip=is_vip)
                state.seen_ids.append(project.id)
                if is_vip:
                    state.seen_vip_ids.append(project.id)
                sent_count += 1
                if idx < len(ordered) - 1:
                    time.sleep(1.5)
            except Exception as exc:
                logger.exception("Ошибка при обработке проекта #%d: %s", project.id, exc)

    return sent_count


def _parse_user_arg(raw: str) -> list[str]:
    """
    Принимает ник, @ник, ссылку kwork.ru/user/<ник> или несколько через запятую/пробел.
    """
    items: list[str] = []
    for chunk in re.split(r"[,;\s]+", raw.strip()):
        token = chunk.strip()
        if not token:
            continue
        m = re.search(r"kwork\.ru/(?:user|inbox)/([^/?#]+)", token, re.IGNORECASE)
        if m:
            token = m.group(1)
        token = token.lstrip("@").lower()
        if token and token not in items:
            items.append(token)
    return items


def _parse_word_arg(raw: str) -> list[str]:
    """
    Принимает слово/фразу или несколько через запятую.
    """
    items: list[str] = []
    for chunk in raw.split(","):
        phrase = chunk.strip().lower()
        if phrase and phrase not in items:
            items.append(phrase)
    return items


def _is_project_banned(project: KworkProject, state: BotState, check_words: bool = True) -> bool:
    buyer = project.buyer_username.strip().lower()
    if buyer and buyer in set(state.banned_users):
        return True
    if check_words and state.banned_words:
        haystack = f"{project.title}\n{project.description}".lower()
        for word in state.banned_words:
            if word and word in haystack:
                return True
    return False


def check_vip_projects(bot_token: str, chat_id: str, state: BotState) -> int:
    """
    Независимый VIP-радар: ищет на ВСЕЙ бирже (?c=all) заказы от пользователей,
    с которыми уже есть открытая личка на Kwork. Работает даже при /stop!
    """
    contact_set = {u.strip().lower() for u in state.known_contacts if u.strip()}
    if not contact_set:
        return 0

    all_projects = fetch_all_projects(pages=PAGES_TO_CHECK)
    if not all_projects:
        return 0

    seen_vip_set = set(state.seen_vip_ids)
    vip_matches = [
        p
        for p in all_projects
        if p.buyer_username.strip().lower() in contact_set
        and p.id not in seen_vip_set
        and not _is_project_banned(p, state, check_words=False)
    ]
    if not vip_matches:
        return 0

    logger.info("⭐ Найдено %d новых заказов от знакомых клиентов из лички!", len(vip_matches))
    sent = _send_projects_batch(
        bot_token,
        chat_id,
        vip_matches[:MAX_SEND_PER_RUN],
        state,
        is_vip=True,
    )
    save_state(state)
    logger.info("⭐ Отправлено VIP-заказов: %d", sent)
    return sent


def check_projects(
    bot_token: str,
    chat_id: str,
    state: BotState,
    force_latest_count: int | None = None,
) -> int:
    projects = fetch_matching_projects(pages=PAGES_TO_CHECK)
    if not projects:
        logger.info("Подходящих проектов не найдено.")
        return 0

    filtered = [p for p in projects if not _is_project_banned(p, state, check_words=True)]
    blocked_cnt = len(projects) - len(filtered)
    if blocked_cnt:
        logger.info("Отсеяно по чёрному списку (слова/заказчики): %d", blocked_cnt)

    if force_latest_count is not None:
        to_send = filtered[:force_latest_count]
        sent = _send_projects_batch(bot_token, chat_id, to_send, state)
        for p in projects:
            state.seen_ids.append(p.id)
        save_state(state)
        logger.info("По команде /start отправлено %d последних проектов.", sent)
        return sent

    seen_set = set(state.seen_ids)
    new_projects = [p for p in filtered if p.id not in seen_set]
    logger.info("Новых подходящих проектов: %d", len(new_projects))
    if not new_projects:
        return 0

    if state.is_first_run:
        to_send = new_projects[:INITIAL_SEND_LIMIT]
        for p in new_projects[INITIAL_SEND_LIMIT:]:
            state.seen_ids.append(p.id)
        state.is_first_run = False
    else:
        to_send = new_projects[:MAX_SEND_PER_RUN]

    sent = _send_projects_batch(bot_token, chat_id, to_send, state)
    save_state(state)
    logger.info("Готово! Отправлено проектов: %d", sent)
    return sent


def check_inbox(bot_token: str, chat_id: str, state: BotState) -> int:
    """
    Проверяет входящие личные сообщения на Kwork (/inbox), обновляет базу ников
    открытых диалогов (known_contacts) и шлёт новые входящие сообщения в Telegram.
    Работает всегда (даже при /stop).
    """
    snapshot = fetch_inbox_snapshot()

    # Обновляем базу ников из открытых диалогов для VIP-радара
    contacts_changed = False
    existing_contacts = set(state.known_contacts)
    for username in sorted(snapshot.contact_usernames):
        if username not in existing_contacts:
            state.known_contacts.append(username)
            existing_contacts.add(username)
            contacts_changed = True

    if contacts_changed:
        logger.info("Обновлена база контактов из лички Kwork: всего %d ников", len(state.known_contacts))
        save_state(state)

    incoming = snapshot.incoming
    if not incoming:
        if not state.inbox_initialized:
            state.inbox_initialized = True
            save_state(state)
        return 0

    seen_set = set(state.seen_inbox_mids)

    if not state.inbox_initialized:
        to_send = [m for m in incoming if m.unread_count > 0]
        for m in incoming:
            if m.unread_count == 0:
                state.seen_inbox_mids.append(m.mid)
        state.inbox_initialized = True
    else:
        to_send = [m for m in incoming if m.mid not in seen_set]

    if not to_send:
        save_state(state)
        return 0

    sent = 0
    for idx, msg in enumerate(to_send):
        try:
            logger.info("Новое личное сообщение от %s (MID=%d)", msg.username, msg.mid)
            send_inbox_message_to_telegram(bot_token, chat_id, msg)
            state.seen_inbox_mids.append(msg.mid)
            sent += 1
            if idx < len(to_send) - 1:
                time.sleep(1.0)
        except Exception as exc:
            logger.exception("Ошибка отправки личного сообщения MID=%d: %s", msg.mid, exc)

    save_state(state)
    logger.info("Отправлено личных сообщений с Kwork: %d", sent)
    return sent


def check_email(bot_token: str, chat_id: str, state: BotState) -> int:
    """
    Проверяет Gmail (IMAP) на письма от kwork.ru (приглашения на проекты без коннектов
    и важные уведомления). Работает всегда (даже при /stop).
    """
    if not is_email_configured():
        return 0

    emails = fetch_kwork_emails()
    if not emails:
        if not state.email_initialized:
            state.email_initialized = True
            save_state(state)
        return 0

    seen_set = set(state.seen_email_uids)
    if not state.email_initialized:
        # При первом подключении почты старые прочитанные помечаем виденными,
        # а непрочитанные приглашения отправляем сразу!
        to_send = [m for m in emails if m.is_unseen and m.is_invite]
        for m in emails:
            if not (m.is_unseen and m.is_invite):
                state.seen_email_uids.append(m.uid)
        state.email_initialized = True
    else:
        to_send = [m for m in emails if m.uid not in seen_set]

    if not to_send:
        save_state(state)
        return 0

    sent = 0
    for idx, mail in enumerate(to_send):
        try:
            logger.info("Новое письмо Kwork (UID=%d, invite=%s): %s", mail.uid, mail.is_invite, mail.subject)
            send_kwork_email_to_telegram(bot_token, chat_id, mail)
            state.seen_email_uids.append(mail.uid)
            sent += 1
            if idx < len(to_send) - 1:
                time.sleep(1.0)
        except Exception as exc:
            logger.exception("Ошибка отправки письма UID=%d: %s", mail.uid, exc)

    save_state(state)
    logger.info("Отправлено писем Kwork из почты: %d", sent)
    return sent


def process_commands(bot_token: str, chat_id: str, state: BotState) -> bool:
    """
    Опрашивает новые команды (/start, /stop, /status) от владельца.
    Возвращает True, если была обработана команда /start (чтобы сбросить таймер проверки заказов).
    """
    commands, new_uid = fetch_tg_commands(bot_token, chat_id, state.last_update_id)
    if new_uid != state.last_update_id:
        state.last_update_id = new_uid
        save_state(state)

    if not commands:
        return False

    restarted = False
    for cmd, arg in commands:
        if cmd == "stop":
            state.paused = True
            save_state(state)
            logger.info("Получена команда /stop — обычная рассылка заказов приостановлена.")
            send_text_message(
                bot_token,
                chat_id,
                "⏸ <b>Рассылка обычных заказов с биржи остановлена.</b>\n"
                "💬 Личные сообщения из чата Kwork и ⭐ заказы от знакомых клиентов из лички продолжают приходить!\n\n"
                "Чтобы снова включить обычные заказы (и получить 5 последних), отправь /start",
            )
        elif cmd == "start":
            state.paused = False
            save_state(state)
            logger.info("Получена команда /start — возобновляю и отправляю %d последних заказов.", START_SEND_LIMIT)
            send_text_message(
                bot_token,
                chat_id,
                f"▶️ <b>Рассылка заказов включена!</b> Отправляю {START_SEND_LIMIT} последних заказов с биржи...",
            )
            try:
                check_projects(bot_token, chat_id, state, force_latest_count=START_SEND_LIMIT)
            except Exception as exc:
                logger.exception("Ошибка при отправке последних заказов по /start: %s", exc)
            restarted = True
        elif cmd == "ban_word":
            words = _parse_word_arg(arg)
            if not words:
                send_text_message(
                    bot_token,
                    chat_id,
                    "ℹ️ Укажи стоп-слово или фразу после команды.\n"
                    "Примеры:\n<code>/ban_word бесплатно</code>\n<code>/ban_word за отзыв, тестовое, перекуп</code>",
                )
                continue
            added = []
            for w in words:
                if w not in state.banned_words:
                    state.banned_words.append(w)
                    added.append(w)
            save_state(state)
            if added:
                added_txt = ", ".join(f"<code>{html_lib.escape(w)}</code>" for w in added)
                send_text_message(bot_token, chat_id, f"🚫 Добавлено в стоп-слова: {added_txt}\nВсего стоп-слов: <b>{len(state.banned_words)}</b> (/banlist)")
            else:
                send_text_message(bot_token, chat_id, "ℹ️ Эти стоп-слова уже есть в чёрном списке (/banlist).")
        elif cmd == "unban_word":
            words = _parse_word_arg(arg)
            if not words:
                send_text_message(bot_token, chat_id, "ℹ️ Пример: <code>/unban_word бесплатно</code>")
                continue
            removed = [w for w in words if w in state.banned_words]
            state.banned_words = [w for w in state.banned_words if w not in set(words)]
            save_state(state)
            if removed:
                rem_txt = ", ".join(f"<code>{html_lib.escape(w)}</code>" for w in removed)
                send_text_message(bot_token, chat_id, f"✅ Убрано из стоп-слов: {rem_txt}")
            else:
                send_text_message(bot_token, chat_id, "ℹ️ Таких слов не было в чёрном списке (/banlist).")
        elif cmd == "ban_user":
            users = _parse_user_arg(arg)
            if not users:
                send_text_message(
                    bot_token,
                    chat_id,
                    "ℹ️ Укажи ник заказчика (или ссылку на его профиль).\n"
                    "Пример: <code>/ban_user andreidmitriev17647</code>",
                )
                continue
            added = []
            for u in users:
                if u not in state.banned_users:
                    state.banned_users.append(u)
                    added.append(u)
            save_state(state)
            if added:
                added_txt = ", ".join(f"<code>{html_lib.escape(u)}</code>" for u in added)
                send_text_message(bot_token, chat_id, f"🚫 Заказчик(и) добавлены в ЧС: {added_txt}\nВсего в ЧС: <b>{len(state.banned_users)}</b> (/banlist)")
            else:
                send_text_message(bot_token, chat_id, "ℹ️ Этот заказчик уже в чёрном списке (/banlist).")
        elif cmd == "unban_user":
            users = _parse_user_arg(arg)
            if not users:
                send_text_message(bot_token, chat_id, "ℹ️ Пример: <code>/unban_user andreidmitriev17647</code>")
                continue
            removed = [u for u in users if u in state.banned_users]
            state.banned_users = [u for u in state.banned_users if u not in set(users)]
            save_state(state)
            if removed:
                rem_txt = ", ".join(f"<code>{html_lib.escape(u)}</code>" for u in removed)
                send_text_message(bot_token, chat_id, f"✅ Заказчик(и) убраны из ЧС: {rem_txt}")
            else:
                send_text_message(bot_token, chat_id, "ℹ️ Такого заказчика не было в ЧС (/banlist).")
        elif cmd == "banlist":
            words_str = (
                ", ".join(f"<code>{html_lib.escape(w)}</code>" for w in state.banned_words)
                if state.banned_words
                else "<i>пусто</i>"
            )
            users_str = (
                ", ".join(f"<code>{html_lib.escape(u)}</code>" for u in state.banned_users)
                if state.banned_users
                else "<i>пусто</i>"
            )
            send_text_message(
                bot_token,
                chat_id,
                f"🚫 <b>Чёрный список:</b>\n\n"
                f"🔤 <b>Стоп-слова ({len(state.banned_words)}):</b> {words_str}\n"
                f"👤 <b>Заказчики ({len(state.banned_users)}):</b> {users_str}\n\n"
                f"Добавить: <code>/ban_word фраза</code> или <code>/ban_user ник</code>\n"
                f"Убрать: <code>/unban_word фраза</code> или <code>/unban_user ник</code>",
            )
        elif cmd == "status":
            orders_status = "⏸ на паузе (/start чтобы включить)" if state.paused else "✅ активна (каждые 2 мин)"
            email_status = "✅ активна (каждую 1 мин)" if is_email_configured() else "⚠️ не подключена (добавь GMAIL_USER и GMAIL_APP_PASSWORD)"
            send_text_message(
                bot_token,
                chat_id,
                f"🤖 <b>Статус Kwork-бота:</b>\n\n"
                f"📋 Обычные заказы с биржи: {orders_status}\n"
                f"⭐ Радар знакомых клиентов: ✅ активен всегда (контактов из лички: <b>{len(state.known_contacts)}</b>)\n"
                f"💬 Личные сообщения Kwork: ✅ активны всегда (каждую 1 мин)\n"
                f"📧 Почта Kwork (приглашения без коннектов): {email_status}\n"
                f"🚫 Чёрный список: <b>{len(state.banned_words)}</b> стоп-слов, <b>{len(state.banned_users)}</b> заказчиков (/banlist)\n"
                f"📦 Отслежено проектов: {len(state.seen_ids)}",
            )

    return restarted


def run_dry(dry_limit: int = 2) -> int:
    projects = fetch_matching_projects(pages=PAGES_TO_CHECK)
    if not projects:
        logger.info("Подходящих проектов не найдено.")
        return 0

    out_dir = Path("screenshots")
    out_dir.mkdir(exist_ok=True)
    with KworkScreenshotter() as shotter:
        for project in projects[:dry_limit]:
            slices = shotter.capture_project(project)
            saved = save_debug_slices(slices, str(out_dir / f"project_{project.id}"))
            logger.info("DRY RUN: проект #%d -> %d скрин(ов): %s", project.id, len(saved), saved)
            print("\n--- CAPTION ---")
            print(build_caption(project, len(slices)))
            print("---------------\n")
    return 0


def run(
    dry_run: bool = False,
    dry_limit: int = 2,
    loop_minutes: int = 0,
    interval_seconds: int = 120,
) -> int:
    if dry_run:
        return run_dry(dry_limit=dry_limit)

    bot_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        logger.error("Не заданы переменные окружения TG_BOT_TOKEN и/или TG_CHAT_ID.")
        return 1

    register_bot_commands(bot_token)
    state = load_state()
    if state.last_update_id == 0:
        _, initial_uid = fetch_tg_commands(bot_token, chat_id, 0)
        if initial_uid > 0:
            state.last_update_id = initial_uid
            save_state(state)
    logger.info(
        "Старт: seen_ids=%d, seen_vip=%d, contacts=%d, paused=%s, last_update_id=%d",
        len(state.seen_ids),
        len(state.seen_vip_ids),
        len(state.known_contacts),
        state.paused,
        state.last_update_id,
    )

    if loop_minutes <= 0:
        restarted = process_commands(bot_token, chat_id, state)
        check_inbox(bot_token, chat_id, state)
        check_email(bot_token, chat_id, state)
        check_vip_projects(bot_token, chat_id, state)
        if not state.paused and not restarted:
            check_projects(bot_token, chat_id, state)
        return 0

    deadline = time.monotonic() + loop_minutes * 60
    next_projects_at = 0.0
    next_inbox_at = 0.0
    cycle = 0

    while True:
        now = time.monotonic()
        if now >= deadline:
            break

        # 1. Быстрая обработка команд (/start, /stop, /status)
        try:
            restarted = process_commands(bot_token, chat_id, state)
            if restarted:
                next_projects_at = time.monotonic() + interval_seconds
        except Exception as exc:
            logger.exception("Ошибка обработки команд Telegram: %s", exc)

        # 2. Проверка входящих личных сообщений, контактов и почты Gmail (каждую минуту)
        now = time.monotonic()
        if now >= next_inbox_at:
            try:
                check_inbox(bot_token, chat_id, state)
            except Exception as exc:
                logger.exception("Ошибка проверки входящих сообщений Kwork: %s", exc)
            try:
                check_email(bot_token, chat_id, state)
            except Exception as exc:
                logger.exception("Ошибка проверки почты Kwork: %s", exc)
            next_inbox_at = time.monotonic() + INBOX_CHECK_INTERVAL_SECONDS

        # 3. Проверка биржи: сначала VIP-радар (всегда!), затем обычные заказы (если не /stop)
        now = time.monotonic()
        if now >= next_projects_at:
            cycle += 1
            try:
                check_vip_projects(bot_token, chat_id, state)
            except Exception as exc:
                logger.exception("Ошибка VIP-радара в цикле #%d: %s", cycle, exc)

            if state.paused:
                logger.info("Цикл #%d: обычные заказы на паузе (/stop), VIP-радар отработал.", cycle)
            else:
                logger.info("=== Цикл проверки биржи #%d ===", cycle)
                try:
                    check_projects(bot_token, chat_id, state)
                except Exception as exc:
                    logger.exception("Ошибка в цикле биржи #%d: %s", cycle, exc)
            next_projects_at = time.monotonic() + interval_seconds

        # 4. Спим короткими шагами по 5 сек для быстрого отклика на /stop и /start
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(TG_POLL_INTERVAL_SECONDS, remaining))

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Kwork -> Telegram monitor")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Тестовый запуск: сохранить скриншоты в ./screenshots без отправки в Telegram",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=2,
        help="Сколько проектов обработать в --dry-run режиме (по умолчанию 2)",
    )
    parser.add_argument(
        "--loop-minutes",
        type=int,
        default=0,
        help="Если > 0, крутить проверки в цикле указанное число минут",
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=120,
        help="Интервал проверки биржи в секундах (по умолчанию 120 сек = 2 мин)",
    )
    args = parser.parse_args()
    sys.exit(
        run(
            dry_run=args.dry_run,
            dry_limit=args.limit,
            loop_minutes=args.loop_minutes,
            interval_seconds=args.interval_seconds,
        )
    )


if __name__ == "__main__":
    main()
