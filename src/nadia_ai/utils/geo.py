"""Spanish municipality → province → comunidad autónoma resolver.

Leads carry a raw place string (``localidad``: "Telde", "Las Palmas de Gran
Canaria", "Orotava (La)", "Madrid - Chopera", "Sabadell (Barcelona)" …) and the
dashboard / tenant territory filters need the **province** (52) or CCAA (19).

Data sources
------------
* ``geo_data.py`` — generated from the INE municipality dictionary (8 132
  municipalities, official bilingual names) by ``nadia_ai.scripts.build_geo_data``.
* ``_PLACE_ALIASES`` below — hand-curated entidades singulares, barrios, pedanías,
  Spanish/co-official name variants and typos observed in scraped data
  (several verified against Nominatim/OSM).

Matching is accent-, case-, hyphen- and apostrophe-insensitive. Municipality names
shared by several provinces (17 in INE data) only resolve with a province hint or
an explicit preferred reading.

CLI::

    python -m nadia_ai.utils.geo --coverage PATH        # report only, read-only
    python -m nadia_ai.utils.geo --fix-db PATH [--dry-run]   # re-normalise leads.region
"""

from __future__ import annotations

import argparse
import difflib
import re
import sqlite3
import sys
import unicodedata
from collections import Counter
from functools import lru_cache

# ── Provinces & CCAA ───────────────────────────────────────────────────────────
# INE province code → (canonical province name, CCAA)
PROVINCES: dict[str, tuple[str, str]] = {
    "01": ("Álava", "País Vasco"),
    "02": ("Albacete", "Castilla-La Mancha"),
    "03": ("Alicante", "Comunidad Valenciana"),
    "04": ("Almería", "Andalucía"),
    "05": ("Ávila", "Castilla y León"),
    "06": ("Badajoz", "Extremadura"),
    "07": ("Baleares", "Islas Baleares"),
    "08": ("Barcelona", "Cataluña"),
    "09": ("Burgos", "Castilla y León"),
    "10": ("Cáceres", "Extremadura"),
    "11": ("Cádiz", "Andalucía"),
    "12": ("Castellón", "Comunidad Valenciana"),
    "13": ("Ciudad Real", "Castilla-La Mancha"),
    "14": ("Córdoba", "Andalucía"),
    "15": ("A Coruña", "Galicia"),
    "16": ("Cuenca", "Castilla-La Mancha"),
    "17": ("Girona", "Cataluña"),
    "18": ("Granada", "Andalucía"),
    "19": ("Guadalajara", "Castilla-La Mancha"),
    "20": ("Gipuzkoa", "País Vasco"),
    "21": ("Huelva", "Andalucía"),
    "22": ("Huesca", "Aragón"),
    "23": ("Jaén", "Andalucía"),
    "24": ("León", "Castilla y León"),
    "25": ("Lleida", "Cataluña"),
    "26": ("La Rioja", "La Rioja"),
    "27": ("Lugo", "Galicia"),
    "28": ("Madrid", "Madrid"),
    "29": ("Málaga", "Andalucía"),
    "30": ("Murcia", "Murcia"),
    "31": ("Navarra", "Navarra"),
    "32": ("Ourense", "Galicia"),
    "33": ("Asturias", "Asturias"),
    "34": ("Palencia", "Castilla y León"),
    "35": ("Las Palmas", "Canarias"),
    "36": ("Pontevedra", "Galicia"),
    "37": ("Salamanca", "Castilla y León"),
    "38": ("Santa Cruz de Tenerife", "Canarias"),
    "39": ("Cantabria", "Cantabria"),
    "40": ("Segovia", "Castilla y León"),
    "41": ("Sevilla", "Andalucía"),
    "42": ("Soria", "Castilla y León"),
    "43": ("Tarragona", "Cataluña"),
    "44": ("Teruel", "Aragón"),
    "45": ("Toledo", "Castilla-La Mancha"),
    "46": ("Valencia", "Comunidad Valenciana"),
    "47": ("Valladolid", "Castilla y León"),
    "48": ("Bizkaia", "País Vasco"),
    "49": ("Zamora", "Castilla y León"),
    "50": ("Zaragoza", "Aragón"),
    "51": ("Ceuta", "Ceuta"),
    "52": ("Melilla", "Melilla"),
}

