"""Does the parsed address really exist, and is it precise enough for a nota simple?

A street parsed from an edict can be perfectly copied and still be useless at the
registry counter: the building may have 64 flats and no floor was given, two staircases
may both have a "7ºA", or the number may not exist. This module checks each address
against the public Catastro (street → number → list of flats) and stores a verdict plus
the 20-character cadastral reference of the matching flat(s).

Verdicts (``leads.address_check``):

* ``verified``         exactly one flat matches the floor/door
* ``single``           the address is one undivided property, so no floor is needed
* ``ambiguous``        several flats match (e.g. the same floor/door in two staircases)
* ``needs_unit``       the building exists but has several homes and no floor was given
* ``unit_not_found``   the building exists but that floor/door is not in it
* ``number_not_found`` the street exists, the number does not
* ``street_not_found`` neither the Catastro nor the IGN geocoder knows the street
* ``not_covered``      Navarra / País Vasco keep their own cadastre: not checked
* ``unresolved``       the sources disagree or the town is unknown: a person must look

A network failure is never a verdict: the lead stays unchecked and is retried.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field

import requests

from nadia_ai.utils.postal import (
    _SKIP_SUBSOURCES,
    EXACT,
    _name_tokens,
    _strip_accents,
    _tokens,
    parse_address,
    resolve_postal_code,
)

logger = logging.getLogger("nadia_ai.address_check")

BASE = "https://ovc.catastro.meh.es/OVCServWeb/OVCWcfCallejero/COVCCallejero.svc/json/"
_TIMEOUT = 20
_MIN_INTERVAL = 0.7  # the service answers 403 to bursts
_RETRIES = 2
_MAX_CONSECUTIVE_FAILURES = 3
_MAX_REFS = 4
_MAX_STREETS = 3

VERIFIED, SINGLE, AMBIGUOUS, NEEDS_UNIT = "verified", "single", "ambiguous", "needs_unit"
UNIT_NOT_FOUND, NUMBER_NOT_FOUND = "unit_not_found", "number_not_found"
STREET_NOT_FOUND, NOT_COVERED, UNRESOLVED = "street_not_found", "not_covered", "unresolved"

LABELS_ES = {
    VERIFIED: "✔ Piso confirmado en Catastro",
    SINGLE: "✔ Finca única confirmada en Catastro",
    AMBIGUOUS: "⚠ Existe, pero coinciden varios pisos",
    NEEDS_UNIT: "⚠ El portal existe, falta el piso",
    UNIT_NOT_FOUND: "✖ El portal existe, ese piso no figura",
    NUMBER_NOT_FOUND: "✖ La calle existe, ese número no figura",
    STREET_NOT_FOUND: "✖ La calle no figura en ese municipio (ni Catastro ni IGN)",
    NOT_COVERED: "Sin comprobar (catastro foral)",
    UNRESOLVED: "Sin confirmar: revisar a mano",
    "": "",
}
# Good enough to hand over at the counter / known to be wrong
READY = frozenset({VERIFIED, SINGLE})
BAD = frozenset({UNIT_NOT_FOUND, NUMBER_NOT_FOUND, STREET_NOT_FOUND})

_FORAL = {
    "navarra", "nafarroa", "alava", "araba", "araba/alava", "bizkaia", "vizcaya",
    "gipuzkoa", "guipuzcoa",
}  # fmt: skip


class CatastroUnavailable(Exception):
    """Network/HTTP failure: says nothing about the address."""


@dataclass(frozen=True)
class AddressCheck:
    status: str
    detail: str = ""
    refs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Unit:
    street: str
    number: str
    stair: str
    floor: str
    door: str
    use: str
    m2: str
    ref: str

    def label(self) -> str:
        parts = [f"esc. {self.stair}"] if self.stair.strip("0") else []
        parts.append(f"{self.floor}-{self.door}")
        return " ".join(parts) + (f" ({self.m2} m²)" if self.m2 else "")


def describe(status: str, detail: str = "") -> str:
    """'⚠ El portal existe, falta el piso — 64 viviendas en el portal'"""
    return " — ".join(x for x in (LABELS_ES.get(status or "", status), detail) if x)


# ── Catastro client ────────────────────────────────────────────────────────

_session: requests.Session | None = None
_last_call = 0.0


def _call(operation: str, **params) -> dict:
    global _session, _last_call
    if _session is None:
        _session = requests.Session()
        _session.headers["User-Agent"] = "Mozilla/5.0 (address-check)"
    error: Exception | None = None
    for attempt in range(_RETRIES + 1):
        wait = _last_call + _MIN_INTERVAL * (1 + 2 * attempt) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()
        try:
            r = _session.get(BASE + operation, params=params, timeout=_TIMEOUT)
            r.raise_for_status()
            body = next(iter(r.json().values()))
            if isinstance(body, dict):
                return body
            error = ValueError("unexpected body")
        except (requests.RequestException, ValueError, StopIteration, AttributeError) as e:
            error = e
    raise CatastroUnavailable(f"{operation}: {error}")


def _error_text(body: dict) -> str:
    errs = body.get("lerr") or []
    if isinstance(errs, dict):
        errs = errs.get("err") or []
    if isinstance(errs, dict):
        errs = [errs]
    return " ".join(str(e.get("des", "")) for e in errs if isinstance(e, dict)).upper()


def _as_list(x) -> list:
    return x if isinstance(x, list) else [x] if x else []


# The Catastro's own spelling where it differs from ours (it keeps the Ñ, drops accents).
_PROVINCES = {
    "alicante": "ALACANT", "castellon": "CASTELLO", "baleares": "ILLES BALEARS",
    "islas baleares": "ILLES BALEARS", "santa cruz de tenerife": "S.C. TENERIFE",
    "coruna": "A CORUÑA", "la coruna": "A CORUÑA", "gerona": "GIRONA", "lerida": "LLEIDA",
    "orense": "OURENSE", "rioja": "LA RIOJA",
}  # fmt: skip
# Words the street register abbreviates or drops: never decisive on their own.
_TITLES = {
    "san", "santa", "santo", "sant", "s", "sta", "sto", "doctor", "doctora", "dr", "dra", "general",
    "gral", "gnral", "don", "dona", "capitan", "cap", "comandante", "coronel", "alcalde", "alc",
    "profesor", "prof", "padre", "maestro", "mtro", "virgen", "nuestra", "ntra", "senora", "sra",
    "maria", "m", "jose", "j", "en",
}  # fmt: skip


def _upper(s: str) -> str:
    """Upper case without accents, keeping the Ñ: the service knows LOGROÑO, not LOGRONO."""
    return _strip_accents((s or "").upper().replace("Ñ", "\0")).replace("\0", "Ñ").strip()


def catastro_province(province: str) -> str:
    return _PROVINCES.get(_strip_accents(province or "").lower().strip(), _upper(province))


_towns: dict[tuple[str, str], str] = {}


def catastro_town(municipality: str, province: str) -> str:
    """The Catastro's name for a municipality; LookupError if it has none by that name."""
    names = re.split(r"/|\s-\s", municipality)  # "Vinaroz/Vinarós": it knows one of them
    if len(names) > 1:
        for name in names:
            try:
                return catastro_town(name, province)
            except LookupError:
                continue
        raise LookupError(municipality)
    key = (_upper(municipality), catastro_province(province))
    if key not in _towns:
        want = _tokens(key[0])
        found: dict[str, set[str]] = {}
        for word in sorted(re.findall(r"[\wÑ]+", key[0]), key=len, reverse=True)[:1]:
            body = _call("ObtenerMunicipios", Provincia=key[1], Municipio=word)
            for m in _as_list((body.get("municipiero") or {}).get("muni")):
                found[str(m.get("nm"))] = _tokens(str(m.get("nm")))
        fits = [n for n, t in found.items() if t and (t == want or want <= t or t <= want)]
        if not fits:
            raise LookupError(municipality)
        _towns[key] = min(fits, key=lambda n: len(found[n] ^ want))
    return _towns[key]


