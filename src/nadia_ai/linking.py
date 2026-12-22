"""Early-signal linker: join an obituary lead to the notarial/Tablón edict of the same person.

An obituary (Defunciones / Esquelas / Heraldo / iEsquelas) names the deceased, the city and
the death date within days — but gives no address. A BOE-N / Tablón "declaración de
herederos abintestato" edict gives name + street (+ DNI) — but is published ~2-6 months
after the death. Joining the two gives an *early signal* (we knew the death months before
the edict) and a richer lead (obituary family block + edict address).

Convention for ``lead_links``: ``lead_id`` is the OBITUARY lead, ``linked_lead_id`` the
EDICT lead; one row per pair.

Confidence tiers (explicit rules in :func:`classify_tier`, not a threshold on a number):

* ``exact``    – same name (any surname order), same municipality, death dates within 3 days
                 and a name that is not just very common tokens;
* ``probable`` – name is a full match / minor variant, same municipality-or-province, dates
                 within 10 days (or the edict carries no death date but the municipality
                 matches and the full name is distinctive);
* ``weak``     – anything else that clears the minimum gates. Stored for the board as a
                 "possible match" hint, but NEVER used to copy data between leads.

Ambiguity is never resolved by guessing: a pair is linked only if it is the *only* candidate
for both the obituary and the edict. Several candidates on either side -> no link at all.

The score stored in ``lead_links.score`` is informational (ranking inside a tier); the
``tier`` comes from the rules.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from nadia_ai.merge import (
    SOURCE_LABELS,
    compute_days_since_death,
    compute_tax_deadline,
    compute_urgency_phase,
)
from nadia_ai.utils.geo import norm_key, resolve_province
from nadia_ai.utils.names import is_valid_person_name, strip_honorific

logger = logging.getLogger("nadia_ai.linking")

LEAD_LINKS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lead_links (
    lead_id INTEGER NOT NULL,          -- the obituary lead
    linked_lead_id INTEGER NOT NULL,   -- the edict lead (BOE-N / Tablón)
    score REAL NOT NULL,
    tier TEXT NOT NULL,                -- exact | probable | weak
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (lead_id, linked_lead_id)
);
CREATE INDEX IF NOT EXISTS idx_lead_links_linked ON lead_links(linked_lead_id);
"""

TIER_EXACT, TIER_PROBABLE, TIER_WEAK = "exact", "probable", "weak"
APPLY_TIERS = (TIER_EXACT, TIER_PROBABLE)  # weak links are never acted upon

# Source labels (merge.SOURCE_LABELS values) that define a lead's kind.
OBIT_LABELS = frozenset(
    SOURCE_LABELS[k] for k in ("esquelas", "defunciones", "iesquelas", "heraldo", "rememori", "dnavarra", "altoaragon")
)
EDICT_LABELS = frozenset(SOURCE_LABELS[k] for k in ("boe_n", "tablon"))
EDICT_DB_SOURCES = ("boe_n", "tablon")  # edicts.source values carrying the publication date

# Measured on a pipeline DB (Dec 2026, 229 dated BOE-N edicts with a recent death): lag
# between death and edict publication, deaths <= 730 days old. Min 30d, P25 72d, P50 121d,
# P75 191d, P90 367d. Used only until enough linked pairs / edicts are in the DB.
DEFAULT_LAG_P25_P75 = (72, 191)
MAX_LAG_DAYS = 730  # "recent estate" mode; older estates are a different (decades-long) tail
MIN_LAG_SAMPLE = 30


def init_links_schema(conn: sqlite3.Connection) -> None:
    """Create the ``lead_links`` table (idempotent)."""
    conn.executescript(LEAD_LINKS_SCHEMA_SQL)
    conn.commit()


# ── Name normalisation ─────────────────────────────────────────────

