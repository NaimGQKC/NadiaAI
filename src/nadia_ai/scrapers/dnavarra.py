"""Scraper for Diario de Navarra esquelas — the Pamplona newspaper obituaries.

Navarra is a province the other obituary sources barely reach. Like Heraldo,
a Diario de Navarra esquela is the classic death notice that NAMES THE FAMILY:

    "Don Cesáreo Zubiri Zabalza falleció en Pamplona el día 18 de diciembre de
     2026 a los 94 años de edad. D. E. P. Su esposa, Alejandra Enedina Sola
     Amatriáin; hijos, Raquel y Eugenio, ...; nietos, ..."

Source layout (server-rendered, no JS, robots.txt allows /esquelas):

* listing  ``/esquelas`` (page 1) and ``/esquelas/<n>`` — ~21 cards per page, newest
  first, each card = publication date, name, town, link. ~13 notices/day.
* detail   ``/esquelas/<name>-<town>-<id>.html`` — the esquela text sits between
  ``<!-- DN-ESQ-INI -->`` and ``<!-- DN-ESQ-END -->``: death place, death date,
  age and the family list.

The listing also carries anniversary masses ("PRIMER ANIVERSARIO") and
institutional notices (a bar association's memorial mass); both are dropped —
only notices with a "falleció …" line and no anniversary wording become records.
Relatives are read deterministically (see `_esquela_common`); only living,
full-name relatives are kept (the paper mostly prints bare first names, so the
spouse is the usual yield).
"""

import hashlib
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
    parse_long_date,
    parse_relatives,
)
from nadia_ai.utils.names import is_valid_person_name, strip_honorific

logger = logging.getLogger("nadia_ai.scrapers.dnavarra")

BASE = "https://www.diariodenavarra.es"
LISTING = f"{BASE}/esquelas"
MAX_PAGES = 60          # ~21 cards/page, ~13 notices/day → 60 pages ≈ 90+ days
MAX_DETAILS = 250       # politeness cap per run (≈ the newest 3 weeks)
REQUEST_DELAY_S = 0.4
PROVINCIA = "Navarra"

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "NadiaAI/1.0 (real-estate lead pipeline; polite scraper)",
    "Accept": "text/html",
    "Accept-Language": "es-ES,es;q=0.9",
})

_CARD_SPLIT_RE = re.compile(r'<div class="c-obituary__card">')
_CARD_DATE_RE = re.compile(r'c-obituary__card__date">\s*([^<]+?)\s*<')
_CARD_NAME_RE = re.compile(r'c-obituary__card__name">\s*([^<]+?)\s*<')
_CARD_LOC_RE = re.compile(r'c-obituary__card__loc">\s*([^<]*?)\s*<')
_CARD_HREF_RE = re.compile(r'href="(/esquelas/[a-z0-9][a-z0-9\-]*-\d+\.html)"')
_ESQ_BLOCK_RE = re.compile(r"<!--\s*DN-ESQ-INI\s*-->(.*?)<!--\s*DN-ESQ-END\s*-->", re.DOTALL)


def parse_listing(html: str) -> list[dict]:
    """Cards of one listing page → [{path, name, town, published}]."""
    cards = []
    for chunk in _CARD_SPLIT_RE.split(html)[1:]:
        href = _CARD_HREF_RE.search(chunk)
        name = _CARD_NAME_RE.search(chunk)
        if not (href and name):
            continue
        date_m = _CARD_DATE_RE.search(chunk)
        loc_m = _CARD_LOC_RE.search(chunk)
        cards.append({
            "path": href.group(1),
            "name": re.sub(r"\s+", " ", name.group(1)).strip(),
            "town": loc_m.group(1).strip() if loc_m else "",
            "published": parse_long_date(date_m.group(1)) if date_m else None,
        })
    return cards


def parse_detail(html: str) -> dict | None:
    """Esquela page → {place, dod, age, relatives, text}; None if it is not a
    fresh death notice (no esquela block, no "falleció", or an anniversary)."""
    m = _ESQ_BLOCK_RE.search(html)
    if not m:
        return None
    text = html_to_text(m.group(1))
    if is_anniversary(text):
        return None
    death = parse_death_line(text)
    if not death:
        return None
    return {**death, "relatives": parse_relatives(text), "text": text}


def _town_to_localidad(town: str) -> str | None:
    """Card town "Pamplona" / "Pamplona - Castellón" → the first town."""
    # "Pamplona - Castellón" (spaced) or "Aizoain-pamplona" (hyphen before a
    # lowercase slug part); "Urroz-Villa" style proper hyphenated names stay whole.
    first = re.split(r"\s+[-–]\s+|-(?=[a-zñáéíóú])", town.strip(), maxsplit=1)[0].strip()
    return first or None


def _get(url: str) -> str | None:
    try:
        resp = SESSION.get(url, timeout=30)
    except requests.RequestException as e:
        logger.warning("Diario de Navarra fetch failed for %s: %s", url, e)
        return None
    if resp.status_code != 200:
        logger.warning("Diario de Navarra %s → HTTP %s", url, resp.status_code)
        return None
    return resp.text


def scrape_dnavarra(
    since: datetime | None = None, max_details: int = MAX_DETAILS
) -> list[EdictRecord]:
    """Scrape Diario de Navarra esquelas published since `since` (default 90 d).

    Walks the listing newest-first until a page is entirely older than `since`,
    then fetches up to `max_details` detail pages (newest first)."""
    if since is None:
        since = datetime.now(UTC) - timedelta(days=90)

    cards: list[dict] = []
    seen_paths: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        url = LISTING if page == 1 else f"{LISTING}/{page}"
        html = _get(url)
        if html is None:
            break
        page_cards = parse_listing(html)
        if not page_cards:
            break
        fresh = [c for c in page_cards if c["path"] not in seen_paths]
        for c in fresh:
            seen_paths.add(c["path"])
        cards.extend(fresh)
        dated = [c["published"] for c in page_cards if c["published"]]
        if dated and max(dated) < since:
            break
        if not fresh:
            break
        time.sleep(REQUEST_DELAY_S)

    records: list[EdictRecord] = []
    seen_people: set[tuple[str, str]] = set()
    fetched = 0
    for card in cards:
        if card["published"] and card["published"] < since:
            continue
        name = strip_honorific(card["name"])
        if not is_valid_person_name(name):
            continue  # institutional notice ("Colegio de Abogados de Pamplona")
        if fetched >= max_details:
            logger.info("Diario de Navarra: detail cap (%d) reached", max_details)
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
        # The same person is sometimes listed twice (one card per town).
        key = (re.sub(r"\W+", "", name.lower()), dod.strftime("%Y-%m-%d") if dod else "")
        if key in seen_people:
            continue
        seen_people.add(key)

        slug = card["path"].rsplit("/", 1)[-1].removesuffix(".html")
        records.append(EdictRecord(
            source="dnavarra",
            source_id=hashlib.md5(slug.encode("utf-8")).hexdigest()[:12],
            edict_type="esquela_prensa",
            published_at=card["published"] or dod,
            source_url=BASE + card["path"],
            causante=name,
            localidad=_town_to_localidad(card["town"]) or parsed["place"],
            provincia=PROVINCIA,
            lugar_fallecimiento=parsed["place"],
            fecha_fallecimiento=dod.strftime("%Y-%m-%d") if dod else None,
            heir_names=parsed["relatives"],
        ))

    logger.info("Diario de Navarra esquelas: %d records", len(records))
    return records