def find_streets(street: str, municipality: str, province: str) -> list[tuple[str, str, bool]]:
    """Official streets that may be this one, best first: (type code, name, exact name?).

    The official name is often inverted ("HURUS, PABLO Y JUAN") or abbreviated, so
    candidates are searched by one distinctive word and accepted only if the names agree."""
    want = _name_tokens(street)
    core = want - _TITLES or want
    if not core:
        return []
    town, prov = catastro_town(municipality, province), catastro_province(province)
    spelled = {_strip_accents(w).lower(): _upper(w) for w in re.findall(r"\w+", street)}
    found: dict[tuple[str, str], tuple[int, int, bool]] = {}
    for word in sorted(core, key=lambda t: (-len(t), t))[:3]:
        body = _call(
            "ObtenerCallejero",
            Provincia=prov, Municipio=town, TipoVia="", NomVia=spelled.get(word, word.upper()),
        )  # fmt: skip
        for c in _as_list((body.get("callejero") or {}).get("calle")):
            d = c.get("dir") or {}
            name, kind = str(d.get("nv", "")), str(d.get("tv", ""))
            plain = re.split(r"\s{2}en\s{2}", name)[0]  # "MARITIMA  en  PUNTA HIDALGO"
            have = _name_tokens(plain)
            have_core = have - _TITLES or have
            if core <= have_core:
                extra = len(have_core - core)
                # One shared word is weak evidence: "Amado" is not "FRANCISCO AMADO". Only the
                # inverted form, surname first, is accepted: "SAGASTA, PRAXEDES MATEO".
                inverted = "," in plain and _name_tokens(plain.split(",")[0]) == core
                if extra > 2 or (extra and len(core) == 1 and not inverted):
                    continue
            elif not (have_core < core and len(have_core) >= 2):
                continue
            exact = have_core == core and plain == name
            same_type = kind == _type_code(street)
            found[(kind, name)] = (len(want ^ have), 0 if same_type else 1, exact and same_type)
        if found:
            break
    ranked = sorted(found, key=lambda k: (found[k][:2], k))
    return [(k, n, found[(k, n)][2]) for k, n in ranked[:_MAX_STREETS]]