_PROVINCE_ALIASES: dict[str, tuple[str, ...]] = {
    "01": ("alava", "araba", "araba alava", "alava araba"),
    "03": ("alacant", "alicante alacant", "alacant alicante"),
    "07": ("illes balears", "balears", "balears illes", "islas baleares", "baleares",
           "mallorca", "menorca", "ibiza", "eivissa", "formentera", "isla de mallorca"),
    "12": ("castello", "castellon castello", "castello castellon", "castellon de la plana"),
    "15": ("la coruna", "coruna", "coruna a", "a coruna"),
    "17": ("gerona",),
    "20": ("guipuzcoa", "gipuzkoa guipuzcoa", "guipuzcoa gipuzkoa"),
    "25": ("lerida",),
    "26": ("rioja",),
    "31": ("nafarroa", "navarra nafarroa", "comunidad foral de navarra", "c foral de navarra"),
    "32": ("orense",),
    "33": ("principado de asturias", "asturias principado de"),
    "35": ("gran canaria", "lanzarote", "fuerteventura"),
    "38": ("tenerife", "la palma", "la gomera", "el hierro", "santa cruz tenerife",
           "sta cruz de tenerife", "s c tenerife", "santa cruz de tfe"),
    "39": ("santander",),  # province of Cantabria; also the capital municipality
    "46": ("valencia valencia",),
    "48": ("vizcaya", "bizkaia vizcaya", "vizcaya bizkaia"),
    "28": ("comunidad de madrid", "c de madrid"),
    "30": ("region de murcia",),
}

# CCAA names (as they may appear in raw data) → CCAA canonical name
_CCAA_NAMES = sorted({c for _, c in PROVINCES.values()})
_CCAA_ALIASES = {
    "andalucia": "Andalucía",
    "aragon": "Aragón",
    "canarias": "Canarias",
    "islas canarias": "Canarias",
    "castilla la mancha": "Castilla-La Mancha",
    "castilla y leon": "Castilla y León",
    "cataluna": "Cataluña",
    "catalunya": "Cataluña",
    "comunidad valenciana": "Comunidad Valenciana",
    "comunitat valenciana": "Comunidad Valenciana",
    "valenciana": "Comunidad Valenciana",
    "extremadura": "Extremadura",
    "galicia": "Galicia",
    "pais vasco": "País Vasco",
    "euskadi": "País Vasco",
    "euskal herria": "País Vasco",
    "islas baleares": "Islas Baleares",
}

_ARTICLES = ("el", "la", "los", "las", "l", "els", "les", "a", "o", "as", "os", "es", "sa", "ses")
_INVERTED_ART = re.compile(
    r"^(?P<base>.+?)\s*(?:,|\()\s*(?P<art>"
    + "|".join(a + "'?" if a == "l" else a for a in _ARTICLES)
    + r")\s*\)?\s*$",
    re.IGNORECASE,
)


