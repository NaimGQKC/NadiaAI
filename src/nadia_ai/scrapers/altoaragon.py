"""Scraper for Diario del Alto Aragón esquelas — the Huesca newspaper obituaries.

Complements Heraldo for the province of Huesca (small towns of the Alto Aragón
that Heraldo's mixed listing misses). Each esquela names the family:

    "Falleció en Huesca, el día 13 de diciembre de 2026, a los 74 años de edad …
     Sus apenados: Esposa, doña María Pilar Rodríguez Blanco; hijos, Sandra, Pili,
     Santi y Belén; hijos políticos, Ramón Lecina, Carlos Cuenca, …"

Source layout (server-rendered, robots.txt allows /esquelas):

* listing  ``/esquelas/`` and ``/esquelas/<n>/`` for n = 2…5 (~20 notices per
  page, ~1.7 notices/day; page 6+ is a 404, so ≈ 65 days of history).
* detail   ``/noticias/esquelas/YYYY/MM/DD/<slug>-<id>.html`` — the publication date
  is in the URL; the text is in the article paragraphs (and JSON-LD articleBody).

Relatives come from the "Sus apenados:" block via `_esquela_common` (living,
full-name relatives only; "(†)" relatives dropped).
"""

import hashlib
import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta

import requests

from nadia_ai.models import EdictRecord
from nadia_ai.scrapers._esquela_common import (
    html_to_text,
    is_anniversary,
    parse_death_line,
    parse_relatives,
)
from nadia_ai.utils.names import is_valid_person_name, strip_honorific

logger = logging.getLogger("nadia_ai.scrapers.altoaragon")

BASE = "https://www.diariodelaltoaragon.es"
LISTING = f"{BASE}/esquelas/"
MAX_PAGES = 6           # the site serves pages 1-5; 6+ is a 404
MAX_DETAILS = 150
REQUEST_DELAY_S = 0.4
PROVINCIA = "Huesca"

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "NadiaAI/1.0 (real-estate lead pipeline; polite scraper)",
    "Accept": "text/html",
    "Accept-Language": "es-ES,es;q=0.9",
})

_DETAIL_RE = re.compile(
    r'href="(/noticias/esquelas/(\d{4})/(\d{2})/(\d{2})/([a-z0-9\-]+-\d+)\.html)"'
)
_TITLE_RE = re.compile(r"<title>\s*(.*?)\s*</title>", re.IGNORECASE | re.DOTALL)
_PARAGRAPH_RE = re.compile(r'<p class="c-paragraph">(.*?)</p>', re.DOTALL)
_ARTICLE_BODY_RE = re.compile(r'"articleBody"\s*:\s*"((?:[^"\\]|\\.)*)"')


def parse_listing(html: str) -> list[dict]:
    """Listing page → [{path, slug, published}] (deduped, page order kept)."""
    out, seen = [], set()
    for path, y, m, d, slug in _DETAIL_RE.findall(html):
        if path in seen:
            continue
        seen.add(path)
        out.append({
            "path": path,
            "slug": slug,
            "published": datetime(int(y), int(m), int(d), tzinfo=UTC),
        })
    return out


def _body_text(html: str) -> str:
    """Esquela text: the article paragraphs, else the JSON-LD articleBody."""
    paras = _PARAGRAPH_RE.findall(html)
    if paras:
        return html_to_text(" ".join(paras))
    m = _ARTICLE_BODY_RE.search(html)
    if m:
        try:
            return html_to_text(json.loads(f'"{m.group(1)}"', strict=False))
        except ValueError:
            return html_to_text(m.group(1))
    return ""


def parse_detail(html: str) -> dict | None:
    """Esquela page → {name, place, dod, age, relatives, text}; None when it is
    not a fresh death notice (anniversary, no "falleció", unreadable title)."""
    tm = _TITLE_RE.search(html)
    name = strip_honorific(html_to_text(tm.group(1))) if tm else ""
    if not is_valid_person_name(name):
        return None
    text = _body_text(html)
    if not text or is_anniversary(text):
        return None
    death = parse_death_line(text)
    if not death:
        return None
    return {"name": name, **death, "relatives": parse_relatives(text), "text": text}


def _get(url: str) -> str | None:
    try:
        resp = SESSION.get(url, timeout=30)
    except requests.RequestException as e:
        logger.warning("Diario del Alto Aragón fetch failed for %s: %s", url, e)
        return None
    if resp.status_code != 200:
        return None
    return resp.text


def scrape_altoaragon(
    since: datetime | None = None, max_details: int = MAX_DETAILS
) -> list[EdictRecord]:
    """Scrape Diario del Alto Aragón esquelas published since `since` (90 d)."""
    if since is None:
        since = datetime.now(UTC) - timedelta(days=90)

    cards: list[dict] = []
    seen: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        html = _get(LISTING if page == 1 else f"{LISTING}{page}/")
        if html is None:
            break
        page_cards = [c for c in parse_listing(html) if c["path"] not in seen]
        if not page_cards:
            break
        seen.update(c["path"] for c in page_cards)
        cards.extend(page_cards)
        if max(c["published"] for c in page_cards) < since:
            break
        time.sleep(REQUEST_DELAY_S)

    records: list[EdictRecord] = []
    seen_people: set[tuple[str, str]] = set()
    fetched = 0
    for card in cards:
        if card["published"] < since:
            continue
        if fetched >= max_details:
            logger.info("Diario del Alto Aragón: detail cap (%d) reached", max_details)
            break
        html = _get(BASE + card["path"])
        fetched += 1
        time.sleep(REQUEST_DELAY_S)
        if html is None:
            continue
        parsed = parse_detail(html)
        if not parsed:
            continue
        dod = parsed["dod"]
        if dod and dod < since:
            continue
        key = (re.sub(r"\W+", "", parsed["name"].lower()),
               dod.strftime("%Y-%m-%d") if dod else "")
        if key in seen_people:
            continue
        seen_people.add(key)

        records.append(EdictRecord(
            source="altoaragon",
            source_id=hashlib.md5(card["slug"].encode("utf-8")).hexdigest()[:12],
            edict_type="esquela_prensa",
            published_at=card["published"],
            source_url=BASE + card["path"],
            causante=parsed["name"],
            localidad=parsed["place"],
            provincia=PROVINCIA,
            lugar_fallecimiento=parsed["place"],
            fecha_fallecimiento=dod.strftime("%Y-%m-%d") if dod else None,
            heir_names=parsed["relatives"],
        ))

    logger.info("Diario del Alto Aragón esquelas: %d records", len(records))
    return records
