"""Postal-code (código postal) resolution for street addresses.

The Spanish property registry's *nota simple* by address needs street + number +
postal code + municipality (+ floor/door). Leads carry a street but never a CP, so
this module resolves one.

Sources, in order (both free, no API key):

1. **CartoCiudad** (IGN/CNIG official geocoder, built on the Catastro/INE callejero).
   Returns the portal-level postal code, the portal number actually matched and the
   referencia catastral. Far better hit rate on Spanish addresses than OSM.
2. **Nominatim** (OpenStreetMap) as a fallback, with a proper User-Agent and a hard
   1 request/second limit (usage policy).

Design rules:

* Never block or break the pipeline: every network/parse error is swallowed and
  logged, and after a few consecutive transport failures a circuit breaker stops
  calling the network for the rest of the process.
* Everything is cached in SQLite, **including negative results** (shorter TTL).
  Transient failures (timeouts, 429/5xx) are *not* cached as negatives.
* Confidence labels: ``exact_number`` (the portal with that very number was found),
  ``street_only`` (street found, so the CP is the street's / a neighbouring portal's —
  a long street can span several CPs), ``source_text`` (CP was written in the lead's
  own address text) and ``""`` (nothing found).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path

import requests

logger = logging.getLogger("nadia_ai.postal")

EXACT = "exact_number"
STREET_ONLY = "street_only"
SOURCE_TEXT = "source_text"
NONE = ""

CARTOCIUDAD_URL = "https://www.cartociudad.es/geocoder/api/geocoder/candidates"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

# Generic client identification (no personal data / contact details).
USER_AGENT = os.getenv("NADIA_POSTAL_USER_AGENT", "property-research-client/1.0")

# Minimum seconds between requests, per provider. Nominatim's policy is 1 req/s.
_MIN_INTERVAL = {"cartociudad": 0.5, "nominatim": 1.0}
_TIMEOUT = 10
POSITIVE_TTL_DAYS = 365
NEGATIVE_TTL_DAYS = 30
# Consecutive transport failures before the breaker opens for this process.
_BREAKER_THRESHOLD = 5


@dataclass(frozen=True)
class PostalResult:
    postal_code: str = ""
    confidence: str = NONE  # EXACT | STREET_ONLY | NONE
    source: str = ""  # cartociudad | nominatim | cache-miss ("")
    ref_catastral: str = ""  # portal-level RC when the geocoder returns one
    matched: str = ""  # human-readable matched address, for audit

    def __bool__(self) -> bool:
        return bool(self.postal_code)


class _Transient(Exception):
    """Network/HTTP failure that must not be cached as a 'not found'."""


# ── Text helpers ───────────────────────────────────────────────────────────


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


_STOP = {"el", "la", "los", "las", "de", "del", "d", "l", "i", "y", "a", "en"}


def _tokens(s: str) -> set[str]:
    s = _strip_accents(s or "").lower()
    return {t for t in re.findall(r"[a-z0-9]+", s) if t not in _STOP}


def _names_compatible(a: str, b: str) -> bool:
    """Loose municipality comparison: 'Seu D'Urgell, La' ~ 'La Seu d'Urgell',
    'Montalbán - Utrillas' ~ 'Montalbán'."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    return ta <= tb or tb <= ta


def _norm_number(n: str) -> str:
    return re.sub(r"[^0-9a-z]", "", _strip_accents(str(n or "")).lower())


def _cache_key(street: str, number: str, municipality: str, province: str) -> str:
    return "|".join(
        [
            " ".join(sorted(_tokens(street))),
            _norm_number(number),
            " ".join(sorted(_tokens(municipality))),
            " ".join(sorted(_tokens(province))),
        ]
    )


# ── Address parsing (lead.direccion → street / number / unit) ──────────────