def _type_code(street: str) -> str:
    from nadia_ai.catastro import _VIA_SIGLA

    first = (street or "").split(" ", 1)[0].lower()
    return _VIA_SIGLA.get(first, _VIA_SIGLA.get(first.rstrip("."), "CL"))


def _units(body: dict) -> list[Unit]:
    many = _as_list((body.get("lrcdnp") or {}).get("rcdnp"))
    one = (body.get("bico") or {}).get("bi")
    out = []
    for x in many or ([one] if one else []):
        rc = x.get("rc") or (x.get("idbi") or {}).get("rc") or {}
        urb = (((x.get("dt") or {}).get("locs") or {}).get("lous") or {}).get("lourb") or {}
        d, i, use = urb.get("dir") or {}, urb.get("loint") or {}, x.get("debi") or {}
        out.append(
            Unit(
                street=str(d.get("nv") or ""),
                number=str(d.get("pnp") or ""),
                stair=str(i.get("es") or ""),
                floor=str(i.get("pt") or ""),
                door=str(i.get("pu") or ""),
                use=str(use.get("luso") or ""),
                m2=str(use.get("sfc") or ""),
                ref="".join(str(rc.get(k) or "") for k in ("pc1", "pc2", "car", "cc1", "cc2")),
            )
        )
    return out


# ── floor / door matching ──────────────────────────────────────────────────

_SIDES = {
    "IZ": {"IZ", "IZQ", "IZDA", "IZQD", "I"},
    "DR": {"DR", "DC", "DE", "DCH", "DCHA", "DER", "D"},
    "CN": {"CN", "CE", "CT", "CTR", "C"},
}


