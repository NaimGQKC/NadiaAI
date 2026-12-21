"""Deterministic field extraction from BOE edict text.

Why deterministic (not the LLM): BOE judicial (TEJU) and notarial (BOE-N) edicts
are templated — the justice system and the Notariado emit fixed labelled fields
(`ÓRGANO JUDICIAL`, `Teléfono:`, `PROCEDIMIENTO Número:`, `NOTARÍA DE …`). A regex
reads them exactly and for free, with no hallucination risk — strictly better than
spending extraction tokens here. The LLM stays for the *prose* an edict body can
contain (heir relationships, free-text domiciles); this module handles the
structured shell around it.

What it unlocks (the actionability gap these fields close):
  * TEJU judicial edicts named a court + phone + email + procedure number in every
    record, but the pipeline captured none of it (the field label is "Tribunal de
    Instancia", never the literal word "Juzgado", so the old `juzgado` scrape was
    0% on TEJU). That's the reachable handling office for 400+ herencia-yacente
    leads.
  * TEJU `DESTINATARIOS` blocks sometimes name the actual interested parties /
    heirs (with a partial NIF) alongside the "herencia yacente de <causante>"
    label — real named heirs the LLM heir-extraction was missing.
  * BOE-N notarial edicts occasionally landed with an empty `causante`; the name is
    always in the "Declaración de herederos ab intestato de <name>" title.

The text passed in is whatever `scrapers.boe.extract_pdf_text` returns (clean
UTF-8). All parsers are pure functions of that string so they unit-test without a
network or DB.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3

from nadia_ai.utils.names import clean_name_list, is_valid_person_name

logger = logging.getLogger("nadia_ai.edict_parse")


def _collapse(text: str | None) -> str:
    """Flatten the PDF's hard-wrapped lines into one searchable string."""
    return " ".join((text or "").split())


def _days_from_plazo(plazo: str) -> int | None:
    """'veinte días' / '5 días' → integer days, for the edict-window clock.

    The publication→claim deadline varies by edict (5, 20, 30 days…); the merge
    clock uses a flat 30d proxy, but when the text states the real term we can do
    better. Returns None if unparseable."""
    if not plazo:
        return None
    plazo = plazo.lower()
    m = re.search(r"(\d+)", plazo)
    if m:
        return int(m.group(1))
    words = {
        "cinco": 5, "diez": 10, "quince": 15, "veinte": 20,
        "treinta": 30, "dos meses": 60, "un mes": 30,
    }
    for w, n in words.items():
        if w in plazo:
            return n
    return None


# ── BOE-TEJU (judicial edictos) ────────────────────────────────────────────

# The TEJU template puts the handling office in a labelled header. The field is
# "Sección Civil … del Tribunal de Instancia de <city>", never "Juzgado", which is
# why the original `juzgado`-keyed scrape captured 0% of it.
_TEJU_COURT = re.compile(r"(?i)RGANO JUDICIAL\s+(.+?)\s+(?:Plaza\s+n|Direcci)")
_TEJU_PHONE = re.compile(r"(?i)Tel[eé]fono:?\s*([0-9]{6,9})")
_TEJU_EMAIL = re.compile(r"(?i)Correo\s+electr[oó]nico:?\s*([^\s]+@[^\s]+)")
_TEJU_PROC = re.compile(r"(?i)PROCEDIMIENTO.*?N[uú]mero:?\s*([0-9]{1,7}/[0-9]{4})")
_TEJU_PLAZO = re.compile(r"(?i)Plazo:?\s*([a-zñáéíóú0-9 ]+?d[ií]as)")
_TEJU_NIF = re.compile(r"-\s*NIF/NIE")
_CAP_TOKEN = re.compile(r"[A-ZÑÁÉÍÓÚ][A-Za-zñÑáéíóúÁÉÍÓÚ.'-]*")
_HY_DE = re.compile(
    r"(?i)herencia\s+yacente\s+(?:y\s+herederos\s+desconocidos\s+)?de\s+"
    r"([A-Za-zñÑáéíóúÁÉÍÓÚ .'-]{4,55}?)(?:\s+Se\s+hace\s+saber|\s*-\s*NIF|$)"
)
# Connector/boilerplate tokens that are never part of a person's name.
_NAME_STOP = {"HERENCIA", "YACENTE", "HEREDEROS", "DESCONOCIDOS", "DE", "Y", "DESTINATARIOS"}