_PARTICLES = frozenset({"de", "del", "la", "las", "los", "y", "e", "i", "da", "do", "dos", "das"})
# nickname / abbreviation -> canonical token (all lowercase, accent-free)
_CANON = {
    "mari": "maria", "mar": "maria",
    "paco": "francisco", "fco": "francisco", "fcº": "francisco", "curro": "francisco",
    "pepe": "jose", "jose": "jose", "pepa": "josefa", "josefina": "josefa",
    "manolo": "manuel", "manolito": "manuel",
    "lola": "dolores", "lolita": "dolores", "loli": "dolores",
    "pili": "pilar", "conchi": "concepcion", "concha": "concepcion", "charo": "rosario",
    "chus": "jesus", "nacho": "ignacio", "toni": "antonio", "tono": "antonio",
    "mamen": "carmen", "merche": "mercedes", "nuri": "nuria", "ines": "ines",
    "juanjo": "juan", "javi": "javier", "fran": "francisco", "txema": "jose",
    "fdez": "fernandez", "fernz": "fernandez", "glez": "gonzalez", "gzlez": "gonzalez",
    "rguez": "rodriguez", "rdguez": "rodriguez", "rdz": "rodriguez", "mtz": "martinez",
    "mtnez": "martinez", "hdez": "hernandez", "hnz": "hernandez", "sanchz": "sanchez",
    "lpez": "lopez",
}
_MARIA_ABBREV = re.compile(r"\bm\.?\s*[ªº°]\.?|\bma\.(?=\s)", re.IGNORECASE)
_DROPPABLE_GIVEN = frozenset({"maria", "jose"})  # "María Carmen X" is routinely written "Carmen X"

# Very common Spanish surnames / given names: a name made only of these is not distinctive.
_COMMON_TOKENS = frozenset(
    """
garcia fernandez gonzalez rodriguez lopez martinez sanchez perez gomez martin jimenez ruiz
hernandez diaz moreno alvarez munoz romero alonso gutierrez navarro torres dominguez vazquez
ramos gil ramirez serrano blanco molina morales suarez ortega delgado castro ortiz rubio
marin sanz nunez iglesias medina garrido cortes castillo santos lozano guerrero cano prieto
mendez cruz calvo gallego vidal leon herrera marquez pena flores cabrera campos vega fuentes
carrasco diez caballero reyes nieto aguilar pascual herrero montero lorenzo hidalgo gimenez
ibanez ferrer duran santiago benitez mora vicente vargas arias carmona crespo roman pastor
soto saez velasco moya soler parra esteban bravo gallardo rojas
maria jose juan antonio manuel francisco luis carmen pilar ana isabel jesus miguel angel
javier pedro rafael carlos jorge fernando pablo alberto ramon joaquin sergio dolores josefa
teresa laura cristina marta concepcion rosa mercedes julia antonia angeles luisa
""".split()  # noqa: SIM905
)


def _fold(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", s) if unicodedata.category(c) != "Mn"
    )


def name_tokens(name: str | None) -> tuple[str, ...]:
    """Canonical, order-preserving token tuple for a person name.

    Handles accents, case, honorifics, "Apellidos, Nombre", "Mª"/"Ma."/"M.ª" -> maría,
    particles (de/del/la/y…), hyphenated compounds ("Úbeda-Romero" -> 2 tokens) and a small
    nickname/abbreviation table. Returns ``()`` when nothing usable remains.
    """
    if not name:
        return ()
    s = strip_honorific(name.strip())
    if "," in s:  # "Pérez García, Juan" -> given names first
        head, _, tail = s.partition(",")
        s = f"{tail} {head}"
    s = _MARIA_ABBREV.sub(" maria ", s.lower())
    s = _fold(s)
    s = re.sub(r"[^a-z0-9ºª ]+", " ", s.replace("'", ""))
    out = []
    for tok in s.split():
        if tok in _PARTICLES or len(tok) < 2:
            continue
        out.append(_CANON.get(tok, tok))
    return tuple(out)


def distinctive_count(tokens: tuple[str, ...]) -> int:
    """How many tokens are NOT very common given names / surnames."""
    return sum(1 for t in tokens if t not in _COMMON_TOKENS)


def _edit_distance_le1(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b, strict=True)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = 0
    while i < len(short) and short[i] == long_[i]:
        i += 1
    return short[i:] == long_[i + 1 :]