def parse_unit(unit: str) -> tuple[str, str, str]:
    """'escalera 2, piso 7º D' → ('2', '7', 'D'); '5º izquierda' → ('', '5', 'IZ')."""
    t = _strip_accents(unit or "").upper().replace("º", " ").replace("ª", " ").replace("°", " ")
    t = re.sub(r"(?<=\d)(?=[A-Z])", " ", t)
    stair = floor = door = ""
    if m := re.search(r"\bESC(?:ALERA)?\b\.?\s*(\w+)", t):
        stair, t = m.group(1).lstrip("0"), t[: m.start()] + " " + t[m.end() :]
    if m := re.search(r"\b(?:PUERTA|PTA|PTO)\b\.?\s*(\w+)", t):
        door, t = m.group(1), t[: m.start()] + " " + t[m.end() :]
    for pat, code in ((r"IZQ\w*|IZDA|IZDO", "IZ"), (r"DERECH\w*|DCHA|DCHO", "DR"), (r"CENTRO", "CN")):
        if m := re.search(rf"\b(?:{pat})\b", t):
            door, t = door or code, t[: m.start()] + " " + t[m.end() :]
    if m := re.search(r"\bBAJOS?\b", t):
        floor, t = "0", t[: m.start()] + " " + t[m.end() :]
    t = re.sub(r"\b(?:PLANTA|PISO|PORTAL|BLOQUE|LETRA|O|A(?=\s+\w))\b\.?", " ", t)
    rest = re.findall(r"\d+|\b[A-Z]\b", t)
    if not floor and rest and rest[0].isdigit():
        floor = str(int(rest.pop(0)))
    if not door and rest:
        door = rest[0]
    return stair, floor, door.lstrip("0") if door.isdigit() else door


def _same_floor(want: str, have: str) -> bool:
    if want == "0":
        return have.upper() in {"0", "00", "BJ", "BA", "B", "PB"}
    return have.lstrip("0") == want


def _same_door(want: str, have: str) -> bool:
    have = have.upper().lstrip("0")
    return have in _SIDES[want] if want in _SIDES else have == want


def match_units(units: list[Unit], unit_text: str) -> list[Unit]:
    stair, floor, door = parse_unit(unit_text)
    if not floor:
        return []
    hits = [u for u in units if _same_floor(floor, u.floor)]
    if door:
        hits = [u for u in hits if _same_door(door, u.door)]
    if stair:
        hits = [u for u in hits if u.stair.lstrip("0").upper() == stair]
    return hits


# ── the check ──────────────────────────────────────────────────────────────


def _judge(units: list[Unit], unit_text: str) -> AddressCheck:
    homes = [u for u in units if u.use.lower().startswith("resid")]
    if len(units) == 1:
        u = units[0]
        note = f"{u.use or 'uso desconocido'}, {u.m2} m²"
        if unit_text:
            note += "; el Catastro no divide el edificio en pisos"
        return AddressCheck(SINGLE, note, [u.ref])
    if unit_text and parse_unit(unit_text)[1]:
        hits = match_units(homes, unit_text) or match_units(units, unit_text)
        if len(hits) == 1:
            return AddressCheck(VERIFIED, hits[0].label(), [hits[0].ref])
        if hits:
            return AddressCheck(
                AMBIGUOUS,
                "; ".join(u.label() for u in hits[:_MAX_REFS]),
                [u.ref for u in hits[:_MAX_REFS]],
            )
        return AddressCheck(UNIT_NOT_FOUND, f"{len(homes)} viviendas en el portal")
    if len(homes) == 1:
        return AddressCheck(SINGLE, f"única vivienda: {homes[0].label()}", [homes[0].ref])
    return AddressCheck(NEEDS_UNIT, f"{len(homes)} viviendas en el portal")