_VIA_WORDS = (
    r"calle|c/|c\.|cl\.?|avenida|avda\.?|av\.?|plaza|pza\.?|pl\.?|paseo|p\.º|pº|ps\.?|camino|"
    r"cmno\.?|carretera|ctra\.?|ronda|traves[ií]a|glorieta|v[ií]a|urbanizaci[oó]n|urb\.?|"
    r"callej[oó]n|cuesta|rambla|pasaje|bulevar|travesera|barrio|poligono|pol[ií]gono|pol\."
)
_VIA_START = re.compile(rf"(?i)(?<![\wáéíóúñ])(?:{_VIA_WORDS})(?=[\s.])")
_NUMBER = re.compile(
    r"(?ix)[,\s]+(?:(?:n[úu]mero|n[úu]m\.?|n[ºo°.]+)\s*)?"
    r"(?P<num>\d{1,4}(?:\s?(?:bis|duplicado|[A-Z](?![A-Za-zÁ-ú])))?)(?![\d])"
)
_CP_IN_TEXT = re.compile(r"(?<![\d.,])((?:0[1-9]|[1-4]\d|5[0-2])\d{3})(?![\d.,]\d)(?!\d)")


@dataclass(frozen=True)
class ParsedAddress:
    street: str = ""
    number: str = ""
    unit: str = ""  # floor/door etc., as written ("7ºA", "escalera 2, piso 7º D")
    postal_code: str = ""  # a CP already present in the text, if any


def parse_address(direccion: str) -> ParsedAddress:
    """Split 'Calle Pablo y Juan Hurus 26, 7ºA' into street / number / unit.

    Best effort: tolerant of listing prefixes ('€16.000 — Calle X, 3'), 'nº' forms,
    'sin número' (s/n) and an embedded CP ('..., 50021 Zaragoza').
    """
    text = re.sub(r"\s+", " ", direccion or "").strip()
    if not text:
        return ParsedAddress()
    # Listing noise: keep the segment that contains a street type.
    if "—" in text or " – " in text:
        for seg in re.split(r"\s+[—–]\s+", text):
            if _VIA_START.search(seg):
                text = seg
                break
    m = _VIA_START.search(text)
    if m:
        text = text[m.start() :]
    cp = ""
    cpm = _CP_IN_TEXT.search(text)
    if cpm:
        cp = cpm.group(1)
    head = text[: cpm.start()] if cpm else text
    head = re.sub(r"(?i)\b(?:CP|c\.p\.|c[oó]d\.?\s*postal)\s*:?\s*$", "", head).strip(" ,.-–")
    sn = re.search(r"(?i)[,\s]+(?:s/n|sin\s+n[úu]mero)\b\.?", head)
    nm = None if sn else _NUMBER.search(head)
    if nm:
        street = head[: nm.start()].strip(" ,.-")
        number = re.sub(r"\s+", "", nm.group("num")).upper()
        unit = head[nm.end() :].strip(" ,.-")
    elif sn:
        street = head[: sn.start()].strip(" ,.-")
        number = ""
        unit = head[sn.end() :].strip(" ,.-")
    else:
        street, number, unit = head.strip(" ,.-"), "", ""
    return ParsedAddress(street=street, number=number, unit=unit, postal_code=cp)


# ── Cache ──────────────────────────────────────────────────────────────────