def _extract_destinatarios(block: str) -> tuple[list[str], str]:
    """Split a TEJU DESTINATARIOS block into (named living parties, causante).

    Each addressee carries its own "- NIF/NIE". The hard case is that names run
    together with no delimiter and a "HERENCIA YACENTE DE <causante>" label can sit
    between two real parties. Heuristic: for each NIF marker, look at the capitalised
    tokens immediately before it. If "HERENCIA"/"YACENTE" is within that short
    window the addressee is the estate itself (→ causante); otherwise the last few
    tokens are a living party (→ heir). Capping at 4 trailing tokens keeps an
    adjacent label/causante name from bleeding into the party.
    """
    parties: list[str] = []
    causante = ""
    for m in _TEJU_NIF.finditer(block):
        words = _CAP_TOKEN.findall(block[: m.start()])
        if not words:
            continue
        window = words[-6:]
        if any(w.upper() in ("HERENCIA", "YACENTE") for w in window):
            # Estate addressee: the causante's name follows the YACENTE/DE marker.
            tail = [w for w in window if w.upper() not in _NAME_STOP]
            cand = " ".join(tail[-4:]).title()
            if not causante and is_valid_person_name(cand):
                causante = cand
        else:
            cand = " ".join(words[-4:]).title()
            if is_valid_person_name(cand):
                parties.append(cand)
    return clean_name_list(parties), causante


def parse_teju_edict(text: str) -> dict:
    """Extract the handling court, its contact, the procedure number and any named
    interested parties from a BOE judicial edict.

    Returns a dict with keys: court, phone, email, procedure, plazo_days,
    parties (named heirs/interested parties — may be empty), causante (parsed from
    the 'herencia yacente de …' label, for backfilling an empty DB value). Missing
    fields are '' or [] / None so callers can COALESCE without clobbering.
    """
    t = _collapse(text)
    out: dict = {
        "court": "", "phone": "", "email": "", "procedure": "",
        "plazo_days": None, "parties": [], "causante": "",
    }
    if not t:
        return out

    m = _TEJU_COURT.search(t)
    if m:
        out["court"] = m.group(1).strip(" .")
    m = _TEJU_PHONE.search(t)
    if m:
        out["phone"] = m.group(1)
    m = _TEJU_EMAIL.search(t)
    if m:
        out["email"] = m.group(1).rstrip(". ")
    m = _TEJU_PROC.search(t)
    if m:
        out["procedure"] = m.group(1)
    m = _TEJU_PLAZO.search(t)
    if m:
        out["plazo_days"] = _days_from_plazo(m.group(1))

    # DESTINATARIOS block: between the header and "Se hace saber …".
    i = t.find("DESTINATARIOS")
    block = ""
    if i >= 0:
        j = t.find("Se hace saber", i)
        block = t[i + len("DESTINATARIOS") : j if j > 0 else i + 400]

    out["parties"], out["causante"] = _extract_destinatarios(block)
    if not out["causante"]:
        m = _HY_DE.search(block or t)
        if m and is_valid_person_name(m.group(1).strip().title()):
            out["causante"] = m.group(1).strip().title()
    return out


# ── BOE-N (notarial declaración de herederos) ──────────────────────────────

