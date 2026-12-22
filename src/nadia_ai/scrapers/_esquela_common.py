"""Shared parsing helpers for regional newspaper esquela scrapers.

Used by `dnavarra` (Diario de Navarra) and `altoaragon` (Diario del Alto Aragón).
Both publish the classic Spanish death notice, so the same two facts are read the
same way:

* the death line — "falleció en Pamplona el día 20 de diciembre de 2026 a los 91
  años de edad" (or "Falleció el día 13 de diciembre de 2026, en Huesca, a los 85
  años") → place, date, age;
* the bereaved-family block — "Sus hijas, Idoia y Miguel; hermanos, ..." or
  "Sus apenados: Esposa, doña María Pilar Rodríguez Blanco; hijos, ..." →
  relatives, deterministically (regex, no LLM), like `scrapers.heraldo`.

Pure functions only — no network — so they are unit-testable on saved HTML.

Relatives: only FULL names (first name + surname, `is_valid_person_name`) are
returned, because bare given names ("hijos, Sandra, Pili, Santi") are not
searchable. Relatives marked as deceased — "(†)" / "(+)" — are never returned.
"""

from __future__ import annotations

import html as _html
import re
from datetime import UTC, datetime

from nadia_ai.scrapers.heraldo import (
    _BLOCK_END_RE,
    _PRIMARY_RELATIONS,
    _RELATION_LABEL_RE,
    _is_collective,
)
from nadia_ai.utils.names import (
    _strip_accents,
    clean_name_list,
    is_valid_person_name,
    strip_honorific,
)

MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}

_DATE_RE = re.compile(
    r"(\d{1,2})\s+de\s+([a-záéíóú]+)\s+de(?:l)?\s+(\d{4})", re.IGNORECASE
)
_FALLECIO_RE = re.compile(r"falleci[óo]", re.IGNORECASE)
# Place after "en": capitalised, ends at a comma / "el día" / "a los" / full stop.
# Case-sensitive on purpose so "en el hospital" is not read as a place.
_PLACE_RE = re.compile(
    r"\ben\s+([A-ZÁÉÍÓÚÑ][\wÁÉÍÓÚÑáéíóúñü'.\- ]*?)"
    r"(?=\s*,|\s*[.—–]|\s*$|\s+(?i:el|día|a\s+los|a\s+la|habiendo|confortad[oa]|"
    r"despu[eé]s|tras|recibid[oa])\b)"
)
_AGE_RE = re.compile(r"a\s+los\s+(\d{1,3})\s+años", re.IGNORECASE)
# Anniversary / memorial notices describe a death from a past year; they are not
# new deaths, so scrapers drop them.
_ANNIVERSARY_RE = re.compile(
    r"aniversario|cabo\s+de\s+a[ñn]o|recordatorio|en\s+memoria\s+de", re.IGNORECASE
)

# Family block start when there is no "Sus apenados:" lead-in (Diario de Navarra
# begins directly: "Sus hijas, ...", "Su esposa, ...").
_FAMILY_START_RE = re.compile(
    r"(?i)\bsus?\s+(?:esposo|esposa|viud[oa]|hij[oa]s?|hermanos?|hermanas?|"
    r"madre|padres?|nietos?|nietas?)\b\s*[,:]"
)
_APENADOS_START_RE = re.compile(r"(?i)\bsus?\s+(?:apenad|afligid|desconsolad)\w*\s*:?\s*")
# Sentences that follow the family list. Extends heraldo's sentinel set with the
# phrasing these papers use ("Agradecerán la asistencia…", "Participan a sus
# amistades…", "Los funerales…", "Comunican que…").
_FAMILY_END_RE = re.compile(
    r"(?i)\b(?:agradec\w+|participan|comunican|ruegan|los\s+funerales|el\s+funeral|"
    r"los\s+funerales|las\s+exequias|el\s+responso|la\s+conducci[óo]n|"
    r"la\s+familia\s+(?:recibe|agradece)|velatorio|tanatorio|la\s+incineraci[óo]n|"
    r"la\s+inhumaci[óo]n)\b"
)
_DECEASED_MARK_RE = re.compile(r"\(\s*(?:†|✝|\+|q\.?\s?e\.?\s?p\.?\s?d\.?)\s*\)|†|✝", re.IGNORECASE)
# Religious / institutional "names" that are not individual relatives.
_RELIGIOUS_FIRST = {"sor", "hna", "hno", "fray", "padre", "madre", "p", "rvdo", "rdo"}
# Collective references that name no individual ("demás familiares", "comunidad
# de Misioneras…"). heraldo's `_is_collective` only knows "familia" (singular).
_COLLECTIVE_WORD_RE = re.compile(
    r"\b(?:familiar\w*|parient\w+|amistad\w*|amig\w+|allegad\w+|vecin\w+|"
    r"comunidad|residentes|congregaci\w+|cofrad\w+|hermandad|personas)\b"
)
# Common given-name components. A 2-3 token candidate made ONLY of these is a
# compound first name ("Miguel Ángel", "Rosa María", "Mari Carmen") that the
# paper printed without a surname, not "first name + surname".
_GIVEN_NAMES = frozenset("""
maria mari m jose josé juan luis pilar ana rosa carmen jesus miguel angel andres
alvaro antonio francisco manuel javier carlos pedro pablo david daniel fernando
ramon santiago vicente jorge alberto eduardo ignacio enrique rafael sergio
roberto victor oscar raul ruben ivan diego adrian alejandro marta laura lucia
paula sara elena isabel teresa cristina dolores concepcion mercedes antonia
josefa francisca amparo manuela angeles angelines rocio beatriz silvia sonia
susana patricia irene nuria montserrat natividad esther eva inmaculada pili
charo marga maribel mamen puy juana gloria olga lourdes mar marisa asuncion loli
conchi paloma yolanda gema nieves concha rosario fermina
""".split())  # noqa: SIM905