def _default_cache_path() -> Path:
    env = os.getenv("NADIA_POSTAL_CACHE")
    if env:
        return Path(env)
    try:
        from nadia_ai.config import DB_PATH

        return Path(DB_PATH).with_name("postal_cache.sqlite")
    except Exception:  # pragma: no cover - config import never fails in practice
        return Path("postal_cache.sqlite")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS postal_cache (
    key TEXT PRIMARY KEY,
    result TEXT NOT NULL,
    found INTEGER NOT NULL,
    fetched_at REAL NOT NULL
)
"""


def _cache_get(path: Path, key: str) -> PostalResult | None:
    try:
        with sqlite3.connect(path, timeout=5) as c:
            c.execute(_SCHEMA)
            row = c.execute(
                "SELECT result, found, fetched_at FROM postal_cache WHERE key = ?", (key,)
            ).fetchone()
    except Exception as e:
        logger.debug("postal cache read failed: %s", e)
        return None
    if not row:
        return None
    result, found, fetched_at = row
    ttl = (POSITIVE_TTL_DAYS if found else NEGATIVE_TTL_DAYS) * 86400
    if time.time() - fetched_at > ttl:
        return None
    try:
        return PostalResult(**json.loads(result))
    except Exception:
        return None


def _cache_put(path: Path, key: str, res: PostalResult) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path, timeout=5) as c:
            c.execute(_SCHEMA)
            c.execute(
                "INSERT OR REPLACE INTO postal_cache (key, result, found, fetched_at) "
                "VALUES (?, ?, ?, ?)",
                (key, json.dumps(asdict(res)), 1 if res else 0, time.time()),
            )
    except Exception as e:
        logger.debug("postal cache write failed: %s", e)


# ── Rate limiting / circuit breaker ────────────────────────────────────────

_lock = threading.Lock()
_last_call: dict[str, float] = {}
_failures = 0
_session: requests.Session | None = None


def _throttle(provider: str) -> None:
    with _lock:
        wait = _MIN_INTERVAL[provider] - (time.monotonic() - _last_call.get(provider, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last_call[provider] = time.monotonic()


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return _session


def _breaker_open() -> bool:
    return _failures >= _BREAKER_THRESHOLD


def reset_breaker() -> None:
    global _failures
    _failures = 0


def _http_json(provider: str, url: str, params: dict):
    """GET → parsed JSON. Raises _Transient on network errors / 429 / 5xx; returns None
    on a clean 'nothing here' (404/400 or non-JSON body)."""
    global _failures
    _throttle(provider)
    try:
        resp = _get_session().get(url, params=params, timeout=_TIMEOUT)
    except requests.RequestException as e:
        _failures += 1
        raise _Transient(str(e)) from e
    if resp.status_code == 429 or resp.status_code >= 500:
        _failures += 1
        raise _Transient(f"HTTP {resp.status_code}")
    _failures = 0
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


# ── Providers ──────────────────────────────────────────────────────────────


_VIA_TOKENS = {
    "calle",
    "c",
    "cl",
    "avenida",
    "avda",
    "av",
    "plaza",
    "pza",
    "pl",
    "paseo",
    "ps",
    "camino",
    "cmno",
    "carretera",
    "ctra",
    "ronda",
    "travesia",
    "glorieta",
    "via",
    "urbanizacion",
    "urb",
    "callejon",
    "cuesta",
    "rambla",
    "pasaje",
    "bulevar",
    "travesera",
    "rua",
    "carrer",
    "avinguda",
    "placa",
    "passeig",
    "barrio",
    "poligono",
    "pol",
    "numero",
    "num",
}


def _name_tokens(street: str) -> set[str]:
    """Distinctive tokens of a street name (street type and articles removed)."""
    return {t for t in _tokens(street) if t not in _VIA_TOKENS and not t.isdigit()}


def _cartociudad_candidates(q: str) -> list[dict]:
    data = _http_json("cartociudad", CARTOCIUDAD_URL, {"q": q, "limit": 25})
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def _query_cartociudad(street: str, number: str, municipality: str, province: str) -> PostalResult:
    """Two passes against the official geocoder: portal (exact number), then street.

    The geocoder is fuzzy and will answer a same-named street in another town, so every
    candidate is checked against the requested municipality and street-name tokens.
    """
    want = _name_tokens(street)
    if not want:
        return PostalResult()

    def acceptable(d: dict) -> bool:
        cps = str(d.get("postalCode") or "").split()
        if not cps or not all(re.fullmatch(r"\d{5}", c) for c in cps):
            return False
        if not (
            _names_compatible(d.get("muni") or "", municipality)
            or _names_compatible(d.get("poblacion") or "", municipality)
        ):
            return False
        return want <= _tokens(d.get("address") or "")

    # Pass 1 — a portal with this very number.
    if number:
        cands = _cartociudad_candidates(f"{street} {number}, {municipality}")
        portals = [d for d in cands if d.get("type") == "portal" and acceptable(d)]
        same = [
            d for d in portals if _norm_number(str(d.get("portalNumber"))) == _norm_number(number)
        ]
        if same:
            d = same[0]
            return PostalResult(
                postal_code=str(d["postalCode"]).strip(),
                confidence=EXACT,
                source="cartociudad",
                ref_catastral=str(d.get("refCatastral") or ""),
                matched=f"{d.get('address', '')}",
            )
        if portals:  # a neighbouring portal of the same street: street-level only
            d = portals[0]
            return PostalResult(
                postal_code=str(d["postalCode"]).strip(),
                confidence=STREET_ONLY,
                source="cartociudad",
                matched=f"{d.get('address', '')} (nearest portal {d.get('portalNumber')})",
            )
    # Pass 2 — the street itself (a long street can span several CPs: all are returned).
    cands = _cartociudad_candidates(f"{street}, {municipality}")
    streets = [d for d in cands if d.get("type") == "callejero" and acceptable(d)]
    if streets:
        d = streets[0]
        return PostalResult(
            postal_code=" ".join(str(d["postalCode"]).split()),
            confidence=STREET_ONLY,
            source="cartociudad",
            matched=f"{d.get('address', '')}",
        )
    return PostalResult()


def _query_nominatim(street: str, number: str, municipality: str, province: str) -> PostalResult:
    params = {
        "street": f"{number} {street}".strip(),
        "city": municipality,
        "country": "Spain",
        "countrycodes": "es",
        "format": "jsonv2",
        "addressdetails": 1,
        "limit": 3,
    }
    if province and _tokens(province) != _tokens(municipality):
        params["state"] = province
    data = _http_json("nominatim", NOMINATIM_URL, params)
    if not isinstance(data, list):
        return PostalResult()
    best = PostalResult()
    for item in data:
        addr = item.get("address") or {}
        cp = str(addr.get("postcode") or "").strip()
        if not re.fullmatch(r"\d{5}", cp):
            continue
        place = next(
            (
                addr[k]
                for k in ("city", "town", "village", "municipality", "city_district")
                if addr.get(k)
            ),
            "",
        )
        if place and not _names_compatible(place, municipality):
            continue
        exact = bool(number) and _norm_number(addr.get("house_number", "")) == _norm_number(number)
        res = PostalResult(
            postal_code=cp,
            confidence=EXACT if exact else STREET_ONLY,
            source="nominatim",
            matched=item.get("display_name", "")[:200],
        )
        if exact:
            return res
        if not best:
            best = res
    return best


# ── Public API ─────────────────────────────────────────────────────────────


def resolve_postal_code(
    street: str,
    number: str = "",
    municipality: str = "",
    province: str = "",
    *,
    use_cache: bool = True,
    cache_path: str | Path | None = None,
    network: bool = True,
) -> PostalResult:
    """Resolve the postal code of ``street number, municipality (province)``.

    Never raises. Returns a falsy ``PostalResult`` (``confidence == ""``) when nothing is
    found or the network is unavailable. ``network=False`` answers from the cache only.
    """
    street = (street or "").strip()
    municipality = (municipality or "").strip()
    if not street or not municipality:
        return PostalResult()
    number = (number or "").strip()
    path = Path(cache_path) if cache_path else _default_cache_path()
    key = _cache_key(street, number, municipality, province or "")

    if use_cache:
        cached = _cache_get(path, key)
        if cached is not None:
            return cached
    if not network or os.getenv("NADIA_POSTAL_DISABLE") == "1" or _breaker_open():
        return PostalResult()

    result = PostalResult()
    transient = False
    for provider in (_query_cartociudad, _query_nominatim):
        try:
            res = provider(street, number, municipality, province or "")
        except _Transient as e:
            transient = True
            logger.warning("postal lookup (%s) failed: %s", provider.__name__, e)
            if _breaker_open():
                break
            continue
        except Exception as e:  # defensive: a parser bug must never break the pipeline
            transient = True
            logger.warning("postal lookup (%s) error: %s", provider.__name__, e)
            continue
        if res and (not result or (res.confidence == EXACT and result.confidence != EXACT)):
            result = res
        if result.confidence == EXACT:
            break
    # Cache hits and clean misses; a transient failure with no answer is retried later.
    if use_cache and (result or not transient):
        _cache_put(path, key, result)
    return result


def resolve_lead_postal_code(
    direccion: str, localidad: str = "", province: str = "", **kw
) -> PostalResult:
    """Resolve from a lead's free-text ``direccion`` (+ ``localidad``/region)."""
    p = parse_address(direccion)
    if p.postal_code and p.street:
        return PostalResult(postal_code=p.postal_code, confidence=SOURCE_TEXT, source="text")
    if not p.street or not (p.number or _VIA_START.match(p.street)):
        return PostalResult()
    return resolve_postal_code(p.street, p.number, localidad, province, **kw)


