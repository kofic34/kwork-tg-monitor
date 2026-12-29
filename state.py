"""
Хранилище состояния монитора (data/seen_ids.json):
- seen_ids: ID уже отправленных проектов с биржи
- seen_inbox_mids: MID уже отправленных входящих личных сообщений
- inbox_initialized: была ли уже первичная синхронизация входящих
- paused: поставлена ли на паузу рассылка заказов с биржи (/stop -> True, /start -> False)
- last_update_id: последний обработанный update_id Telegram Bot API
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from config import MAX_SEEN_IDS, STATE_FILE


@dataclass
class BotState:
    seen_ids: list[int] = field(default_factory=list)
    seen_inbox_mids: list[int] = field(default_factory=list)
    inbox_initialized: bool = False
    paused: bool = False
    last_update_id: int = 0
    is_first_run: bool = False


def _dedupe_tail(ids: list[int], limit: int) -> list[int]:
    deduped: list[int] = []
    seen: set[int] = set()
    for x in ids:
        xi = int(x)
        if xi not in seen:
            seen.add(xi)
            deduped.append(xi)
    return deduped[-limit:]


def load_state(path: str = STATE_FILE) -> BotState:
    file_path = Path(path)
    if not file_path.exists():
        return BotState(is_first_run=True)

    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        seen_ids = [int(x) for x in data.get("seen_ids", [])]
        seen_inbox = [int(x) for x in data.get("seen_inbox_mids", [])]
        return BotState(
            seen_ids=seen_ids,
            seen_inbox_mids=seen_inbox,
            inbox_initialized=bool(data.get("inbox_initialized", False)),
            paused=bool(data.get("paused", False)),
            last_update_id=int(data.get("last_update_id", 0)),
            is_first_run=len(seen_ids) == 0,
        )
    except (json.JSONDecodeError, ValueError, TypeError):
        return BotState(is_first_run=True)


def save_state(state: BotState, path: str = STATE_FILE) -> None:
    payload = {
        "seen_ids": _dedupe_tail(state.seen_ids, MAX_SEEN_IDS),
        "seen_inbox_mids": _dedupe_tail(state.seen_inbox_mids, MAX_SEEN_IDS),
        "inbox_initialized": state.inbox_initialized,
        "paused": state.paused,
        "last_update_id": state.last_update_id,
    }
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def merge_states(remote: BotState, local: BotState) -> BotState:
    """
    Объединяет удалённое и локальное состояние без потери ID или флага паузы.
    """
    return BotState(
        seen_ids=_dedupe_tail(remote.seen_ids + local.seen_ids, MAX_SEEN_IDS),
        seen_inbox_mids=_dedupe_tail(remote.seen_inbox_mids + local.seen_inbox_mids, MAX_SEEN_IDS),
        inbox_initialized=remote.inbox_initialized or local.inbox_initialized,
        paused=local.paused if local.last_update_id >= remote.last_update_id else remote.paused,
        last_update_id=max(remote.last_update_id, local.last_update_id),
        is_first_run=False,
    )


# Обратная совместимость со старыми вызовами
def load_seen_ids(path: str = STATE_FILE) -> tuple[list[int], bool]:
    st = load_state(path)
    return st.seen_ids, st.is_first_run


def save_seen_ids(seen_ids: list[int], path: str = STATE_FILE) -> None:
    st = load_state(path)
    st.seen_ids = seen_ids
    save_state(st, path)