def html_to_text(fragment: str) -> str:
    """HTML fragment → single-spaced plain text (block tags become spaces)."""
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", fragment)
    s = re.sub(r"(?i)</p>|<br\s*/?>|</div>|</h\d>|</li>", " ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def is_anniversary(text: str) -> bool:
    """True for aniversario / cabo de año / recordatorio notices (not new deaths)."""
    return bool(_ANNIVERSARY_RE.search(text or ""))


def parse_date_es(day: str, month: str, year: str) -> datetime | None:
    m = MONTHS.get(month.lower())
    if not m:
        return None
    try:
        return datetime(int(year), m, int(day), tzinfo=UTC)
    except ValueError:
        return None


def parse_long_date(text: str) -> datetime | None:
    """First "13 de diciembre de 2026" in `text` as a UTC datetime."""
    m = _DATE_RE.search(text or "")
    return parse_date_es(*m.groups()) if m else None


def parse_death_line(text: str) -> dict | None:
    """Read "falleció en X el día D de M de Y a los N años".

    Returns {"place", "dod", "age"} (each may be None) or None when the text has
    no "falleció" at all (institutional notices, funeral-mass invitations)."""
    m = _FALLECIO_RE.search(text or "")
    if not m:
        return None
    window = text[m.end(): m.end() + 220]
    dm = _DATE_RE.search(window)
    dod = parse_date_es(*dm.groups()) if dm else None
    pm = _PLACE_RE.search(window)
    place = pm.group(1).strip(" .,") if pm else None
    am = _AGE_RE.search(window)
    age = int(am.group(1)) if am else None
    return {"place": place, "dod": dod, "age": age}


def family_block(text: str) -> str:
    """The bereaved-family list of an esquela ('' when there is none)."""
    if not text:
        return ""
    m = _APENADOS_START_RE.search(text)
    if m:
        start = m.end()
    else:
        fm = _FALLECIO_RE.search(text)
        m = _FAMILY_START_RE.search(text, fm.end() if fm else 0)
        if not m:
            return ""
        start = m.start()
    block = text[start:]
    for end_re in (_FAMILY_END_RE, _BLOCK_END_RE):
        e = end_re.search(block)
        if e:
            block = block[: e.start()]
    return block.strip()


def _is_bare_given_names(cand: str) -> bool:
    tokens = [_strip_accents(t).strip(".").lower() for t in cand.split()]
    return 0 < len(tokens) <= 3 and all(t in _GIVEN_NAMES for t in tokens)


def _candidate_ok(cand: str) -> bool:
    first = cand.split(" ", 1)[0].strip(".").lower() if cand else ""
    if first in _RELIGIOUS_FIRST:
        return False
    if _COLLECTIVE_WORD_RE.search(_strip_accents(cand).lower()):
        return False
    if _is_bare_given_names(cand):
        return False
    return is_valid_person_name(cand) and not _is_collective(cand)


def parse_relatives(text: str) -> list[str]:
    """Full-name living relatives from an esquela's family block.

    Spouse/children come first, then everyone else, de-duplicated. Anyone marked
    deceased — "(†)", "(+)" — is skipped, as are religious titles ("Sor Julia")
    and collective references ("demás familia")."""
    block = family_block(text)
    if not block:
        return []
    primary: list[str] = []
    secondary: list[str] = []
    for segment in block.split(";"):
        segment = segment.strip()
        if not segment:
            continue
        relation = ""
        lm = _RELATION_LABEL_RE.match(segment)
        if lm:
            relation = lm.group(1).lower()
            segment = segment[lm.end():]
        bucket = primary if relation in _PRIMARY_RELATIONS else secondary
        for cand in re.split(r"\s*,\s*|\s+[ye]\s+", segment):
            if _DECEASED_MARK_RE.search(cand):
                continue
            cand = re.sub(r"\([^)]*\)", " ", cand)  # "(Hija de la Caridad)"
            cand = strip_honorific(re.sub(r"\s+", " ", cand).strip(" .;,:"))
            if _candidate_ok(cand):
                bucket.append(cand)
    return clean_name_list(primary + secondary)