# ── Pipeline step ──────────────────────────────────────────────────────────

# Subsources that are businesses, not heir leads — a registry nota simple is pointless.
_SKIP_SUBSOURCES = ("Traspasos", "BORME-I")


def backfill_postal_codes(conn: sqlite3.Connection, limit: int | None = None) -> dict:
    """Fill ``codigo_postal`` / ``cp_confidence`` for leads with a street ``direccion``.

    Idempotent and additive (only touches leads with an empty ``codigo_postal``).
    ``limit`` caps **network lookups** per run; answers served from the cache are free
    and do not count. Never raises.
    """
    stats = {
        "scanned": 0,
        "filled": 0,
        "exact_number": 0,
        "street_only": 0,
        "source_text": 0,
        "not_found": 0,
        "deferred": 0,
        "network_calls": 0,
        "skipped": 0,
    }
    try:
        placeholders = ",".join("?" for _ in _SKIP_SUBSOURCES)
        rows = conn.execute(
            f"""
            SELECT id, direccion, localidad, region FROM leads
            WHERE COALESCE(direccion, '') != ''
              AND COALESCE(codigo_postal, '') = ''
              AND COALESCE(subsource, '') NOT IN ({placeholders})
            ORDER BY first_seen_at DESC
            """,
            _SKIP_SUBSOURCES,
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("postal backfill: query failed (%s)", e)
        return stats

    for lead_id, direccion, localidad, region in rows:
        p = parse_address(direccion)
        if not p.street or not (p.postal_code or p.number or _VIA_START.match(p.street)):
            stats["skipped"] += 1
            continue
        stats["scanned"] += 1
        if p.postal_code:
            res = PostalResult(postal_code=p.postal_code, confidence=SOURCE_TEXT, source="text")
        else:
            # Cache first (free), then spend a network call only if under the cap.
            res = resolve_postal_code(
                p.street, p.number, localidad or "", region or "", network=False
            )
            if (
                not res
                and limit is not None
                and stats["network_calls"] >= limit
                and not _cache_hit(p, localidad, region)
            ):
                stats["deferred"] += 1  # over the per-run cap: picked up next run
                continue
            if not res and not _cache_hit(p, localidad, region):
                stats["network_calls"] += 1
                res = resolve_postal_code(p.street, p.number, localidad or "", region or "")
        if not res:
            stats["not_found"] += 1
            continue
        try:
            conn.execute(
                "UPDATE leads SET codigo_postal = ?, cp_confidence = ? WHERE id = ?",
                (res.postal_code, res.confidence, lead_id),
            )
            conn.commit()
        except sqlite3.Error as e:
            logger.warning("postal backfill: update failed for lead %s (%s)", lead_id, e)
            continue
        stats["filled"] += 1
        stats[res.confidence] = stats.get(res.confidence, 0) + 1
    return stats


def _cache_hit(p: ParsedAddress, localidad: str, region: str) -> bool:
    """True when a (possibly negative) answer for this address is already cached."""
    key = _cache_key(p.street, p.number, localidad or "", region or "")
    return _cache_get(_default_cache_path(), key) is not None
