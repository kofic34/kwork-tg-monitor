"""
Скриншотер карточек проектов Kwork через Playwright + умная нарезка длинных карточек.
Снимает реальную карточку `.want-card` со страницы проекта (со статистикой покупателя:
«Размещено проектов на бирже» и «Нанято: X%»), убирает cookie-баннер, подсвечивает цену,
и если карточка высокая — аккуратно режет её на 2+ скриншота по пустым строкам.
"""

from __future__ import annotations

import html as html_lib
import io
import logging
import os
from typing import Iterable

from PIL import Image
from playwright.sync_api import Browser, BrowserContext, Playwright, sync_playwright

from config import (
    DEVICE_SCALE_FACTOR,
    HIGHLIGHT_PRICE,
    MAX_SLICE_CSS_HEIGHT,
    USER_AGENT,
    VIEWPORT_HEIGHT,
    VIEWPORT_WIDTH,
)
from kwork_parser import KworkProject

logger = logging.getLogger(__name__)


def _format_rub(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " ₽"


def _row_is_clean_cut(img: Image.Image, y: int) -> bool:
    """
    Проверяет, является ли горизонтальная строка y почти однотонной (пустой строкой между
    абзацами/строками текста), чтобы не разрезать буквы пополам.
    """
    width = img.width
    margin = max(16, int(width * 0.04))
    sample_xs = range(margin, width - margin, max(2, (width - 2 * margin) // 200))
    pixels = [img.getpixel((x, y)) for x in sample_xs]
    if not pixels:
        return True

    r0, g0, b0 = pixels[0][:3]
    for px in pixels[1:]:
        if abs(px[0] - r0) + abs(px[1] - g0) + abs(px[2] - b0) > 24:
            return False
    return True


def _find_best_cut_y(img: Image.Image, ideal_y: int, min_y: int) -> int:
    """
    Ищет ближайшую пустую горизонтальную строку выше ideal_y (в пределах окна),
    чтобы срез проходил строго между строками текста.
    """
    search_start = min(ideal_y, img.height - 1)
    search_end = max(min_y, ideal_y - int(220 * DEVICE_SCALE_FACTOR))

    for y in range(search_start, search_end, -2):
        if _row_is_clean_cut(img, y):
            return y

    # Если плотный блок без белых строк — ищем чуть ниже ideal_y
    search_down_end = min(img.height - 1, ideal_y + int(120 * DEVICE_SCALE_FACTOR))
    for y in range(search_start, search_down_end, 2):
        if _row_is_clean_cut(img, y):
            return y

    return ideal_y


def slice_tall_image(png_bytes: bytes) -> list[bytes]:
    """
    Если скриншот помещается в один экран — возвращает [png_bytes].
    Если карточка высокая — нарезает на 2 (или более) аккуратных PNG по пустым строкам.
    """
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    max_slice_px = MAX_SLICE_CSS_HEIGHT * DEVICE_SCALE_FACTOR

    # Если перебор небольшой (до 15%), не делим ради маленького хвоста
    if img.height <= int(max_slice_px * 1.15):
        return [png_bytes]

    cuts: list[int] = [0]
    y = 0
    min_chunk_px = int(280 * DEVICE_SCALE_FACTOR)

    while y + int(max_slice_px * 1.15) < img.height:
        ideal_cut = y + max_slice_px
        cut_y = _find_best_cut_y(img, ideal_cut, y + min_chunk_px)
        if cut_y <= y + 50:
            cut_y = ideal_cut
        cuts.append(cut_y)
        y = cut_y

    cuts.append(img.height)

    # Сливаем слишком маленький последний хвостик с предпоследним слайсом
    if len(cuts) > 2 and (cuts[-1] - cuts[-2]) < int(180 * DEVICE_SCALE_FACTOR):
        cuts.pop(-2)

    slices: list[bytes] = []
    pad = int(12 * DEVICE_SCALE_FACTOR)

    for idx in range(len(cuts) - 1):
        top = cuts[idx]
        bottom = cuts[idx + 1]
        crop = img.crop((0, top, img.width, bottom))

        # Добавляем аккуратные белые поля сверху/снизу на месте разреза
        top_pad = pad if idx > 0 else 0
        bottom_pad = pad if idx < len(cuts) - 2 else 0
        if top_pad or bottom_pad:
            canvas = Image.new("RGB", (crop.width, crop.height + top_pad + bottom_pad), (255, 255, 255))
            canvas.paste(crop, (0, top_pad))
            crop = canvas

        buf = io.BytesIO()
        crop.save(buf, format="PNG", optimize=True)
        slices.append(buf.getvalue())

    return slices


def _render_fallback_html(project: KworkProject) -> str:
    """
    Резервный рендер карточки в стиле Kwork (если страница проекта не успела отрендериться).
    Гарантирует наличие цены, описания, количества проектов и % найма заказчика.
    """
    title_esc = html_lib.escape(project.title)
    cat_esc = html_lib.escape(project.category_name)
    desc_esc = html_lib.escape(project.description).replace("\n", "<br>")
    buyer_esc = html_lib.escape(project.buyer_username)
    price_str = _format_rub(project.price_limit)
    possible_html = (
        f'<div class="possible">Допустимый: до {_format_rub(project.possible_price_limit)}</div>'
        if project.possible_price_limit
        else ""
    )
    files_html = ""
    if project.files:
        items = "".join(f"<li>📎 {html_lib.escape(fn)}</li>" for fn in project.files)
        files_html = f'<ul class="files">{items}</ul>'

    avatar_html = (
        f'<img class="avatar" src="{html_lib.escape(project.buyer_avatar)}" alt="">'
        if project.buyer_avatar
        else '<div class="avatar placeholder">👤</div>'
    )

    hired_cls = "hired-high" if project.hired_percent >= 50 else ("hired-mid" if project.hired_percent >= 20 else "hired-low")

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 20px;
    background: #f5f6f8;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
    color: #1f2328;
  }}
  .card {{
    width: 830px;
    background: #ffffff;
    border: 1px solid #e2e6ec;
    border-radius: 10px;
    padding: 24px 28px;
    box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
  }}
  .header {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 20px;
    margin-bottom: 14px;
  }}
  .title {{
    font-size: 21px;
    font-weight: 700;
    color: #17a34a;
    line-height: 1.3;
    margin: 0 0 8px 0;
  }}
  .cat {{
    display: inline-block;
    font-size: 13px;
    color: #4b5563;
    background: #f1f5f9;
    padding: 3px 10px;
    border-radius: 6px;
  }}
  .price-box {{
    flex-shrink: 0;
    text-align: right;
    background: #ecfdf3;
    border: 2px solid #22c55e;
    border-radius: 10px;
    padding: 10px 14px;
  }}
  .price-main {{
    font-size: 14px;
    color: #15803d;
    font-weight: 600;
  }}
  .price-val {{
    font-size: 23px;
    font-weight: 800;
    color: #15803d;
    display: block;
    margin-top: 2px;
  }}
  .possible {{
    font-size: 12px;
    color: #6b7280;
    margin-top: 4px;
  }}
  .desc {{
    font-size: 15px;
    line-height: 1.55;
    color: #24292f;
    margin: 14px 0 18px 0;
    word-break: break-word;
  }}
  .files {{
    list-style: none;
    padding: 0;
    margin: 0 0 16px 0;
    font-size: 13px;
    color: #2563eb;
  }}
  .files li {{ margin-bottom: 4px; }}
  .buyer {{
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 14px 16px;
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 8px;
    margin-bottom: 14px;
  }}
  .avatar {{
    width: 56px;
    height: 56px;
    border-radius: 50%;
    object-fit: cover;
    flex-shrink: 0;
  }}
  .avatar.placeholder {{
    display: flex;
    align-items: center;
    justify-content: center;
    background: #e2e8f0;
    font-size: 26px;
  }}
  .buyer-line {{
    font-size: 14px;
    line-height: 1.55;
    color: #334155;
  }}
  .buyer-name {{
    font-weight: 700;
    color: #1d4ed8;
  }}
  .stat-strong {{
    font-weight: 700;
    color: #0f172a;
  }}
  .hired-high {{ color: #15803d; font-weight: 800; }}
  .hired-mid {{ color: #b45309; font-weight: 800; }}
  .hired-low {{ color: #b91c1c; font-weight: 800; }}
  .footer {{
    display: flex;
    justify-content: space-between;
    font-size: 13px;
    color: #64748b;
    padding-top: 8px;
    border-top: 1px solid #f1f5f9;
  }}
</style>
</head>
<body>
  <div class="card" id="fallback-card">
    <div class="header">
      <div>
        <h1 class="title">{title_esc}</h1>
        <span class="cat">{cat_esc}</span>
      </div>
      <div class="price-box">
        <span class="price-main">Желаемый бюджет</span>
        <span class="price-val">до {price_str}</span>
        {possible_html}
      </div>
    </div>
    <div class="desc">{desc_esc}</div>
    {files_html}
    <div class="buyer">
      {avatar_html}
      <div>
        <div class="buyer-line">Покупатель: <span class="buyer-name">{buyer_esc}</span></div>
        <div class="buyer-line">Размещено проектов на бирже: <span class="stat-strong">{project.wants_count}</span></div>
        <div class="buyer-line">Нанято: <span class="{hired_cls}">{project.hired_percent}%</span></div>
      </div>
    </div>
    <div class="footer">
      <span>Осталось: {html_lib.escape(project.time_left or '—')}</span>
      <span>Предложений: {project.offers_count}</span>
    </div>
  </div>
</body>
</html>"""


class KworkScreenshotter:
    """
    Контекстный менеджер: открывает один экземпляр Chromium на весь цикл проверки.
    """

    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    def __enter__(self) -> KworkScreenshotter:
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._context = self._browser.new_context(
            viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
            device_scale_factor=DEVICE_SCALE_FACTOR,
            locale="ru-RU",
            user_agent=USER_AGENT,
        )
        kwork_cookie = os.environ.get("KWORK_COOKIE", "").strip()
        if kwork_cookie:
            cookies = []
            for part in kwork_cookie.split(";"):
                if "=" in part:
                    name, val = part.strip().split("=", 1)
                    if name:
                        cookies.append({
                            "name": name.strip(),
                            "value": val.strip(),
                            "domain": ".kwork.ru",
                            "path": "/",
                        })
            if cookies:
                self._context.add_cookies(cookies)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._context:
            self._context.close()
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def _capture_live_card(self, project: KworkProject) -> bytes | None:
        assert self._context is not None
        page = self._context.new_page()
        try:
            page.goto(project.url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector(".want-card", state="visible", timeout=15000)
            # Даём Vue дорендерить статистику покупателя и аватар
            page.wait_for_timeout(1500)

            # Убираем cookie-баннер, всплывашки и подсвечиваем цену + блок статистики
            page.evaluate(
                """(highlightPrice) => {
                    // Скрываем cookie-баннеры и фиксированные плашки, перекрывающие низ карточки
                    const hideSelectors = [
                        '[class*="cookie"]',
                        '[id*="cookie"]',
                        '.js-cookie-agreement',
                        '.cookie-banner',
                        '.fixed-bottom',
                        '.mobile-app-banner',
                    ];
                    for (const sel of hideSelectors) {
                        document.querySelectorAll(sel).forEach(el => {
                            el.style.setProperty('display', 'none', 'important');
                        });
                    }
                    // Скрываем любые fixed-элементы внизу экрана (часто это баннер cookie)
                    document.querySelectorAll('div, section').forEach(el => {
                        const style = window.getComputedStyle(el);
                        if (style.position === 'fixed') {
                            const txt = (el.innerText || '').toLowerCase();
                            if (txt.includes('cookie') || txt.includes('окей') || txt.includes('принять')) {
                                el.style.setProperty('display', 'none', 'important');
                            }
                        }
                    });

                    const card = document.querySelector('.want-card');
                    if (card) {
                        card.style.background = '#ffffff';
                        card.style.borderRadius = '8px';
                        card.style.padding = '22px 24px';

                        // Подсвечиваем блок цены, чтобы сразу бросалась в глаза
                        if (highlightPrice) {
                            const priceEl = card.querySelector(
                                '.wants-card__price, .want-card__price, .wants-card__header-right-block, [class*="price"]'
                            );
                            if (priceEl) {
                                priceEl.style.background = '#ecfdf3';
                                priceEl.style.border = '2px solid #22c55e';
                                priceEl.style.borderRadius = '8px';
                                priceEl.style.padding = '8px 12px';
                            }
                        }

                        // Слегка выделяем блок статистики покупателя (проекты + % найма)
                        const statEl = card.querySelector('.want-payer-statistic');
                        if (statEl) {
                            statEl.style.background = '#f8fafc';
                            statEl.style.border = '1px solid #e2e8f0';
                            statEl.style.borderRadius = '8px';
                            statEl.style.padding = '10px 12px';
                            statEl.style.marginTop = '12px';
                        }
                    }
                }""",
                HIGHLIGHT_PRICE,
            )

            # Ждём прогрузки изображений внутри карточки
            page.evaluate(
                """async () => {
                    const imgs = Array.from(document.querySelectorAll('.want-card img'));
                    await Promise.all(imgs.map(img => {
                        if (img.complete) return Promise.resolve();
                        return new Promise(res => {
                            img.addEventListener('load', res, { once: true });
                            img.addEventListener('error', res, { once: true });
                            setTimeout(res, 2500);
                        });
                    }));
                }"""
            )

            card = page.locator(".want-card").first
            card.scroll_into_view_if_needed()
            return card.screenshot(type="png")
        except Exception as exc:
            logger.warning(
                "Не удалось снять живой скриншот %s (%s), использую резервный рендер",
                project.url,
                exc,
            )
            return None
        finally:
            page.close()

    def _capture_fallback_card(self, project: KworkProject) -> bytes:
        assert self._context is not None
        page = self._context.new_page()
        try:
            page.set_content(_render_fallback_html(project), wait_until="load", timeout=15000)
            page.wait_for_timeout(400)
            return page.locator("#fallback-card").screenshot(type="png")
        finally:
            page.close()

    def capture_project(self, project: KworkProject) -> list[bytes]:
        """
        Делает скриншот проекта и при необходимости режет его на 2+ частей.
        """
        raw_png = self._capture_live_card(project)
        if not raw_png:
            raw_png = self._capture_fallback_card(project)
        return slice_tall_image(raw_png)


def save_debug_slices(slices: Iterable[bytes], prefix: str) -> list[str]:
    paths: list[str] = []
    for idx, data in enumerate(slices, start=1):
        out = f"{prefix}_part{idx}.png"
        with open(out, "wb") as fh:
            fh.write(data)
        paths.append(out)
    return paths