def check_address(direccion: str, municipality: str, province: str) -> AddressCheck:
    """Check one address. Raises :class:`CatastroUnavailable` when nothing can be said."""
    p = parse_address(direccion)
    if not p.street or not p.number or not municipality:
        return AddressCheck(UNRESOLVED, "falta calle, número o municipio")
    if _strip_accents(province or "").lower().strip() in _FORAL:
        return AddressCheck(NOT_COVERED)
    number = re.match(r"\d+", p.number).group(0)

    try:
        streets = find_streets(p.street, municipality, province or municipality)
    except LookupError as e:
        return AddressCheck(UNRESOLVED, f"municipio no reconocido por el Catastro ({e})"[:160])
    town = _upper(municipality).title()
    nearby: list[str] = []
    refused = True  # did every candidate street answer "that number does not exist"?
    for kind, name, _ in streets:
        body = _call(
            "Consulta_DNPLOC",
            Provincia=catastro_province(province or municipality),
            Municipio=catastro_town(municipality, province or municipality),
            Sigla=kind,
            Calle=name,
            Numero=number,
            Bloque="", Escalera="", Planta="", Puerta="",
        )  # fmt: skip
        units = _units(body)
        if units:
            return _judge(units, p.unit)
        refused = refused and "NUMERO NO EXISTE" in _strip_accents(_error_text(body))
        nearby = nearby or [
            str((n.get("num") or {}).get("pnp"))
            for n in _as_list((body.get("numerero") or {}).get("nump"))
        ]

    # Second opinion before calling an address non-existent: the IGN geocoder, which
    # also returns the plot reference of an exact portal.
    ign = resolve_postal_code(p.street, p.number, municipality, province or "")
    if ign.confidence == EXACT and ign.ref_catastral:
        units = _units(_call("Consulta_DNPRC", RefCat=ign.ref_catastral))
        want = _name_tokens(p.street)
        here = [u for u in units if u.number == number and _name_tokens(u.street) & want]
        if here:
            return _judge(here, p.unit)
    if ign.confidence == EXACT:
        return AddressCheck(UNRESOLVED, f"el IGN sí conoce el portal ({ign.matched}), el Catastro no")
    if streets:
        near = f"; números cercanos: {', '.join(nearby[:4])}" if nearby else ""
        detail = f"{streets[0][0]} {streets[0][1]}, {town}{near}"
        # Only an exact street name can prove that the number is wrong.
        sure = refused and streets[0][2]
        return AddressCheck(NUMBER_NOT_FOUND if sure else UNRESOLVED, detail)
    if ign:
        return AddressCheck(UNRESOLVED, f"el IGN conoce la calle ({ign.matched}), el Catastro no")
    return AddressCheck(STREET_NOT_FOUND, f"buscada en {town}")


def _doubt_office_town(res: AddressCheck, town: str, office: str) -> AddressCheck:
    """When the notice does not say where the person lived, the lead carries the notary's
    town. Not finding the street there proves nothing: the person may have lived elsewhere."""
    missing = res.status in (STREET_NOT_FOUND, NUMBER_NOT_FOUND)
    if missing and town and _strip_accents(town).lower() in _strip_accents(office or "").lower():
        note = "no figura en el municipio de la notaría; pudo vivir en otro"
        return AddressCheck(UNRESOLVED, "; ".join(x for x in (note, res.detail) if x))
    return res


def _signature(direccion: str, localidad: str, region: str) -> str:
    return "|".join((direccion or "", localidad or "", region or ""))


def backfill_address_checks(
    conn: sqlite3.Connection, limit: int | None = None, deadline: float | None = None
) -> dict:
    """Check every lead with a street that has not been checked since it last changed.
    Never raises; stops after a few consecutive network failures and retries next run."""
    stats: dict[str, int] = {"checked": 0, "failed": 0}
    marks = ",".join("?" for _ in _SKIP_SUBSOURCES)
    try:
        rows = conn.execute(
            f"""
            SELECT id, direccion, COALESCE(localidad,''), COALESCE(region,''),
                   COALESCE(juzgado,'')
            FROM leads
            WHERE COALESCE(direccion,'') GLOB '*[0-9]*'
              AND COALESCE(subsource,'') NOT IN ({marks})
              AND COALESCE(address_checked_for,'') !=
                  direccion || '|' || COALESCE(localidad,'') || '|' || COALESCE(region,'')
            ORDER BY first_seen_at DESC, id DESC
            """,
            _SKIP_SUBSOURCES,
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("address check: query failed (%s)", e)
        return stats
    streak = 0
    for lead_id, direccion, loc, region, office in rows:
        if limit is not None and stats["checked"] + stats["failed"] >= limit:
            break
        if deadline is not None and time.monotonic() > deadline:
            break
        try:
            res = check_address(direccion, loc, region)
        except CatastroUnavailable as e:
            stats["failed"] += 1
            streak += 1
            logger.info("address check: lead %s not checked (%s)", lead_id, e)
            if streak >= _MAX_CONSECUTIVE_FAILURES:
                logger.warning("address check: Catastro unavailable, stopping for this run")
                break
            continue
        streak = 0
        res = _doubt_office_town(res, loc, office)
        conn.execute(
            "UPDATE leads SET address_check = ?, address_check_detail = ?, address_refs = ?,"
            " address_checked_for = ? WHERE id = ?",
            (res.status, res.detail, json.dumps(res.refs), _signature(direccion, loc, region), lead_id),
        )
        conn.commit()
        stats["checked"] += 1
        stats[res.status] = stats.get(res.status, 0) + 1
    return stats
