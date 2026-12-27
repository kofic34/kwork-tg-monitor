"""
Точка входа для монитора Kwork -> Telegram.
Запускается по расписанию в GitHub Actions каждые 5 минут (или локально).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

from config import INITIAL_SEND_LIMIT, MAX_SEND_PER_RUN, PAGES_TO_CHECK
from kwork_parser import fetch_matching_projects
from screenshotter import KworkScreenshotter, save_debug_slices
from state import load_seen_ids, save_seen_ids
from telegram_sender import build_caption, send_project_to_telegram

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("kwork_monitor")


def run_once(bot_token: str, chat_id: str, dry_run: bool = False, dry_limit: int = 2) -> int:
    seen_ids, is_first_run = load_seen_ids()
    seen_set = set(seen_ids)
    logger.info("Загружено %d ранее отправленных проектов (first_run=%s)", len(seen_ids), is_first_run)

    projects = fetch_matching_projects(pages=PAGES_TO_CHECK)
    if not projects:
        logger.info("Подходящих проектов не найдено.")
        return 0

    new_projects = [p for p in projects if p.id not in seen_set]
    logger.info("Новых подходящих проектов: %d", len(new_projects))

    if not new_projects:
        logger.info("Новых проектов нет.")
        return 0

    if dry_run:
        to_process = new_projects[:dry_limit]
        out_dir = Path("screenshots")
        out_dir.mkdir(exist_ok=True)
        with KworkScreenshotter() as shotter:
            for project in to_process:
                slices = shotter.capture_project(project)
                saved = save_debug_slices(slices, str(out_dir / f"project_{project.id}"))
                logger.info("DRY RUN: проект #%d -> %d скрин(ов): %s", project.id, len(saved), saved)
                print("\n--- CAPTION ---")
                print(build_caption(project, len(slices)))
                print("---------------\n")
        return 0

    # При самом первом запуске отправляем только INITIAL_SEND_LIMIT самых свежих,
    # а остальные найденные помечаем как просмотренные, чтобы не заспамить личку.
    if is_first_run:
        to_send = new_projects[:INITIAL_SEND_LIMIT]
        skipped_initial = new_projects[INITIAL_SEND_LIMIT:]
        for p in skipped_initial:
            seen_ids.append(p.id)
        logger.info(
            "Первый запуск: отправлю %d свежих проектов, %d старых помечу как просмотренные",
            len(to_send),
            len(skipped_initial),
        )
    else:
        to_send = new_projects[:MAX_SEND_PER_RUN]

    # Отправляем от более старого к самому новому, чтобы в Telegram самые свежие были внизу
    to_send = list(reversed(to_send))

    sent_count = 0
    with KworkScreenshotter() as shotter:
        for idx, project in enumerate(to_send):
            try:
                logger.info("Снимаю скриншот проекта #%d: %s", project.id, project.title)
                slices = shotter.capture_project(project)
                logger.info(
                    "Отправляю проект #%d в Telegram (%d скрин.)",
                    project.id,
                    len(slices),
                )
                send_project_to_telegram(bot_token, chat_id, project, slices)
                seen_ids.append(project.id)
                sent_count += 1
                # Небольшая пауза между отдельными проектами, чтобы Telegram не путал порядок
                if idx < len(to_send) - 1:
                    time.sleep(1.5)
            except Exception as exc:
                logger.exception("Ошибка при обработке проекта #%d: %s", project.id, exc)

    save_seen_ids(seen_ids)
    logger.info("Готово! Отправлено проектов: %d", sent_count)
    return sent_count


def run(
    dry_run: bool = False,
    dry_limit: int = 2,
    loop_minutes: int = 0,
    interval_seconds: int = 180,
) -> int:
    bot_token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()

    if not dry_run and (not bot_token or not chat_id):
        logger.error(
            "Не заданы переменные окружения TG_BOT_TOKEN и/или TG_CHAT_ID. "
            "Добавь их в GitHub Secrets или локальный .env."
        )
        return 1

    if dry_run or loop_minutes <= 0:
        run_once(bot_token, chat_id, dry_run=dry_run, dry_limit=dry_limit)
        return 0

    deadline = time.monotonic() + loop_minutes * 60
    cycle = 0
    while True:
        cycle += 1
        logger.info("=== Цикл проверки #%d ===", cycle)
        try:
            run_once(bot_token, chat_id)
        except Exception as exc:
            logger.exception("Ошибка в цикле #%d: %s", cycle, exc)

        remaining = deadline - time.monotonic()
        if remaining < 30:
            break
        sleep_for = min(interval_seconds, int(remaining))
        logger.info("Следующая проверка через %d сек...", sleep_for)
        time.sleep(sleep_for)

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
        help="Если > 0, крутить проверки в цикле указанное число минут (компенсирует задержки cron GitHub)",
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=180,
        help="Пауза между проверками в режиме --loop-minutes (по умолчанию 180 сек = 3 мин)",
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