_NOT_NOTARY = re.compile(r"(?i)NOTAR[IÍ]A\s+DE\s+(.+?)\s+(?:DE\s+[A-ZÑÁÉÍÓÚ].+?\.\s|\.\s*Anuncio)")
_NOT_CAUSANTE = re.compile(
    r"(?i)declaraci[oó]n\s+de\s+herederos\s+ab\s*intestato\s+de\s+"
    r"(?:don |do[ñn]a |d\.\s*|d[ªº]\.\s*)?([A-Za-zñÑáéíóúÁÉÍÓÚ .'-]{5,60}?)[,.]"
)

# Deceased name, wherever the notary phrases it. The single "declaración de herederos
# abintestato de <NAME>," pattern above only covers one template, so ~2/3 of notices
# that DO state the deceased's street came out nameless. Cues seen in real BOE-N:
#   "relativa al difunto DON TOMAS ORELLANA LOPEZ, con DNI…"
#   "declaración de herederos AB-INTESTATO de don Ángel Dieste Lobera, que falleció…"
#   "Herederos Abintestato del finado DON JOSÉ DE LA FUENTE JIMÉNEZ, nacido en…"
#   "Declaración de Herederos Ab Intestato de Julio Fernández Reyes, con DNI número…"
#   "Que Doña Silvia De Los Angeles De La Puente Gallardo, nacida en Madrid…"
_NAME_CHARS = r"[A-Za-zñÑáéíóúÁÉÍÓÚüÜçÇ'.-]+"
_NAME_RUN = rf"({_NAME_CHARS}(?:\s+(?:de|del|la|las|los|y|i|[A-Za-zñÑáéíóúÁÉÍÓÚüÜçÇ'.-]+)){{1,7}}?)"
_HON = r"(?:don\s+|do[ñn]a\s+|d\.\s*|d[ªº]\.\s*|dña\.?\s+)?"
_AFTER = (
    r"\s*(?:\(|,|;|\.\s|\s(?:con\s+(?:DNI|NIF|D\.N\.I)|titular\s+del|nacid[oa]|hij[oa]\s+de|que\s+falleci|"
    r"falleci|vecin[oa]|natural\s+de|viud[oa]|solter[oa]|casad[oa]|de\s+estado|en\s+estado)\b)"
)
_CAUSANTE_CUES = [
    re.compile(rf"(?i)\b(?:relativa\s+al?\s+(?:difunt[oa]|causante|finad[oa])|del?\s+(?:difunt[oa]|finad[oa]|causante)|"
               rf"herederos\s+ab[\s-]*intest(?:ato|ado)\s+(?:de\s+colaterales\s+de|del|de)(?:\s+(?:difunt[oa]|finad[oa]|causante))?|"
               rf"ab[\s-]*intest(?:ato|ado)\s+(?:de\s+colaterales\s+de|del|de)|declaraci[oó]n\s+de\s+herederos\s+(?:de|del))\s+{_HON}{_NAME_RUN}(?={_AFTER})"),
    re.compile(rf"(?i)\bque\s+{_HON}{_NAME_RUN}(?=,\s*(?:nacid[oa]|con\s+DNI|hij[oa]))"),
    # Last resort: an honorific + name followed by birth ("nacido en…"): requesters and
    # heirs are not introduced with a birthplace, the deceased is. `con DNI` alone is
    # excluded here because the requesting heir is also written "Don X, con DNI …".
    re.compile(rf"(?i)\b(?:don|do[ñn]a|dña\.?|d\.)\s+{_NAME_RUN}\s*[,(]?\s*(?=(?:nacid[oa]|falleci\w*)\b)"),
    # "… ABINTESTATO de su padre DON JULIÁN PEREA MUÑOZ fallecido el …"
    re.compile(
        r"(?i)\bde\s+su\s+(?:padre|madre|hij[oa]|espos[oa]|marido|mujer|herman[oa]|t[ií][oa]|"
        r"sobrin[oa]|abuel[oa]|prim[oa]|pareja|cu[ñn]ad[oa])(?:\s+de\s+doble\s+v[ií]nculo)?\s+"
        rf"{_HON}{_NAME_RUN}(?=\s*[,(]?\s*(?:falleci|nacid|con\s+DNI|titular|vecin))"
    ),
]
_MONTHS = {m: i for i, m in enumerate(
    ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
     "septiembre", "octubre", "noviembre", "diciembre"], 1)}