# ── Normalisation ──────────────────────────────────────────────────────────────
def norm_key(s: str | None) -> str:
    """Accent-, case-, punctuation-insensitive key ("Orotava" == "OROTAVA")."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return s.strip()


def _uninvert(text: str) -> str:
    """"Vendrell, El" / "Orotava (La)" / "Seu d'Urgell, La" → "El Vendrell"."""
    m = _INVERTED_ART.match(text.strip())
    if not m:
        return text
    art = m.group("art")
    return f"{art}{'' if art.endswith(chr(39)) else ' '}{m.group('base')}"


def municipality_keys(name: str) -> set[str]:
    """Lookup keys for one INE municipality name (bilingual 'A/B' → both)."""
    keys: set[str] = set()
    parts = [p for p in re.split(r"\s*/\s*", name) if p]
    for part in [*parts, name]:
        k = norm_key(_uninvert(part))
        if k:
            keys.add(k)
    return keys


# ── Data loading ───────────────────────────────────────────────────────────────
# Municipality names that exist in several provinces: the reading to assume when no
# province hint is available (the biggest / by far the likeliest one).
_PREFERRED_AMBIGUOUS = {
    "mieres": "33", "torrent": "46", "cieza": "30", "sada": "15", "moya": "35",
    "castejon": "31", "cabanes": "12", "arroyomolinos": "28", "el molar": "28",
    "la zarza": "06", "villanueva de los infantes": "13", "el campillo": "21",
    "sobrado": "15", "villaescusa": "39", "rebollar": "10", "sancti spiritus": "37",
    "fonfria": "49",
}

# Hand-curated places that are not INE municipalities: entidades singulares,
# barrios/districts of big cities, pedanías, tourist urbanisations, Spanish /
# co-official variants and recurrent typos seen in scraped data.
# key = norm_key(name) → INE province code.
_PLACE_ALIASES_RAW: dict[str, str] = {
    # Marbella / Costa del Sol (Málaga)
    "san pedro de alcantara": "29", "san pedro alcantara": "29", "las lagunas de mijas": "29",
    "las lagunas": "29", "puerto banus": "29", "nueva andalucia": "29", "elviria": "29",
    "las chapas": "29", "torre del mar": "29", "la cala del moral": "29", "churriana": "29",
    "teatinos": "29", "campanillas": "29", "el palo": "29", "benalmadena costa": "29",
    "riviera del sol": "29", "calahonda": "29", "fuengirola costa": "29",
    # Madrid barrios / distritos (unambiguous ones only)
    "vallecas": "28", "puente de vallecas": "28", "villa de vallecas": "28",
    "carabanchel": "28", "chamartin": "28", "tetuan": "28", "chamberi": "28",
    "usera": "28", "hortaleza": "28", "vicalvaro": "28", "moratalaz": "28",
    "ciudad lineal": "28", "san blas": "28", "canillejas": "28", "barajas": "28",
    "fuencarral": "28", "moncloa": "28", "aravaca": "28", "arganzuela": "28",
    "villaverde": "28",
    # Barcelona districts
    "eixample": "08", "l eixample": "08", "gracia": "08", "sants": "08", "sant marti": "08",
    "horta guinardo": "08", "nou barris": "08", "les corts": "08",
    "ciutat vella": "08", "sant andreu": "08", "poblenou": "08", "barceloneta": "08",
    # València pedanías / districts
    "benimaclet": "46", "el cabanyal": "46", "cabanyal": "46", "patraix": "46",
    "campanar": "46", "russafa": "46", "ruzafa": "46", "malvarrosa": "46", "natzaret": "46",
    "el saler": "46", "pinedo": "46", "benicalap": "46",
    # Zaragoza barrios / pedanías
    "delicias": "50", "las fuentes": "50", "actur": "50", "torrero": "50", "casablanca": "50",
    "oliver": "50", "valdefierro": "50", "miralbueno": "50", "montecanal": "50",
    "movera": "50", "garrapinillos": "50", "juslibol": "50", "penaflor": "50",
    "villamayor": "50", "alfocea": "50", "monzalbarba": "50", "casetas": "50",
    "zaragoza capital": "50", "zaragoza ayer": "50", "arrabal": "50",
    "santa isabel": "50", "la almozara": "50", "almozara": "50", "el rabal": "50",
    # Sevilla barrios
    "triana": "41", "nervion": "41", "macarena": "41", "los remedios": "41", "bellavista": "41",
    # Spanish / Castilian variants of co-official names, and ordinary shortenings
    "donostia": "20", "san sebastian": "20", "donostia san sebastian": "20",
    "vitoria": "01", "gasteiz": "01", "vitoria gasteiz": "01", "estella": "31", "lizarra": "31",
    "pamplona": "31", "iruna": "31", "pamplona iruna": "31", "gernika": "48", "guernica": "48",
    "bilbao": "48", "amorebieta": "48", "lasarte": "20", "arrasate": "20", "mondragon": "20",
    "hondarribia": "20", "fuenterrabia": "20", "renteria": "20", "errenteria": "20",
    "san fernando": "11", "chiclana": "11", "puerto de santa maria": "11",
    "palma": "07", "palma de mallorca": "07", "mahon": "07", "ciutadella": "07",
    "sant antoni de portmany": "07", "santa eularia": "07", "sant josep": "07",
    "la laguna": "38", "san cristobal de la laguna": "38", "orotava": "38", "la orotava": "38",
    "puerto de la cruz": "38", "los realejos": "38", "adeje": "38", "arona": "38",
    "las palmas": "35", "las palmas de gran canaria": "35", "telde": "35", "maspalomas": "35",
    "playa del ingles": "35", "arrecife": "35", "puerto del rosario": "35",
    "cordoba": "14", "jerez": "11", "la linea": "11", "algeciras": "11",
    "santa coloma": "08", "hospitalet": "08", "l hospitalet": "08", "el prat": "08",
    "sant adria del besos": "08", "sant adria": "08", "sant cugat": "08",
    "vilanova i la geltru": "08",
    "mollet": "08", "rubi": "08", "sitges": "08",
    "sabaris baiona": "36", "sabaris": "36", "vigo": "36", "castro ribeiras de lea": "27",
    "castro de rei": "27", "a pontenova": "27", "pontenova": "27", "a fonsagrada": "27",
    "fonsagrada": "27", "ferrol": "15", "santiago de compostela": "15",
    "ribeira": "15", "ordes": "15", "o grove": "36", "grove": "36", "o porrino": "36",
    "porrino": "36", "cangas": "36", "cangas de morrazo": "36", "vilanova de arousa": "36",
    "vilanova de arosa": "36", "pinos puente": "18", "pedro munoz": "13", "los barrros": "06",
    "los barros": "06", "benidorm": "03", "elx": "03", "elche": "03", "alcoy": "03", "alcoi": "03",
    "castellon de la plana": "12", "castello de la plana": "12", "vila real": "12",
    "vall d uixo": "12", "la vall d uixo": "12", "l alcora": "12", "l arboc": "43",
    "el vendrell": "43", "la seu d urgell": "25", "seu d urgell": "25",
    "pilar de la horadada": "03", "san pedro del pinatar": "30",
    # Entidades / localidades seen in Defunciones & friends (verified on Nominatim/OSM)
    "san pedro del alcantara": "29", "elizondo": "31", "riancho": "39",
    "villegar de toranzo": "39", "veguellina de orbigo": "24", "carrizo de la ribera": "24",
    "el lugarico de cerdan": "50", "pola de siero": "33", "sotrondio": "33", "luarca": "33",
    "somahoz": "39", "maliano": "39", "la abadilla de cayon": "39", "sahagun de campos": "24",
    "trobajo del camino": "24", "zuares del paramo": "24", "villarcayo merindad cast vieja": "09",
    "heras": "39", "candas": "33", "ferreira de panton": "27", "alto de gomean o corgo": "27",
    "padron la oliva": "35",
    # halves of INE hyphenated bilingual Basque names ("Oyón-Oion", "Markina-Xemein" …)
    "oyon": "01", "oion": "01", "dulantzi": "01", "maeztu": "01", "etxano": "48",
    "markina": "48", "xemein": "48", "trapagaran": "48", "valle de trapaga": "48",
    "soraluze": "20", "placencia de las armas": "20", "gernika lumo": "48",
    # deliberately NOT mapped (several provinces, no way to tell): otazu, la asomada,
    # el tablero, la espina, la magdalena, alquerias
}


@lru_cache(maxsize=1)
def _data():
    from nadia_ai.utils import geo_data

    mun: dict[str, str] = geo_data.MUNICIPIOS
    amb: dict[str, tuple[str, ...]] = geo_data.AMBIGUOUS

    prov_alias: dict[str, str] = {}
    for code, (name, _ccaa) in PROVINCES.items():
        prov_alias[norm_key(name)] = code
    for code, names in _PROVINCE_ALIASES.items():
        for n in names:
            prov_alias[norm_key(n)] = code
    # single-province CCAA names resolve to their province
    for code, (_name, ccaa) in PROVINCES.items():
        if sum(1 for _, c in PROVINCES.values() if c == ccaa) == 1:
            prov_alias.setdefault(norm_key(ccaa), code)

    aliases = {norm_key(k): v for k, v in _PLACE_ALIASES_RAW.items()}

    # municipality names without their leading article ("Vendrell" → El Vendrell)
    stripped: dict[str, set[str]] = {}
    for key, code in mun.items():
        toks = key.split(" ", 1)
        if len(toks) == 2 and toks[0] in _ARTICLES:
            stripped.setdefault(toks[1], set()).add(code)
    stripped_unique = {
        k: next(iter(v)) for k, v in stripped.items()
        if len(v) == 1 and k not in mun and k not in amb
    }
    return prov_alias, aliases, mun, amb, stripped_unique


# ── Core lookup ────────────────────────────────────────────────────────────────
def _province_only(key: str) -> str | None:
    return _data()[0].get(key)


def _code_for_key(
    key: str, hint_code: str | None, *, allow_article_strip: bool = True
) -> str | None:
    prov_alias, aliases, mun, amb, stripped = _data()
    for table in (prov_alias, aliases, mun):
        if key in table:
            return table[key]
    if key in amb:
        if hint_code in amb[key]:
            return hint_code
        return _PREFERRED_AMBIGUOUS.get(key)
    if key in stripped:
        return stripped[key]
    if allow_article_strip:
        toks = key.split(" ", 1)
        if len(toks) == 2 and toks[0] in _ARTICLES:
            return _code_for_key(toks[1], hint_code, allow_article_strip=False)
    return None


@lru_cache(maxsize=8192)
def _fuzzy_code(key: str) -> str | None:
    """Typo-tolerant match for long names only (≥ 8 chars, similarity ≥ 0.92, one clear
    winner). Short names are never fuzzed: "Heras" would match "Hervás"."""
    if len(key) < 8:
        return None
    mun = _data()[2]
    pool = [p for p in mun if p[:1] == key[:1] and abs(len(p) - len(key)) <= 3]
    best = difflib.get_close_matches(key, pool, n=2, cutoff=0.92)
    if not best:
        return None
    if len(best) == 2 and mun[best[0]] != mun[best[1]]:
        r0 = difflib.SequenceMatcher(None, key, best[0]).ratio()
        r1 = difflib.SequenceMatcher(None, key, best[1]).ratio()
        if r0 - r1 < 0.03:
            return None
    return mun[best[0]]


_SEGMENT_SPLIT = re.compile(r"\s*[(),;:|]\s*|\s+[-–—]\s*|\s*[-–—]\s+")
_HYPHEN_SPLIT = re.compile(r"\s*[-–—]\s*")
_NOISE = re.compile(
    r"\b(?:capital|municipio|ayuntamiento|termino municipal|ciudad|provincia de|prov\.?)\b", re.I
)


def province_code(value: str | None) -> str | None:
    """INE province code if ``value`` names a province (or alias / island / uniprovincial
    CCAA); ``None`` otherwise."""
    return _province_only(norm_key(value)) if value else None


def resolve_code(place: str | None, hint: str | None = None, *, fuzzy: bool = True) -> str | None:
    """INE province code (CPRO) for a raw place string, or ``None`` if unresolvable."""
    if not place or not str(place).strip():
        return None
    hint_code = province_code(hint)
    text = _uninvert(str(place).strip())
    whole = norm_key(text)
    code = _code_for_key(whole, hint_code)
    if code:
        return code
    # "City (Province)", "City, Province", "Madrid - Chopera", "Alicante/Alacant", …
    segs = [s for s in _SEGMENT_SPLIT.split(text) if s and s.strip()]
    if "/" in text:
        segs += [s for s in text.split("/") if s.strip()]
    cleaned = [_uninvert(_NOISE.sub(" ", s)) for s in segs]
    keys = [k for k in (norm_key(s) for s in [*segs, *cleaned]) if k]
    # an explicitly stated province anywhere in the string wins
    for k in keys:
        pc = _province_only(k)
        if pc:
            return pc
    for k in keys:
        code = _code_for_key(k, hint_code)
        if code:
            return code
    # "Vigo-Calvario": last resort, the first hyphen-separated part is the town
    for part in _HYPHEN_SPLIT.split(text)[:1] if "-" in text else []:
        code = _code_for_key(norm_key(part), hint_code) if len(norm_key(part)) >= 4 else None
        if code:
            return code
    if fuzzy and not hint_code:  # with a hint the caller falls back to it anyway
        for k in dict.fromkeys([whole, *keys]):
            code = _fuzzy_code(k)
            if code:
                return code
    return None


def resolve_province(
    place: str | None, hint: str | None = None, *, fuzzy: bool = True
) -> str | None:
    """Canonical province name ("Las Palmas", "Santa Cruz de Tenerife", "A Coruña" …)
    for a municipality / barrio / "City (Province)" string, or ``None``."""
    code = resolve_code(place, hint, fuzzy=fuzzy)
    return PROVINCES[code][0] if code else None


def ccaa_for_province(province: str | None) -> str | None:
    code = province_code(province)
    return PROVINCES[code][1] if code else None


def resolve_ccaa(place: str | None, hint: str | None = None) -> str | None:
    """CCAA for a place; also accepts CCAA names themselves ("Aragón", "Cataluña")."""
    key = norm_key(place)
    if key in _CCAA_ALIASES:
        return _CCAA_ALIASES[key]
    code = resolve_code(place, hint)
    return PROVINCES[code][1] if code else None


def normalize_region(place: str | None, hint: str | None = None) -> str:
    """Province name for ``place`` (honouring a province ``hint``), else the original
    string stripped — never invents a value."""
    return resolve_province(place, hint) or (str(place).strip() if place else "")


# ── DB maintenance ─────────────────────────────────────────────────────────────
def region_for_lead_row(localidad: str | None, region: str | None) -> str:
    """New ``region`` for an existing lead row (``region_for_record`` semantics: a
    resolvable town wins, then a province already stored in ``region``, else the old
    value is kept)."""
    old = (region or "").strip()
    hint_code = province_code(old)
    hint = PROVINCES[hint_code][0] if hint_code else None
    prov = resolve_province(localidad, hint)
    if prov:
        return prov
    if hint:
        return hint
    prov = resolve_province(old, None)
    return prov or old


def fix_db(path: str, *, dry_run: bool = False) -> dict[str, int]:
    """Re-normalise ``leads.region`` in the SQLite file at ``path``. Idempotent
    (a second run changes nothing). Returns counters."""
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("SELECT id, localidad, region FROM leads").fetchall()
        updates = []
        for lead_id, loc, reg in rows:
            new = region_for_lead_row(loc, reg)
            if new != (reg or ""):
                updates.append((new, lead_id))
        if not dry_run and updates:
            with conn:
                conn.executemany("UPDATE leads SET region = ? WHERE id = ?", updates)
        return {"rows": len(rows), "changed": len(updates), "dry_run": int(dry_run)}
    finally:
        conn.close()


def coverage(path: str, top: int = 25) -> dict:
    """Read-only coverage report: distinct regions before/after, unresolved values."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT localidad, region FROM leads").fetchall()
    finally:
        conn.close()
    before = Counter((r or "") for _, r in rows)
    after: Counter[str] = Counter()
    unresolved: Counter[str] = Counter()
    for loc, reg in rows:
        new = region_for_lead_row(loc, reg)
        after[new] += 1
        if province_code(new) is None and new:
            unresolved[new] += 1
    return {
        "rows": len(rows),
        "distinct_before": len(before),
        "distinct_after": len(after),
        "rows_province_before": sum(n for r, n in before.items() if province_code(r)),
        "rows_province_after": sum(n for r, n in after.items() if province_code(r)),
        "unresolved_after": unresolved.most_common(top),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fix-db", metavar="PATH", help="re-normalise leads.region in this SQLite DB")
    ap.add_argument("--dry-run", action="store_true", help="with --fix-db: count, don't write")
    ap.add_argument("--coverage", metavar="PATH", help="read-only coverage report")
    ap.add_argument("--resolve", metavar="PLACE", help="resolve one place string")
    args = ap.parse_args(argv)
    if args.resolve:
        print(resolve_province(args.resolve) or "<unresolved>")
    if args.coverage:
        for k, v in coverage(args.coverage).items():
            print(f"{k}: {v}")
    if args.fix_db:
        print(fix_db(args.fix_db, dry_run=args.dry_run))
    if not (args.resolve or args.coverage or args.fix_db):
        ap.print_help()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
