"""
Веб-приложение: анализ выдачи Avito по одной ссылке, таблица результатов в сессии.
"""

from __future__ import annotations

import csv
import io
import os
import re
import secrets
from collections import Counter
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, Response, redirect, render_template, request, session, url_for

# --- Константы ---

TOP_TITLE_LINES = 5
REQUEST_TIMEOUT = 25
BASE_AVITO = "https://www.avito.ru"

MSG_429 = (
    "Avito временно ограничил запросы. Попробуйте позже или уменьшите объем анализа."
)

SESSION_TABLE_ROWS = "avito_table_rows"
SESSION_LAST_URL = "last_listing_url"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
}

# slug в URL -> подпись для колонки «Город» (обратная карта от известных городов)
CITY_SLUGS: dict[str, str] = {
    "москва": "moskva",
    "санкт-петербург": "sankt-peterburg",
    "спб": "sankt-peterburg",
    "питер": "sankt-peterburg",
    "новосибирск": "novosibirsk",
    "екатеринбург": "ekaterinburg",
    "нижний новгород": "nizhniy_novgorod",
    "казань": "kazan",
    "челябинск": "chelyabinsk",
    "омск": "omsk",
    "самара": "samara",
    "ростов-на-дону": "rostov-na-donu",
    "уфа": "ufa",
    "красноярск": "krasnoyarsk",
    "воронеж": "voronezh",
    "пермь": "perm",
    "волгоград": "volgograd",
    "краснодар": "krasnodar",
    "саратов": "saratov",
    "тюмень": "tyumen",
    "тольятти": "tolyatti",
    "ижевск": "izhevsk",
    "барнаул": "barnaul",
    "ульяновск": "ulyanovsk",
    "иркутск": "irkutsk",
    "хабаровск": "khabarovsk",
    "ярославль": "yaroslavl",
    "владивосток": "vladivostok",
    "махачкала": "makhachkala",
    "томск": "tomsk",
    "оренбург": "orenburg",
    "кемерово": "kemerovo",
    "новокузнецк": "novokuznetsk",
    "рязань": "ryazan",
    "астрахань": "astrakhan",
    "пенза": "penza",
    "липецк": "lipetsk",
    "киров": "kirov",
    "чебоксары": "cheboksary",
    "калининград": "kaliningrad",
    "тула": "tula",
    "курск": "kursk",
    "сочи": "sochi",
    "ставрополь": "stavropol",
    "улан-удэ": "ulan-ude",
    "магнитогорск": "magnitogorsk",
}

SLUG_TO_LABEL: dict[str, str] = {}
for _ru, _slug in CITY_SLUGS.items():
    if _slug not in SLUG_TO_LABEL:
        SLUG_TO_LABEL[_slug] = _ru.title()

_PATH_FIRST_SKIP = frozenset(
    {
        "all",
        "rossiya",
        "item",
        "brands",
        "profile",
        "favorites",
        "payment",
        "legal",
        "support",
        "add",
        "search",
    }
)


class AvitoRateLimited(Exception):
    """HTTP 429 от Avito."""


def _is_429_response(resp: requests.Response | None) -> bool:
    if resp is None:
        return False
    return getattr(resp, "status_code", None) == 429


def _request_error_user_message(exc: BaseException) -> str | None:
    resp = getattr(exc, "response", None)
    if _is_429_response(resp):
        return MSG_429
    low = str(exc).lower()
    if "429" in low and ("too many requests" in low or "many requests" in low):
        return MSG_429
    return None


def parse_int_from_text(text: str) -> int | None:
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").replace(" ", "")
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def is_blocked_or_error_page(soup: BeautifulSoup) -> bool:
    t = soup.get_text(" ", strip=True)
    return "проблема с IP" in t