_MONTHS["setiembre"] = 9
_DEATH_DATE = re.compile(
    r"(?i)falleci\w*(?:(?!nacid|protocolo|notar)[^.]){0,160}?\bel\s+(?:d[ií]a\s+)?(\d{1,2})\s+de\s+([a-zñ]+)\s+de\s+(\d{1,2}\.?\d{3}|\d{4})")


def parse_death_date(text: str, name: str = "") -> str:
    """ISO date from "falleció … el día 17 de septiembre de 2026" (digits only; the
    spelled-out "veintinueve de mayo de mil novecientos…" form is left to the LLM).

    Edicts also give the death dates of relatives ("su hijo … falleció en La Habana el 21
    de noviembre de 2004"). With `name`, the search starts at the deceased's name and
    skips any match that follows "su hijo/hermano/esposa…"; without it the first match
    is used."""
    t = _collapse(text)
    if name:
        i = t.lower().find(name.split()[0].lower() + " " + name.split()[-1].lower()) if len(name.split()) > 1 else -1
        if i < 0:
            nm = re.compile(r"(?i)" + r"[\s-]+".join(re.escape(w) for w in re.split(r"[\s-]+", name.strip())))
            m0 = nm.search(t)
            i = m0.start() if m0 else -1
        if i >= 0:
            t = t[i:]
    for m in _DEATH_DATE.finditer(t):
        before = t[max(0, m.start() - 90) : m.start()]
        if re.search(r"(?i)\b(?:su|sus)\s+(?:hij[oa]s?|herman[oa]s?|espos[oa]|marido|mujer|padre|madre|c[oó]nyuge)\b|prefallecid|"
                     r"hermano\s+fallecido", before):
            continue
        mon = _MONTHS.get(m.group(2).lower())
        if not mon:
            continue
        try:
            return f"{int(m.group(3).replace('.', '')):04d}-{mon:02d}-{int(m.group(1)):02d}"
        except ValueError:
            continue
    return ""


def parse_causante_body(text: str) -> str:
    """Deceased's name from the body of a notarial edict, '' when no cue matches or the
    capture doesn't look like a person name."""
    t = _collapse(text)
    for pat in _CAUSANTE_CUES:
        for m in pat.finditer(t):
            cand = m.group(1).strip(" ,.;")
            cand = re.sub(r"(?i)\s+titular\b.*$", "", cand)
            cand = re.sub(r"(?i)\s+(?:yo|notario|que|en|el|la|con|y)$", "", cand)
            if re.search(r"(?i)\b(?:conformidad|art|art[ií]culo|ley|notar\w*|documento|procedimiento|expediente|protocolo|"
                         r"herederos|herencia|acta|requerimiento)\b", cand):
                continue
            cand = re.sub(r"(?i)^(?:don|do[ñn]a|dña)\.?\s+", "", cand)
            if cand.isupper() or cand.islower():
                cand = cand.title()
            cand = re.sub(r"\b(De|Del|La|Las|Los|Y)\b", lambda x: x.group(1).lower(), cand)
            if is_valid_person_name(cand):
                return cand
    return ""

_NOT_HEIR = re.compile(
    r"(?i)por\s+su\s+\w+\s+(?:don |do[ñn]a |d\.\s*|d[ªº]\.\s*)([A-Za-zñÑáéíóúÁÉÍÓÚ .'-]{5,60}?)\s+se\s+"
)
_NOT_PROTO = re.compile(r"(?i)n[uú]mero\s+([0-9]{1,6})\s+de\s+mi\s+protocolo")
_NOT_DOMICILE = re.compile(r"(?i)[uú]ltimo\s+domicilio\s+en\s+([A-Za-zñÑáéíóúÁÉÍÓÚ ()-]{3,60}?)[,.]")

