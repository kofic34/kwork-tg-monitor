"""
Хранилище ID уже отправленных проектов (data/seen_ids.json).
"""

from __future__ import annotations

import json
from pathlib import Path

from config import MAX_SEEN_IDS, STATE_FILE


def load_seen_ids(path: str = STATE_FILE) -> tuple[list[int], bool]:
    """
    Возвращает (список_id, is_first_run).
    is_first_run = True, если файл отсутствует или пуст.
    """
    file_path = Path(path)
    if not file_path.exists():
        return [], True

    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        ids = [int(x) for x in data.get("seen_ids", [])]
        return ids, len(ids) == 0
    except (json.JSONDecodeError, ValueError, TypeError):
        return [], True


def save_seen_ids(seen_ids: list[int], path: str = STATE_FILE) -> None:
    """
    Сохраняет последние MAX_SEEN_IDS уникальных ID с сохранением порядка.
    """
    deduped: list[int] = []
    seen_set: set[int] = set()
    for pid in seen_ids:
        if pid not in seen_set:
            seen_set.add(pid)
            deduped.append(pid)

    trimmed = deduped[-MAX_SEEN_IDS:]
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(
        json.dumps({"seen_ids": trimmed}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