def name_match(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[float, str] | None:
    """Compare two canonical token tuples. Returns ``(name_score, kind)`` or ``None``."""
    if not a or not b:
        return None
    if a == b:
        return 1.0, "exact"
    ca, cb = Counter(a), Counter(b)  # multisets: "García García" must not collapse to one token
    if ca == cb:
        return (0.92, "surname_order") if len(a) >= 3 else (0.6, "two_token_swap")
    small, large = (ca, cb) if len(a) <= len(b) else (cb, ca)
    if not small - large and sum(small.values()) < sum(large.values()):
        # one side lacks tokens (dropped 2nd given name / 2nd surname)
        if sum(small.values()) >= 3:
            if set((large - small).elements()) <= _DROPPABLE_GIVEN:
                return 0.88, "given_name_dropped"
            return 0.80, "subset"
        return 0.5, "partial"
    # one mistyped token ("Grcia" for "García"), everything else identical
    only_a, only_b = ca - cb, cb - ca
    if len(a) == len(b) >= 3 and sum(only_a.values()) == 1 and sum(only_b.values()) == 1:
        x, y = next(iter(only_a)), next(iter(only_b))
        if min(len(x), len(y)) >= 5 and _edit_distance_le1(x, y):
            return 0.78, "typo"
    return None


# ── Geography ──────────────────────────────────────────────────────

_SEG = re.compile(r"[/(),]")


def _muni_keys(localidad: str | None) -> frozenset[str]:
    keys = {norm_key(p) for p in _SEG.split(localidad or "")}
    return frozenset(k for k in keys if len(k) >= 3)


def geo_match(
    prov_a: str | None, muni_a: frozenset[str], prov_b: str | None, muni_b: frozenset[str]
) -> str:
    """``same_municipality`` | ``same_municipality_unverified`` | ``same_province`` |
    ``unknown`` | ``mismatch``."""
    both_prov = bool(prov_a and prov_b)
    if both_prov and prov_a != prov_b:
        return "mismatch"
    if muni_a & muni_b:
        return "same_municipality" if both_prov else "same_municipality_unverified"
    if both_prov:
        return "same_province"
    return "unknown"


# ── Dates ──────────────────────────────────────────────────────────


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def date_check(
    obit_dod: date | None, edict_dod: date | None, edict_pub: date | None
) -> tuple[str, str]:
    """Compare death dates. Returns ``(kind, detail)`` with kind in
    ``match`` (<=3d) | ``near`` (<=10d) | ``far`` (<=30d) | ``plausible`` (edict has no death
    date, published a plausible time after the obituary death) | ``implausible`` |
    ``unknown`` | ``reject``."""
    if obit_dod and edict_dod:
        d = abs((obit_dod - edict_dod).days)
        if d <= 3:
            return "match", f"{d}d"
        if d <= 10:
            return "near", f"{d}d"
        if d <= 30:
            return "far", f"{d}d"
        return "reject", f"{d}d"
    if obit_dod and edict_pub:
        lag = (edict_pub - obit_dod).days
        if lag < -3:
            return "reject", f"edict {-lag}d before death"
        if lag <= MAX_LAG_DAYS:
            return "plausible", f"lag {lag}d"
        return "implausible", f"lag {lag}d"
    return "unknown", ""


# ── Matching ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Person:
    lead_id: int
    tokens: tuple[str, ...]
    tokset: frozenset[str]
    prov: str | None
    munis: frozenset[str]
    dod: date | None
    pub: date | None  # edict publication date (edict leads only)


@dataclass(frozen=True)
class Candidate:
    obit_id: int
    edict_id: int
    score: float
    tier: str
    reason: str


_RARITY = {0: 0.8, 1: 0.93}
_GEO_F = {
    "same_municipality": 1.0, "same_municipality_unverified": 0.9, "same_province": 0.75,
    "unknown": 0.5,
}
_DATE_F = {
    "match": 1.0, "near": 0.85, "plausible": 0.7, "far": 0.5, "unknown": 0.55,
    "implausible": 0.45,
}


def classify_tier(name_s: float, geo: str, date_kind: str, distinct: int) -> str | None:
    """Tier for a candidate pair, or ``None`` if it fails the minimum gates.

    ``distinct`` = number of non-common tokens in the shared name.
    """
    if geo in ("mismatch", "unknown") or date_kind == "reject":
        return None
    if name_s < 0.78 and not (geo == "same_municipality" and date_kind == "match"):
        return None  # partial / swapped 2-token names only count with city AND date agreement
    strong_name = name_s >= 0.92
    muni = geo == "same_municipality"
    if strong_name and muni and date_kind == "match" and distinct >= 1:
        return TIER_EXACT
    if (
        name_s >= 0.78
        and geo in ("same_municipality", "same_province")
        and date_kind in ("match", "near")
        and (distinct >= 1 or (strong_name and muni))
    ):
        return TIER_PROBABLE
    if strong_name and muni and date_kind == "plausible" and distinct >= 2:
        return TIER_PROBABLE
    return TIER_WEAK


def score_pair(obit: Person, edict: Person) -> Candidate | None:
    nm = name_match(obit.tokens, edict.tokens)
    if nm is None:
        return None
    name_s, name_kind = nm
    geo = geo_match(obit.prov, obit.munis, edict.prov, edict.munis)
    date_kind, date_detail = date_check(obit.dod, edict.dod, edict.pub)
    distinct = distinctive_count(tuple(obit.tokset & edict.tokset))
    tier = classify_tier(name_s, geo, date_kind, distinct)
    if tier is None:
        return None
    rarity = 1.0 if distinct >= 2 else _RARITY[distinct]
    score = round(name_s * rarity * _GEO_F[geo] * _DATE_F[date_kind], 3)
    reason = f"name={name_kind};geo={geo};date={date_kind}"
    if date_detail:
        reason += f"({date_detail})"
    reason += f";distinct={distinct}"
    return Candidate(obit.lead_id, edict.lead_id, score, tier, reason)


def find_links(
    obits: list[Person], edicts: list[Person]
) -> tuple[list[Candidate], dict[str, int]]:
    """Mutually-unique links between obituary and edict persons.

    Returns ``(links, stats)``; ``stats['ambiguous']`` counts obituary leads that had several
    candidates (dropped) or whose single candidate was contested by another obituary.
    """
    index: dict[str, list[int]] = defaultdict(list)
    for i, e in enumerate(edicts):
        for t in e.tokset:
            index[t].append(i)

    by_obit: dict[int, list[Candidate]] = defaultdict(list)
    by_edict: dict[int, list[Candidate]] = defaultdict(list)
    for o in obits:
        shared: Counter[int] = Counter()
        for t in o.tokset:
            for i in index.get(t, ()):
                shared[i] += 1
        for i, n in shared.items():
            if n < 2:
                continue
            e = edicts[i]
            if e.lead_id == o.lead_id:
                continue
            c = score_pair(o, e)
            if c:
                by_obit[o.lead_id].append(c)
                by_edict[e.lead_id].append(c)

    links: list[Candidate] = []
    ambiguous = 0
    for cands in by_obit.values():
        if len(cands) != 1 or len(by_edict[cands[0].edict_id]) != 1:
            ambiguous += 1
            continue
        links.append(cands[0])
    return links, {"candidates": sum(len(v) for v in by_obit.values()), "ambiguous": ambiguous}


# ── DB glue ────────────────────────────────────────────────────────


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def _lead_kind(sources_json: str | None) -> str | None:
    try:
        sources = set(json.loads(sources_json or "[]"))
    except (ValueError, TypeError):
        return None
    if not sources:
        return None
    if sources & EDICT_LABELS:
        return "edict"
    if sources <= OBIT_LABELS:
        return "obit"
    return None


def _edict_publication_dates(conn: sqlite3.Connection) -> dict[int, date]:
    """lead_id -> earliest publication date of its BOE-N / Tablón edict."""
    marks = ",".join("?" * len(EDICT_DB_SOURCES))
    try:
        rows = _rows(
            conn,
            f"""SELECT le.lead_id AS lead_id, MIN(e.published_at) AS pub
                FROM lead_edicts le JOIN edicts e ON e.id = le.edict_id
                WHERE e.source IN ({marks}) AND e.published_at IS NOT NULL
                  AND e.published_at != ''
                GROUP BY le.lead_id""",
            EDICT_DB_SOURCES,
        )
    except sqlite3.OperationalError:
        return {}
    return {r["lead_id"]: d for r in rows if (d := _parse_date(r["pub"]))}


def load_people(conn: sqlite3.Connection) -> tuple[list[Person], list[Person]]:
    """Split leads into (obituary persons, edict persons) ready for matching."""
    pubs = _edict_publication_dates(conn)
    prov_cache: dict[tuple[str, str], str | None] = {}
    obits: list[Person] = []
    edicts: list[Person] = []
    leads = _rows(
        conn,
        "SELECT id, causante, localidad, region, date_of_death, fecha_fallecimiento,"
        " first_seen_at, sources FROM leads",
    )
    for r in leads:
        kind = _lead_kind(r["sources"])
        if kind is None or not is_valid_person_name(r["causante"]):
            continue
        toks = name_tokens(r["causante"])
        if len(set(toks)) < 2:
            continue
        loc, reg = r["localidad"] or "", r["region"] or ""
        key = (loc, reg)
        if key not in prov_cache:
            prov_cache[key] = (
                (resolve_province(loc, reg or None) or resolve_province(reg))
                if (loc or reg)
                else None
            )
        pub = pubs.get(r["id"]) or (_parse_date(r["first_seen_at"]) if kind == "edict" else None)
        p = Person(
            lead_id=r["id"],
            tokens=toks,
            tokset=frozenset(toks),
            prov=prov_cache[key],
            munis=_muni_keys(loc),
            # Defunciones stores the scrape date in date_of_death; only the parsed
            # fecha_fallecimiento is a real death date for those leads.
            dod=_parse_date(
                r["fecha_fallecimiento"] if "Defunciones" in (r["sources"] or "") else r["date_of_death"]
            ),
            pub=pub if kind == "edict" else None,
        )
        (obits if kind == "obit" else edicts).append(p)
    return obits, edicts


def _store_links(conn: sqlite3.Connection, links: list[Candidate]) -> dict[str, int]:
    """Make ``lead_links`` equal ``links`` (keeping created_at of surviving rows)."""
    existing = {
        (r["lead_id"], r["linked_lead_id"]): r
        for r in _rows(conn, "SELECT lead_id, linked_lead_id, score, tier, reason FROM lead_links")
    }
    wanted = {(c.obit_id, c.edict_id): c for c in links}
    removed = 0
    for key in set(existing) - set(wanted):
        conn.execute("DELETE FROM lead_links WHERE lead_id = ? AND linked_lead_id = ?", key)
        removed += 1
    for key, c in wanted.items():
        old = existing.get(key)
        if old is None:
            conn.execute(
                "INSERT INTO lead_links (lead_id, linked_lead_id, score, tier, reason)"
                " VALUES (?, ?, ?, ?, ?)",
                (c.obit_id, c.edict_id, c.score, c.tier, c.reason),
            )
        elif (old["score"], old["tier"], old["reason"]) != (c.score, c.tier, c.reason):
            conn.execute(
                "UPDATE lead_links SET score = ?, tier = ?, reason = ?"
                " WHERE lead_id = ? AND linked_lead_id = ?",
                (c.score, c.tier, c.reason, c.obit_id, c.edict_id),
            )
    return {"removed": removed}


# ── Using links ────────────────────────────────────────────────────


def apply_links(conn: sqlite3.Connection) -> dict[str, int]:
    """For exact/probable links: fill the edict lead's missing death date / heirs from the
    obituary and flag it ``obit_confirmed``. Never overwrites existing values; weak links are
    ignored. Idempotent."""
    stats = {"confirmed": 0, "dod_copied": 0, "heirs_copied": 0}
    marks = ",".join("?" * len(APPLY_TIERS))
    pairs = _rows(
        conn,
        f"""SELECT k.lead_id AS obit_id, k.linked_lead_id AS edict_id
            FROM lead_links k WHERE k.tier IN ({marks})""",
        APPLY_TIERS,
    )
    for p in pairs:
        obit = _rows(
            conn,
            "SELECT date_of_death, fecha_fallecimiento, heir_names_json, heir_name"
            " FROM leads WHERE id = ?",
            (p["obit_id"],),
        )
        edict = _rows(
            conn,
            "SELECT date_of_death, fecha_fallecimiento, heir_names_json, heir_name, obit_confirmed"
            " FROM leads WHERE id = ?",
            (p["edict_id"],),
        )
        if not obit or not edict:
            continue
        o, e = obit[0], edict[0]
        sets: dict[str, object] = {}
        if o["date_of_death"] and not e["date_of_death"]:
            dod = o["date_of_death"]
            days = compute_days_since_death(dod)
            sets.update(
                date_of_death=dod,
                days_since_death=days,
                urgency_phase=compute_urgency_phase(days),
                tax_deadline=compute_tax_deadline(dod),
            )
            if not e["fecha_fallecimiento"]:
                sets["fecha_fallecimiento"] = o["fecha_fallecimiento"] or dod
            stats["dod_copied"] += 1
        o_heirs = json.loads(o["heir_names_json"] or "[]")
        e_heirs = json.loads(e["heir_names_json"] or "[]")
        if o_heirs and not e_heirs:
            sets["heir_names_json"] = json.dumps(o_heirs)
            if not e["heir_name"]:
                sets["heir_name"] = o["heir_name"] or o_heirs[0]
            stats["heirs_copied"] += 1
        if not e["obit_confirmed"]:
            sets["obit_confirmed"] = 1
            stats["confirmed"] += 1
        if sets:
            cols = ", ".join(f"{c} = ?" for c in sets)
            conn.execute(
                f"UPDATE leads SET {cols}, last_updated_at = datetime('now') WHERE id = ?",
                (*sets.values(), p["edict_id"]),
            )
    return stats


# ── Expected edict window ──────────────────────────────────────────


def _percentile(sorted_vals: list[int], q: float) -> float:
    if not sorted_vals:
        raise ValueError("empty sample")
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def lag_percentiles(lags: list[int]) -> dict[str, float | int]:
    s = sorted(lags)
    out: dict[str, float | int] = {"n": len(s)}
    for q in (5, 10, 25, 50, 75, 90, 95):
        out[f"p{q}"] = round(_percentile(s, q / 100), 1) if s else float("nan")
    return out


def measure_edict_lags(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """Death -> edict publication lag samples (days, 0..MAX_LAG_DAYS).

    ``linked``: from exact/probable obituary<->edict pairs (obituary death date, the real
    early-signal lag). ``edict_only``: every BOE-N/Tablón lead whose edict text carries a death
    date (a proxy that needs no link, and the only one with volume while obituary coverage is
    young)."""
    pubs = _edict_publication_dates(conn)
    linked: list[int] = []
    marks = ",".join("?" * len(APPLY_TIERS))
    for r in _rows(
        conn,
        f"""SELECT k.linked_lead_id AS edict_id, o.date_of_death AS dod
            FROM lead_links k JOIN leads o ON o.id = k.lead_id
            WHERE k.tier IN ({marks})""",
        APPLY_TIERS,
    ):
        d, pub = _parse_date(r["dod"]), pubs.get(r["edict_id"])
        if d and pub and 0 <= (pub - d).days <= MAX_LAG_DAYS:
            linked.append((pub - d).days)
    edict_only: list[int] = []
    for r in _rows(
        conn, "SELECT id, date_of_death, sources FROM leads WHERE date_of_death != ''"
    ):
        if _lead_kind(r["sources"]) != "edict":
            continue
        d, pub = _parse_date(r["date_of_death"]), pubs.get(r["id"])
        if d and pub and 0 <= (pub - d).days <= MAX_LAG_DAYS:
            edict_only.append((pub - d).days)
    return {"linked": linked, "edict_only": edict_only}


def pick_lag_window(samples: dict[str, list[int]]) -> tuple[int, int, str]:
    """(P25 days, P75 days, basis) — linked pairs if enough, else edict-only proxy, else the
    measured default."""
    for basis in ("linked", "edict_only"):
        lags = samples.get(basis, [])
        if len(lags) >= MIN_LAG_SAMPLE:
            s = sorted(lags)
            return round(_percentile(s, 0.25)), round(_percentile(s, 0.75)), basis
    return (*DEFAULT_LAG_P25_P75, "default")


_MONTHS_ES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def format_edict_window(value: str | None) -> str:
    """'2027-03-01/2027-06-24' -> 'mar–jun 2027' (board label; '' for empty/garbled)."""
    if not value or "/" not in value:
        return ""
    a, b = (_parse_date(x) for x in value.split("/", 1))
    if not a or not b:
        return ""
    if a.year == b.year:
        label = f"{_MONTHS_ES[a.month - 1]}–{_MONTHS_ES[b.month - 1]} {b.year}"
        return f"{_MONTHS_ES[a.month - 1]} {a.year}" if a.month == b.month else label
    return f"{_MONTHS_ES[a.month - 1]} {a.year}–{_MONTHS_ES[b.month - 1]} {b.year}"


def compute_expected_windows(
    conn: sqlite3.Connection, *, today: date | None = None, lag: tuple[int, int] | None = None
) -> dict[str, int]:
    """Set ``leads.expected_edict_window`` ("start/end" ISO dates) on obituary leads that have
    no exact/probable edict link yet; clear it on the ones that do (the edict is out) and on
    obits whose death is older than MAX_LAG_DAYS.

    The window is CONDITIONAL on an abintestato edict being published at all — most deaths
    never produce one."""
    today = today or datetime.now(UTC).date()
    lo, hi = lag or DEFAULT_LAG_P25_P75
    marks = ",".join("?" * len(APPLY_TIERS))
    linked = {
        r["lead_id"]
        for r in _rows(
            conn, f"SELECT lead_id FROM lead_links WHERE tier IN ({marks})", APPLY_TIERS
        )
    }
    stats = {"set": 0, "cleared": 0}
    for r in _rows(
        conn,
        "SELECT id, date_of_death, sources, expected_edict_window FROM leads"
        " WHERE date_of_death != '' OR expected_edict_window != ''",
    ):
        if _lead_kind(r["sources"]) != "obit":
            continue
        dod = _parse_date(r["date_of_death"])
        new = ""
        if dod and r["id"] not in linked and 0 <= (today - dod).days <= MAX_LAG_DAYS:
            new = f"{dod + timedelta(days=lo)}/{dod + timedelta(days=hi)}"
        if new != (r["expected_edict_window"] or ""):
            conn.execute("UPDATE leads SET expected_edict_window = ? WHERE id = ?", (new, r["id"]))
            stats["set" if new else "cleared"] += 1
    return stats


# ── Entry point ────────────────────────────────────────────────────


def run_linking(conn: sqlite3.Connection, *, today: date | None = None) -> dict:
    """Recompute obituary<->edict links, apply exact/probable ones, refresh expected edict
    windows. Idempotent; never raises on empty data. Commits once at the end."""
    init_links_schema(conn)
    obits, edicts = load_people(conn)
    links, fstats = find_links(obits, edicts)
    store = _store_links(conn, links)
    applied = apply_links(conn)
    samples = measure_edict_lags(conn)
    lo, hi, basis = pick_lag_window(samples)
    windows = compute_expected_windows(conn, today=today, lag=(lo, hi))
    conn.commit()
    by_tier = Counter(c.tier for c in links)
    stats = {
        "obit_leads": len(obits),
        "edict_leads": len(edicts),
        "links": {t: by_tier.get(t, 0) for t in (TIER_EXACT, TIER_PROBABLE, TIER_WEAK)},
        "candidates": fstats["candidates"],
        "ambiguous": fstats["ambiguous"],
        "links_removed": store["removed"],
        "applied": applied,
        "windows": windows,
        "lag_basis": basis,
        "lag_p25_p75": (lo, hi),
    }
    logger.info("Linking: %s", stats)
    return stats