# Street-level last domicile. The deceased's own address is the single most useful
# fact in a notarial edict (it is what a registry/Catastro lookup needs), but the
# city-only `_NOT_DOMICILE` above stops at the first comma and drops the street and
# number. Real wordings seen in BOE-N:
#   "último domicilio en la calle Peña Santa de Enol, nº 6, 8º C, falleció…"
#   "último domicilio en Logroño (La Rioja), en la Calle Villamediana 28, planta 6ª"
#   "último domicilio sito en Avenida Marítima, número 25, 4º piso, puerta 403"
#   "último domicilio en Llíria (Valencia), calle Sant Pasqual Bailón, número 9, B"
_DOM_CLAUSE = re.compile(r"(?i)[uú]ltimo\s+domicilio\b(?P<rest>.{0,220})")
_STREET_NUM = re.compile(
    r"(?i)\b(?P<via>calle|c/|avenida|avda\.?|av\.|paseo|plaza|pza\.?|camino|carretera|ctra\.?|"
    r"ronda|traves[ií]a|urbanizaci[oó]n|glorieta|pasaje|barrio)\s+"
    r"(?P<name>[A-Za-zñÑáéíóúÁÉÍÓÚüÜçÇ'.\- ]{2,60}?)\s*,?\s*"
    r"(?:(?:n[uú]mero|n[uú]m\.?|n[º°o]\.?)\s*)?(?P<num>\d{1,4})\b"
)


def parse_domicile_street(text: str) -> str:
    """Return 'Calle Nombre N' from the deceased's last-domicile clause, or ''.

    Only the clause after "último domicilio" is searched, so the notary's own office
    address (which also appears in every notarial edict) is never returned. Floor,
    door and stair are dropped: registry/Catastro lookups key on street + number."""
    t = _collapse(text)
    m = _DOM_CLAUSE.search(t)
    if not m:
        return ""
    rest = m.group("rest")
    # Stop at the end of the sentence so a following notary-office address is never
    # picked up (abbreviation dots like "Avda." / "nº." are not sentence ends).
    for e in re.finditer(r"([^\s.]+)\.\s+(?=[A-ZÁÉÍÓÚÑ])", rest):
        if e.group(1).lower() not in {"avda", "av", "ctra", "pza", "c", "n", "núm", "num", "nº", "pl", "ps", "urb"}:
            rest = rest[: e.start() + len(e.group(1))]
            break
    s = _STREET_NUM.search(rest)
    if not s:
        return ""
    name = re.sub(r"^(?:la\s+|el\s+)", "", s.group("name").strip(" ,."), flags=re.IGNORECASE)
    via = s.group("via").rstrip(".").capitalize()
    return f"{via} {name} {s.group('num')}"



_UNIT_TOK = (
    r"(?:planta|piso|puerta|esc(?:alera)?\.?|portal|bloque|bajo|entresuelo|[aá]tico|derecha|izquierda|centro|"
    r"dcha\.?|izda\.?|\d{1,2}\s?[ºª°o]\.?(?:\s?[A-Za-z]\b)?|\d{1,2}\s?[A-Z]\b|[A-Z]\b|\d{1,3}\b)"
)
_UNIT_RUN = re.compile(rf"(?i)^((?:\s*,?\s*(?:{_UNIT_TOK}))+)")


def clean_domicile_city(raw: str) -> str:
    """'Logroño (La Rioja)' -> 'Logroño'; '' for non-places ("esta última localidad")."""
    c = re.sub(r"\(.*?\)", "", raw or "")
    c = re.sub(r"(?i)^(?:la\s+poblaci[oó]n\s+de|el\s+t[eé]rmino\s+municipal\s+de|el\s+municipio\s+de|la\s+ciudad\s+de|la\s+localidad\s+de)\s+", "", c)
    c = re.sub(r"^\d{5}[\s-]*", "", c).strip(" ,.-")
    if not c or re.search(r"(?i)\b(?:esta|misma|[uú]ltima|localidad|poblaci[oó]n|residencia|calle|avenida|plaza)\b", c):
        return ""
    return c