def extract_total_count_from_soup(soup: BeautifulSoup) -> int | None:
    selectors = [
        '[data-marker="page-title/count"]',
        '[data-marker="catalog-serp/results_count"]',
        "span[data-marker='page-title/count']",
    ]
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            n = parse_int_from_text(el.get_text(" ", strip=True))
            if n is not None:
                return n

    h1 = soup.find("h1")
    if h1:
        n = parse_int_from_text(h1.get_text(" ", strip=True))
        if n is not None:
            return n

    title = soup.find("title")
    if title and title.string:
        n = parse_int_from_text(title.string)
        if n is not None:
            return n

    body_text = soup.get_text(" ", strip=True)
    patterns = [
        r"Найдено\s+([\d\s\u00a0]+)\s+объявлен",
        r"([\d\s\u00a0]+)\s+объявлени[яйь]",
    ]
    for pat in patterns:
        m = re.search(pat, body_text, re.IGNORECASE)
        if m:
            n = parse_int_from_text(m.group(1))
            if n is not None:
                return n
    return None


def normalize_item_url(href: str | None) -> str:
    if not href:
        return ""
    full = urljoin(BASE_AVITO + "/", href)
    p = urlparse(full)
    return f"{p.scheme}://{p.netloc}{p.path}"


def normalize_title_key(title: str) -> str:
    return " ".join((title or "").split()).lower()


def _card_is_promoted(node: BeautifulSoup) -> bool:
    """
    Платное продвижение: иконка с классом вида …vas-icon_type-promoted… (как в вёрстке Avito).
    """
    for el in node.find_all(class_=True):
        for c in el.get("class") or []:
            if "vas-icon_type-promoted" in (c or "").lower():
                return True
    return False


def top_titles_lines_from_items(items: list[dict[str, Any]], limit: int = TOP_TITLE_LINES) -> list[str]:
    """
    Топ заголовков по всем карточкам первой страницы; каждая строка: «Заголовок — количество».
    """
    counts: Counter[str] = Counter()
    for it in items:
        raw = (it.get("title") or "").strip()
        if not raw:
            continue
        key = normalize_title_key(raw)
        if not key:
            continue
        counts[key] += 1
    if not counts:
        return []
    ordered = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    lines: list[str] = []
    for norm_key, cnt in ordered[:limit]:
        display = ""
        for it in items:
            t = (it.get("title") or "").strip()
            if t and normalize_title_key(t) == norm_key:
                display = " ".join(t.split())
                break
        if not display:
            display = norm_key
        lines.append(f"{display} — {cnt}")
    return lines


def extract_title_and_link(item: BeautifulSoup) -> tuple[str, str]:
    title = ""
    link = ""
    a = item.select_one('a[data-marker="item-title"]')
    if not a:
        a = item.select_one('h3[itemprop="name"] a')
    if not a:
        a = item.select_one('a[itemprop="url"]')
    if a:
        link = normalize_item_url(a.get("href"))
        title = a.get_text(" ", strip=True)
    if not title:
        h3 = item.select_one('h3[itemprop="name"]')
        if h3:
            title = h3.get_text(" ", strip=True)
    return title, link


def parse_all_item_cards(soup: BeautifulSoup) -> list[dict[str, Any]]:
    """
    Все карточки объявлений на странице (без схлопывания дублей по URL —
    считаем каждую найденную карточку в HTML).
    """
    items: list[dict[str, Any]] = []
    seen_html_id: set[str] = set()
    for node in soup.select('[data-marker="item"]'):
        hid = (node.get("id") or "").strip()
        if hid:
            if hid in seen_html_id:
                continue
            seen_html_id.add(hid)
        title, link = extract_title_and_link(node)
        items.append(
            {
                "title": title,
                "url": link,
                "promoted": _card_is_promoted(node),
            }
        )
    return items


def legacy_top_titles_to_lines(raw: str) -> list[str]:
    """Разбор старого поля top_titles: «Название (N)» через пробел или с новой строки."""
    raw = (raw or "").replace("\r\n", "\n").strip()
    if not raw:
        return []
    lines: list[str] = []
    for m in re.finditer(r"([^\n(]+?)\s*\((\d+)\)", raw):
        title = m.group(1).strip()
        cnt = m.group(2).strip()
        if title and cnt:
            lines.append(f"{title} — {cnt}")
    return lines[:TOP_TITLE_LINES]


def _strip_seller_status_fragment(status: str) -> str:
    if not status:
        return status
    parts = [p.strip() for p in status.split(";") if p.strip()]
    parts = [p for p in parts if "продавц" not in p.lower()]
    if not parts:
        return "ОК"
    return "; ".join(parts)


