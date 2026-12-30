"""
Парсер биржи проектов kwork.ru/projects.
Извлекает проекты из встроенного JSON window.stateData и фильтрует по рубрикам/цене.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from config import (
    ALLOWED_CATEGORIES,
    ALLOWED_CATEGORY_IDS,
    EXCLUDED_CATEGORY_IDS,
    MAX_PROJECT_AGE_HOURS,
    MIN_HIRING_PERCENT,
    PAGES_TO_CHECK,
    PRICE_FROM,
    PRICE_TO,
    USE_FAVORITE_RUBRICS,
    USER_AGENT,
)

MSK_TZ = timezone(timedelta(hours=3))

logger = logging.getLogger(__name__)

PROJECTS_URL = "https://kwork.ru/projects"
STATE_DATA_RE = re.compile(
    r"window\.stateData\s*=\s*(\{.*?\});\s*(?:</script>|window\.)",
    re.DOTALL,
)


@dataclass
class KworkProject:
    id: int
    title: str
    url: str
    category_id: int
    category_name: str
    price_limit: int
    possible_price_limit: int | None
    description: str
    buyer_username: str
    buyer_avatar: str | None
    wants_count: int
    hired_percent: int
    offers_count: int
    time_left: str
    date_create: str
    date_active: str
    files: list[str]


def _parse_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(float(str(value).replace(" ", "").replace("\u00a0", "")))
    except (ValueError, TypeError):
        return default


def _build_category_map(state_data: dict[str, Any]) -> dict[int, str]:
    result = dict(ALLOWED_CATEGORIES)
    categories = state_data.get("categories") or {}
    if isinstance(categories, dict):
        for cid, cat in categories.items():
            cid_int = _parse_int(cid)
            if cid_int and cat.get("name"):
                result[cid_int] = cat["name"]
            for sub in cat.get("cats") or []:
                sc_id = _parse_int(sub.get("CATID"))
                if sc_id and sub.get("name"):
                    result[sc_id] = sub["name"]
    return result


def _extract_state_data(page_html: str) -> dict[str, Any] | None:
    match = STATE_DATA_RE.search(page_html)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        logger.warning("Не удалось разобрать JSON stateData: %s", exc)
        return None


def _build_session() -> requests.Session:
    session = requests.Session()
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://kwork.ru/",
    }
    kwork_cookie = os.environ.get("KWORK_COOKIE", "").strip()
    if kwork_cookie:
        headers["Cookie"] = kwork_cookie
    session.headers.update(headers)
    return session


def _fetch_page_html(
    session: requests.Session,
    page_num: int,
    retries: int = 3,
    force_all: bool = False,
) -> str:
    if USE_FAVORITE_RUBRICS and not force_all:
        # Вкладка «♥ Любимые» авторизованного аккаунта (https://kwork.ru/projects)
        url = PROJECTS_URL if page_num == 1 else f"{PROJECTS_URL}?page={page_num}"
    else:
        # Вкладка «Все» (?c=all)
        url = f"{PROJECTS_URL}?c=all" if page_num == 1 else f"{PROJECTS_URL}?c=all&page={page_num}"
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, timeout=25)
            resp.raise_for_status()
            return resp.text
        except requests.RequestException as exc:
            last_exc = exc
            logger.warning(
                "Ошибка загрузки %s (попытка %d/%d): %s",
                url,
                attempt,
                retries,
                exc,
            )
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Не удалось загрузить {url}: {last_exc}")


def _parse_want(raw: dict[str, Any], cat_map: dict[int, str]) -> KworkProject:
    project_id = _parse_int(raw.get("id"))
    cat_id = _parse_int(raw.get("category_id"))
    price_limit = _parse_int(raw.get("priceLimit"))
    possible_raw = raw.get("possiblePriceLimit")
    possible_price = _parse_int(possible_raw) if possible_raw else None
    if possible_price and possible_price <= price_limit:
        possible_price = None

    user = raw.get("user") or {}
    user_data = user.get("data") or {}
    avatar_srcset = user.get("profilePictureSrcSet") or ""
    avatar_url = avatar_srcset.split(" ")[0] if avatar_srcset else None

    files = []
    for f in raw.get("files") or []:
        if isinstance(f, dict) and f.get("fname"):
            files.append(str(f["fname"]))

    return KworkProject(
        id=project_id,
        title=html_lib.unescape(str(raw.get("name") or "")).strip(),
        url=f"https://kwork.ru/projects/{project_id}",
        category_id=cat_id,
        category_name=cat_map.get(cat_id, f"Рубрика #{cat_id}"),
        price_limit=price_limit,
        possible_price_limit=possible_price,
        description=html_lib.unescape(str(raw.get("description") or "")).strip(),
        buyer_username=str(user.get("username") or "Покупатель"),
        buyer_avatar=avatar_url,
        wants_count=_parse_int(user_data.get("wants_count")),
        hired_percent=_parse_int(user_data.get("wants_hired_percent")),
        offers_count=_parse_int(raw.get("kwork_count")),
        time_left=str(raw.get("timeLeft") or ""),
        date_create=str(raw.get("date_create") or ""),
        date_active=str(raw.get("date_active") or ""),
        files=files,
    )


def _is_too_old(date_create: str) -> bool:
    if MAX_PROJECT_AGE_HOURS is None or not date_create:
        return False
    try:
        created = datetime.strptime(date_create.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=MSK_TZ)
        age = datetime.now(MSK_TZ) - created
        return age > timedelta(hours=MAX_PROJECT_AGE_HOURS)
    except ValueError:
        return False


def matches_filters(project: KworkProject) -> bool:
    if project.category_id in EXCLUDED_CATEGORY_IDS:
        return False
    if not USE_FAVORITE_RUBRICS and ALLOWED_CATEGORY_IDS and project.category_id not in ALLOWED_CATEGORY_IDS:
        return False
    if PRICE_FROM is not None and project.price_limit < PRICE_FROM:
        return False
    if PRICE_TO is not None and project.price_limit > PRICE_TO:
        return False
    if MIN_HIRING_PERCENT is not None and project.hired_percent < MIN_HIRING_PERCENT:
        return False
    if _is_too_old(project.date_create):
        return False
    return True


def fetch_matching_projects(pages: int = PAGES_TO_CHECK) -> list[KworkProject]:
    """
    Загружает первые `pages` страниц биржи и возвращает проекты,
    подходящие под заданные фильтры (от новых к старым).
    """
    session = _build_session()
    seen_in_run: set[int] = set()
    matched: list[KworkProject] = []
    cat_map: dict[int, str] = dict(ALLOWED_CATEGORIES)

    for page_num in range(1, pages + 1):
        logger.info("Загружаю страницу биржи %d/%d...", page_num, pages)
        page_html = _fetch_page_html(session, page_num)
        state_data = _extract_state_data(page_html)
        if not state_data:
            logger.warning("Страница %d не содержит window.stateData", page_num)
            continue

        if page_num == 1:
            cat_map = _build_category_map(state_data)

        wants = (state_data.get("wantsListData") or {}).get("wants") or []
        logger.info("Страница %d: найдено %d проектов всего", page_num, len(wants))

        for raw in wants:
            project = _parse_want(raw, cat_map)
            if not project.id or project.id in seen_in_run:
                continue
            seen_in_run.add(project.id)
            if matches_filters(project):
                matched.append(project)

        if page_num < pages:
            time.sleep(0.8)

    logger.info("После фильтрации по рубрикам/цене подходит: %d проектов", len(matched))
    return matched


def fetch_all_projects(pages: int = PAGES_TO_CHECK) -> list[KworkProject]:
    """
    Загружает первые `pages` страниц ОБЩЕЙ биржи (?c=all) без фильтрации по рубрикам/цене.
    Используется для VIP-радара (поиска новых заказов от клиентов из открытой лички).
    """
    session = _build_session()
    seen_in_run: set[int] = set()
    all_projects: list[KworkProject] = []
    cat_map: dict[int, str] = dict(ALLOWED_CATEGORIES)

    for page_num in range(1, pages + 1):
        page_html = _fetch_page_html(session, page_num, force_all=True)
        state_data = _extract_state_data(page_html)
        if not state_data:
            continue

        if page_num == 1:
            cat_map = _build_category_map(state_data)

        wants = (state_data.get("wantsListData") or {}).get("wants") or []
        for raw in wants:
            project = _parse_want(raw, cat_map)
            if not project.id or project.id in seen_in_run:
                continue
            seen_in_run.add(project.id)
            all_projects.append(project)

        if page_num < pages:
            time.sleep(0.5)

    return all_projects