def parse_domicile_unit(text: str) -> str:
    """Floor/door that follows the street number in the last-domicile clause
    ("planta 4ª, puerta E", "4º piso, puerta 403"). The registry's address search is per
    unit for flats, so dropping it (as `parse_domicile_street` does) loses information."""
    t = _collapse(text)
    m = _DOM_CLAUSE.search(t)
    if not m:
        return ""
    rest = m.group("rest")
    s = _STREET_NUM.search(rest)
    if not s:
        return ""
    tail = rest[s.end():]
    # stop at the end of the clause
    tail = re.split(r"(?i)[.;]\s|\s(?:el\s+d[ií]a|falleci|siendo|con\s+fecha|y\s+que|en\s+estado)\b", tail)[0]
    u = _UNIT_RUN.match(tail)
    if not u:
        return ""
    unit = re.sub(r"\s+", " ", u.group(1)).strip(" ,")
    return unit if re.search(r"(?i)(planta|piso|puerta|bajo|[aá]tico|\d\s?[ºª°o]|esc|portal|izq|dch|dcha|derecha|izquierda)", unit) else ""


_ID_AFTER_NAME = re.compile(
    r"(?i)(?:D\.?\s?N\.?\s?I\.?|N\.?\s?I\.?\s?F\.?|Documento\s+Nacional\s+de\s+Identidad)[^\d*]{0,30}?"
    r"([XYZ]?\d[\d.]{6,10}\s?-?\s?[A-Z])"
)


def parse_causante_id(text: str, name: str) -> str:
    """The deceased's full DNI/NIE when the edict prints it right after their FULL name
    (masked IDs are ignored). Matching the whole name matters: a requesting relative
    often shares the first name and a surname ("Javier Cosío González, con NIF …" is
    the requester of "Javier Cosío Mazón"'s estate). Normalised: no dots/dashes/spaces."""
    if not name or len(name.split()) < 2:
        return ""
    t = _collapse(text)
    name_re = re.compile(r"(?i)" + r"[\s-]+".join(re.escape(w) for w in re.split(r"[\s-]+", name.strip())))
    for nm in name_re.finditer(t):
        window = t[nm.end() : nm.end() + 130]
        m = _ID_AFTER_NAME.search(window)
        if not m:
            continue
        # Another person introduced between the name and the ID means the ID is theirs.
        if re.search(r"(?i)\b(?:don|do[ñn]a|requerimiento|instancia|su\s+(?:hij|espos|herman|sobrin|madre|padre|abuel))",
                     window[: m.start()]):
            continue
        v = re.sub(r"[\s.\-]", "", m.group(1)).upper()
        if re.fullmatch(r"[XYZ]?\d{7,8}[A-Z]", v):
            return v
    return ""


# Bump when parse_notaria_edict gains fields, so already-processed leads are re-read once.
EDICT_PARSE_VERSION = 2

_NOT_OFFICE = re.compile(r"(?i)despacho\s+profesional\s+sito\s+en\s+(.+?)[,.](?:\s+a\s+fin|\s+de\s+[A-Z])")


