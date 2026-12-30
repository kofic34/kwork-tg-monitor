"""
Хранилище состояния монитора (data/seen_ids.json):
- seen_ids: ID уже отправленных обычных проектов с биржи
- seen_vip_ids: ID уже отправленных VIP-проектов от знакомых клиентов из лички
- seen_inbox_mids: MID уже отправленных входящих личных сообщений
- known_contacts: ники всех пользователей, с которыми открыта переписка в /inbox
- banned_words: стоп-слова/фразы (по заголовку и описанию), заданные через /ban_word
- banned_users: заблокированные заказчики (ники), заданные через /ban_user
- inbox_initialized: была ли первичная синхронизация входящих
- paused: поставлена ли на паузу основная рассылка заказов (/stop -> True, /start -> False)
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
    seen_vip_ids: list[int] = field(default_factory=list)
    seen_inbox_mids: list[int] = field(default_factory=list)
    seen_email_uids: list[int] = field(default_factory=list)
    known_contacts: list[str] = field(default_factory=list)
    banned_words: list[str] = field(default_factory=list)
    banned_users: list[str] = field(default_factory=list)
    inbox_initialized: bool = False
    email_initialized: bool = False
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


def _dedupe_strings(items: list[str], limit: int = 5000, strip_at: bool = False) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in items:
        clean = str(raw).strip().lower()
        if strip_at:
            clean = clean.lstrip("@")
        if clean and clean not in seen:
            seen.add(clean)
            deduped.append(clean)
    return deduped[-limit:]


def load_state(path: str = STATE_FILE) -> BotState:
    file_path = Path(path)
    if not file_path.exists():
        return BotState(is_first_run=True)

    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        seen_ids = [int(x) for x in data.get("seen_ids", [])]
        seen_vip_ids = [int(x) for x in data.get("seen_vip_ids", [])]
        seen_inbox = [int(x) for x in data.get("seen_inbox_mids", [])]
        seen_email = [int(x) for x in data.get("seen_email_uids", [])]
        known_contacts = _dedupe_strings(data.get("known_contacts", []), strip_at=True)
        banned_words = _dedupe_strings(data.get("banned_words", []), limit=500)
        banned_users = _dedupe_strings(data.get("banned_users", []), limit=500, strip_at=True)
        return BotState(
            seen_ids=seen_ids,
            seen_vip_ids=seen_vip_ids,
            seen_inbox_mids=seen_inbox,
            seen_email_uids=seen_email,
            known_contacts=known_contacts,
            banned_words=banned_words,
            banned_users=banned_users,
            inbox_initialized=bool(data.get("inbox_initialized", False)),
            email_initialized=bool(data.get("email_initialized", False)),
            paused=bool(data.get("paused", False)),
            last_update_id=int(data.get("last_update_id", 0)),
            is_first_run=len(seen_ids) == 0,
        )
    except (json.JSONDecodeError, ValueError, TypeError):
        return BotState(is_first_run=True)


def save_state(state: BotState, path: str = STATE_FILE) -> None:
    payload = {
        "seen_ids": _dedupe_tail(state.seen_ids, MAX_SEEN_IDS),
        "seen_vip_ids": _dedupe_tail(state.seen_vip_ids, MAX_SEEN_IDS),
        "seen_inbox_mids": _dedupe_tail(state.seen_inbox_mids, MAX_SEEN_IDS),
        "seen_email_uids": _dedupe_tail(state.seen_email_uids, MAX_SEEN_IDS),
        "known_contacts": _dedupe_strings(state.known_contacts, strip_at=True),
        "banned_words": _dedupe_strings(state.banned_words, limit=500),
        "banned_users": _dedupe_strings(state.banned_users, limit=500, strip_at=True),
        "inbox_initialized": state.inbox_initialized,
        "email_initialized": state.email_initialized,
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
    Объединяет удалённое и локальное состояние без потери ID, контактов, ЧС или паузы.
    Для командных полей (paused, banned_words, banned_users) побеждает более свежий last_update_id,
    чтобы удаление через /unban_* не откатывалось назад.
    """
    local_newer = local.last_update_id >= remote.last_update_id
    return BotState(
        seen_ids=_dedupe_tail(remote.seen_ids + local.seen_ids, MAX_SEEN_IDS),
        seen_vip_ids=_dedupe_tail(remote.seen_vip_ids + local.seen_vip_ids, MAX_SEEN_IDS),
        seen_inbox_mids=_dedupe_tail(remote.seen_inbox_mids + local.seen_inbox_mids, MAX_SEEN_IDS),
        seen_email_uids=_dedupe_tail(remote.seen_email_uids + local.seen_email_uids, MAX_SEEN_IDS),
        known_contacts=_dedupe_strings(remote.known_contacts + local.known_contacts, strip_at=True),
        banned_words=_dedupe_strings(local.banned_words if local_newer else remote.banned_words, limit=500),
        banned_users=_dedupe_strings(local.banned_users if local_newer else remote.banned_users, limit=500, strip_at=True),
        inbox_initialized=remote.inbox_initialized or local.inbox_initialized,
        email_initialized=remote.email_initialized or local.email_initialized,
        paused=local.paused if local_newer else remote.paused,
        last_update_id=max(remote.last_update_id, local.last_update_id),
        is_first_run=False,
    )


def load_seen_ids(path: str = STATE_FILE) -> tuple[list[int], bool]:
    st = load_state(path)
    return st.seen_ids, st.is_first_run


def save_seen_ids(seen_ids: list[int], path: str = STATE_FILE) -> None:
    st = load_state(path)
    st.seen_ids = seen_ids
    save_state(st, path)