def normalize_session_row(r: Any) -> dict[str, Any]:
    """Приводит строку из сессии к актуальной схеме (после обновления кода)."""
    if not isinstance(r, dict):
        return {
            "city": "—",
            "query": "—",
            "total_ads": None,
            "promoted_count": 0,
            "top_titles_lines": [],
            "source_url": "",
            "status": "",
        }
    out: dict[str, Any] = dict(r)
    out.pop("unique_sellers", None)
    out.setdefault("promoted_count", 0)

    lines = out.get("top_titles_lines")
    if not (isinstance(lines, list) and lines):
        legacy = out.get("top_titles")
        if legacy:
            parsed = legacy_top_titles_to_lines(str(legacy))
            if parsed:
                out["top_titles_lines"] = parsed
            else:
                out["top_titles_lines"] = []
        else:
            out["top_titles_lines"] = []

    st = out.get("status") or ""
    if "продавц" in st.lower():
        out["status"] = _strip_seller_status_fragment(st)

    return out


def normalize_session_rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [normalize_session_row(r) for r in rows]


def fetch_soup(url: str) -> BeautifulSoup:
    r = requests.get(url, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
    if _is_429_response(r):
        raise AvitoRateLimited()
    try:
        r.raise_for_status()
    except requests.HTTPError as e:
        if _is_429_response(e.response):
            raise AvitoRateLimited() from e
        raise
    r.encoding = r.apparent_encoding or "utf-8"
    return BeautifulSoup(r.text, "html.parser")


def normalize_avito_url(raw: str) -> str:
    u = (raw or "").strip()
    if not u:
        return ""
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    p = urlparse(u)
    host = (p.netloc or "").lower()
    if "avito.ru" not in host:
        return ""
    if host == "avito.ru":
        host = "www.avito.ru"
    return urlunparse(("https", host, p.path or "/", "", p.query, ""))


def validate_listing_url(raw: str) -> str | None:
    if not (raw or "").strip():
        return "Введите ссылку на выдачу Avito."
    n = normalize_avito_url(raw)
    if not n:
        return "Ссылка должна вести на сайт Avito (домен avito.ru)."
    p = urlparse(n)
    path = (p.path or "").strip("/")
    if not path:
        return "Нужна ссылка на страницу выдачи или категории, а не на главную."
    return None


def first_path_segment_slug(path: str) -> str | None:
    parts = [x for x in path.strip("/").split("/") if x]
    if not parts:
        return None
    seg = parts[0].lower()
    if seg in _PATH_FIRST_SKIP:
        return None
    if re.match(r"^[a-z0-9_-]+$", seg):
        return seg
    return None


def extract_query_from_parsed(parsed) -> str:
    qs = parse_qs(parsed.query)
    for key in ("q", "query", "s"):
        if key in qs and qs[key] and qs[key][0]:
            return unquote_plus(qs[key][0]).strip()
    return ""


def extract_city_from_page(soup: BeautifulSoup) -> str:
    for sel in (
        '[data-marker="search-filters/location"]',
        '[data-marker="breadcrumb-link"]',
        "span[itemprop='name']",
    ):
        el = soup.select_one(sel)
        if el:
            t = el.get_text(" ", strip=True)
            if t and 2 < len(t) < 120:
                return t
    return ""


def analyze_listing_url(raw_url: str) -> dict[str, Any]:
    """Одна загрузка первой страницы по переданной ссылке."""
    err = validate_listing_url(raw_url)
    canonical = normalize_avito_url(raw_url)
    row: dict[str, Any] = {
        "city": "—",
        "query": "—",
        "total_ads": None,
        "promoted_count": 0,
        "top_titles_lines": [],
        "source_url": canonical or (raw_url or "").strip(),
        "status": "",
    }

    if err:
        row["status"] = err
        return row

    parsed = urlparse(canonical)
    slug = first_path_segment_slug(parsed.path or "")
    if slug:
        row["city"] = SLUG_TO_LABEL.get(slug, slug.replace("_", " ").replace("-", " ").title())

    q = extract_query_from_parsed(parsed)
    if q:
        row["query"] = q

    try:
        soup = fetch_soup(canonical)
    except AvitoRateLimited:
        row["status"] = MSG_429
        return row
    except requests.RequestException as e:
        friendly = _request_error_user_message(e)
        row["status"] = friendly or f"Ошибка загрузки: {e!s}"
        return row
    except Exception as e:
        row["status"] = f"Ошибка: {e!s}"
        return row

    if is_blocked_or_error_page(soup):
        row["status"] = "Страница недоступна (ограничение доступа или блокировка)."
        return row

    hint = extract_city_from_page(soup)
    if row["city"] == "—" and hint:
        row["city"] = hint

    if row["query"] == "—":
        og = soup.find("meta", property="og:title")
        if og and og.get("content"):
            row["query"] = (og["content"] or "")[:200]

    total = extract_total_count_from_soup(soup)
    row["total_ads"] = total

    items = parse_all_item_cards(soup)
    row["promoted_count"] = sum(1 for it in items if it.get("promoted"))
    row["top_titles_lines"] = top_titles_lines_from_items(items, TOP_TITLE_LINES)

    parts_status: list[str] = []
    if total is None:
        parts_status.append("общее число объявлений не найдено")
    if not items:
        parts_status.append("карточки на странице не найдены")

    if parts_status:
        row["status"] = "ОК; " + "; ".join(parts_status)
    else:
        row["status"] = "ОК"

    return row


def results_to_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    rows = normalize_session_rows(list(rows))
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(
        [
            "Город",
            "Запрос",
            "Общее количество объявлений",
            "Продвинутые объявления",
            "Топ заголовки",
            "Исходная ссылка",
            "Статус / ошибка",
        ]
    )
    for r in rows:
        ta = "" if r.get("total_ads") is None else str(r["total_ads"])
        pc = str(r.get("promoted_count", 0))
        top_lines = r.get("top_titles_lines") or []
        top_cell = "\n".join(top_lines) if isinstance(top_lines, list) else (r.get("top_titles") or "")
        writer.writerow(
            [
                r.get("city", ""),
                r.get("query", ""),
                ta,
                pc,
                top_cell,
                r.get("source_url") or "",
                r.get("status") or "",
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


_APP_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(
    __name__,
    template_folder=os.path.join(_APP_DIR, "templates"),
    static_folder=os.path.join(_APP_DIR, "static"),
)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)


@app.route("/", methods=["GET", "POST"])
def index():
    global_error = ""
    listing_url = session.get(SESSION_LAST_URL, "")

    if request.method == "POST":
        action = request.form.get("action", "add")
        if action == "clear":
            session[SESSION_TABLE_ROWS] = []
            session.pop(SESSION_LAST_URL, None)
            listing_url = ""
            return redirect(url_for("index"))
        if action == "add":
            listing_url = request.form.get("listing_url", "")
            session[SESSION_LAST_URL] = listing_url
            row = analyze_listing_url(listing_url)
            tbl = list(session.get(SESSION_TABLE_ROWS) or [])
            tbl.append(row)
            session[SESSION_TABLE_ROWS] = tbl
            return redirect(url_for("index"))

    rows = normalize_session_rows(list(session.get(SESSION_TABLE_ROWS) or []))
    session[SESSION_TABLE_ROWS] = rows
    session.modified = True
    export_available = len(rows) > 0

    return render_template(
        "index.html",
        listing_url=listing_url,
        global_error=global_error,
        rows=rows,
        export_available=export_available,
    )


@app.route("/export.csv")
def export_csv():
    rows = normalize_session_rows(list(session.get(SESSION_TABLE_ROWS) or []))
    if not rows:
        return redirect(url_for("index"))
    payload = results_to_csv_bytes(rows)
    return Response(
        payload,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="avito_vydacha.csv"',
        },
    )


if __name__ == "__main__":
    os.chdir(_APP_DIR)
    _port = int(os.environ.get("PORT", "5001"))
    _host = os.environ.get("HOST", "0.0.0.0")
    print(f"Сервер запущен. Откройте в браузере: http://127.0.0.1:{_port}/")
    print("Оставьте это окно терминала открытым, пока работаете с сайтом.")
    app.run(host=_host, port=_port, debug=False, use_reloader=False)