def parse_notaria_edict(text: str) -> dict:
    """Extract notary, causante, the requesting heir, último domicilio, protocol and
    the notary's office from a BOE-N notarial edict. All fields '' when absent."""
    t = _collapse(text)
    out = {"notary": "", "causante": "", "heir": "", "domicile": "", "street": "", "unit": "", "causante_id": "", "protocol": "", "office": "", "death_date": ""}
    if not t:
        return out
    m = _NOT_NOTARY.search(t)
    if m:
        out["notary"] = m.group(1).strip(" .")
    m = _NOT_CAUSANTE.search(t)
    if m and is_valid_person_name(m.group(1).strip().title()):
        out["causante"] = m.group(1).strip().title()
    if not out["causante"]:
        out["causante"] = parse_causante_body(t)
    out["death_date"] = parse_death_date(t, out["causante"])
    m = _NOT_HEIR.search(t)
    if m and is_valid_person_name(m.group(1).strip().title()):
        out["heir"] = m.group(1).strip().title()
    m = _NOT_DOMICILE.search(t)
    if m:
        out["domicile"] = clean_domicile_city(m.group(1))
    out["street"] = parse_domicile_street(t)
    out["unit"] = parse_domicile_unit(t) if out["street"] else ""
    out["causante_id"] = parse_causante_id(t, out["causante"])
    m = _NOT_PROTO.search(t)
    if m:
        out["protocol"] = m.group(1)
    m = _NOT_OFFICE.search(t)
    if m:
        out["office"] = m.group(1).strip()
    return out


# ── Backfill ───────────────────────────────────────────────────────────────


def backfill_edict_contacts(conn: sqlite3.Connection, limit: int | None = None) -> dict:
    """Re-read the source PDFs of judicial/notarial leads and fill the structured
    contact fields the LLM pass leaves blank: the handling office (court/notary), its
    phone/email, the procedure number, and any named interested parties.

    Idempotent and additive — only writes a field that is currently empty (COALESCE
    semantics), so it can run every pipeline pass and never clobbers richer data.
    Returns counts. Network-bound (one PDF fetch per lead), so `limit` caps a pass.
    """
    from nadia_ai.merge import (
        compute_days_since_death,
        compute_tier,
        compute_tax_deadline,
        compute_urgency_phase,
        normalize_address,
    )
    from nadia_ai.scrapers.boe import extract_pdf_text

    conn.row_factory = sqlite3.Row
    # Leads whose office contact hasn't been resolved yet. `contact_source` marks a
    # lead as office-enriched so re-runs skip it.
    q = f"""
        SELECT id, subsource, causante, heir_name, heir_names_json, source_urls
        FROM leads
        WHERE subsource IN ('BOE-TEJU', 'BOE-N', 'BOE-V.B')
          AND (contact_source IS NULL OR contact_source NOT IN ('juzgado', 'notaria')
               OR (subsource = 'BOE-N' AND COALESCE(edict_parse_v, 0) < {EDICT_PARSE_VERSION}))
          AND source_urls LIKE '%boe.es%'
        ORDER BY first_seen_at DESC
    """
    if limit:
        q += f" LIMIT {int(limit)}"
    leads = conn.execute(q).fetchall()

    stats = {"scanned": 0, "office": 0, "phone": 0, "heirs_added": 0, "causante_filled": 0}
    for lead in leads:
        urls = json.loads(lead["source_urls"] or "[]")
        url = next((u for u in urls if "boe.es" in u), None)
        if not url:
            continue
        text = extract_pdf_text(url)
        if not text:
            continue
        stats["scanned"] += 1

        is_notarial = lead["subsource"] == "BOE-N"
        parsed = parse_notaria_edict(text) if is_notarial else parse_teju_edict(text)
        office = parsed.get("notary") if is_notarial else parsed.get("court")
        source = "notaria" if is_notarial else "juzgado"
        phone = "" if is_notarial else parsed.get("phone", "")
        email = "" if is_notarial else parsed.get("email", "")
        procedure = parsed.get("protocol", "") if is_notarial else parsed.get("procedure", "")

        # Named parties/heir: TEJU `parties`, BOE-N single `heir`.
        new_heirs = parsed.get("parties", []) if not is_notarial else (
            [parsed["heir"]] if parsed.get("heir") else []
        )
        existing_heirs = json.loads(lead["heir_names_json"] or "[]")
        merged_heirs = clean_name_list(existing_heirs + new_heirs)
        heir_added = len(merged_heirs) > len(existing_heirs)

        causante_fill = parsed.get("causante", "") if not (lead["causante"] or "").strip() else ""
        street = parsed.get("street", "") if is_notarial else ""
        death_date = parsed.get("death_date", "") if is_notarial else ""
        unit = parsed.get("unit", "") if is_notarial else ""
        dom_city = parsed.get("domicile", "") if (is_notarial and street) else ""
        causante_id = parsed.get("causante_id", "") if is_notarial else ""
        days = compute_days_since_death(death_date) if death_date else None

        if not office and not phone and not heir_added and not causante_fill and not street and not death_date and not causante_id:
            # Nothing parseable — still mark scanned so we don't refetch forever.
            conn.execute(
                "UPDATE leads SET contact_source = COALESCE(NULLIF(contact_source,''), ?), "
                "edict_parse_v = ? WHERE id = ?",
                (source, EDICT_PARSE_VERSION, lead["id"]),
            )
            conn.commit()
            continue

        conn.execute(
            """
            UPDATE leads SET
                juzgado = COALESCE(NULLIF(juzgado, ''), ?),
                contact_phone = COALESCE(NULLIF(contact_phone, ''), ?),
                contact_email = COALESCE(NULLIF(contact_email, ''), ?),
                contact_source = ?,
                edict_parse_v = ?,
                contact_confidence = COALESCE(NULLIF(contact_confidence, ''), 'oficina'),
                contact_source_url = COALESCE(NULLIF(contact_source_url, ''), ?),
                procedimiento = COALESCE(NULLIF(procedimiento, ''), ?),
                causante = COALESCE(NULLIF(causante, ''), ?),
                direccion = COALESCE(NULLIF(direccion, ''), NULLIF(?, '')),
                nif = COALESCE(NULLIF(nif, ''), NULLIF(?, '')),
                localidad = COALESCE(NULLIF(?, ''), localidad),
                address_norm = COALESCE(NULLIF(address_norm, ''), ?),
                fecha_fallecimiento = COALESCE(NULLIF(fecha_fallecimiento, ''), ?),
                date_of_death = COALESCE(NULLIF(date_of_death, ''), ?),
                days_since_death = COALESCE(days_since_death, ?),
                urgency_phase = COALESCE(NULLIF(?, ''), urgency_phase),
                tax_deadline = COALESCE(NULLIF(tax_deadline, ''), NULLIF(?, '')),
                heir_names_json = ?,
                heir_name = COALESCE(NULLIF(heir_name, ''), ?),
                last_updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                office or "",
                phone or "",
                email or "",
                source,
                EDICT_PARSE_VERSION,
                url,
                procedure or "",
                causante_fill or "",
                (f"{street}, {unit}" if unit else street) or "",
                causante_id,
                dom_city,
                normalize_address(street) if street else None,
                death_date,
                death_date,
                days,
                compute_urgency_phase(days) if days is not None else "",
                compute_tax_deadline(death_date) if death_date else "",
                json.dumps(merged_heirs),
                merged_heirs[0] if merged_heirs else "",
                lead["id"],
            ),
        )
        # The update may have added a name, street or death date, which is exactly what
        # the tier is computed from, so re-tier (merge only tiers at scrape time).
        if causante_fill or street or death_date:
            cur = conn.execute(
                "SELECT sources, causante, direccion, days_since_death FROM leads WHERE id = ?",
                (lead["id"],),
            ).fetchone()
            if cur:
                conn.execute(
                    "UPDATE leads SET tier = ? WHERE id = ?",
                    (compute_tier(dict(cur)), lead["id"]),
                )
        conn.commit()
        if office:
            stats["office"] += 1
        if phone:
            stats["phone"] += 1
        if heir_added:
            stats["heirs_added"] += 1
        if causante_fill:
            stats["causante_filled"] += 1
        if street:
            stats["street"] = stats.get("street", 0) + 1

    logger.info(
        "Edict-contact backfill: scanned %d, office %d, phone %d, heirs+ %d, causante+ %d",
        stats["scanned"], stats["office"], stats["phone"], stats["heirs_added"], stats["causante_filled"],
    )
    return stats
