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

import datetime
import json
import logging
import re
import sqlite3
import time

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
_HON_REQ_ = r"(?:don\s+|do[ñn]a\s+|d\.\s*|d[ªº]\.\s*|dña\.?\s+)"
_AFTER = (
    r"\s*(?:\(|,|;|\.\s|\s(?:con\s+(?:DNI|NIF|D\.N\.I)|titular\s+del|nacid[oa]|hij[oa]\s+de|que\s+falleci|"
    r"falleci|vecin[oa]|natural\s+de|viud[oa]|solter[oa]|casad[oa]|de\s+estado|en\s+estado)\b)"
)
_CAUSANTE_CUES = [
    re.compile(rf"(?i)\b(?:relativa\s+al?\s+(?:difunt[oa]|causante|finad[oa])|(?:del?\s*|de\s+la\s+)(?:difunt[oa]|finad[oa]|causante)|"
               rf"herederos\s+ab[\s-]*intest(?:ato|ado)\s+(?:de\s+colaterales\s+de|del|de)(?:\s+(?:difunt[oa]|finad[oa]|causante))?|"
               rf"ab[\s-]*intest(?:ato|ado)\s+(?:de\s+colaterales\s+de|del|de)|declaraci[oó]n\s+de\s+herederos\s+(?:de|del))\s+{_HON}{_NAME_RUN}(?={_AFTER})"),
    # "… con motivo del fallecimiento de Don Jesús Fernando Villoria Trasmonte, acaecido en …"
    re.compile(rf"(?i)\b(?:fallecimiento|defunci[oó]n|muerte)\s+(?:de|del)\s+{_HON}{_NAME_RUN}"
               rf"(?={_AFTER}|\s+(?:acaecid|ocurrid|producid))"),
    # "… acreditar quienes son los herederos de DOÑA CAROLE ANN HARDY. Que, dicha causante …"
    re.compile(rf"(?i)\bherederos\s+(?:ab[\s-]*intest(?:ato|ado)\s+)?de(?:l)?\s+{_HON_REQ_}{_NAME_RUN}(?={_AFTER})"),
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
# Spelled-out dates ("el diecinueve de febrero de mil novecientos noventa y ocho") are as
# common as digits in notarial edicts (≈half of the notices that state a death date), and
# OCR'd Tablón scans drop accents ("veintiseis"), so numbers are matched accent-insensitively.
_NUM_WORDS = {
    "un": 1, "uno": 1, "una": 1, "primero": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "once": 11, "doce": 12,
    "trece": 13, "catorce": 14, "quince": 15, "dieciseis": 16, "diecisiete": 17,
    "dieciocho": 18, "diecinueve": 19, "veinte": 20, "veintiun": 21, "veintiuno": 21,
    "veintiuna": 21, "veintidos": 22, "veintitres": 23, "veinticuatro": 24,
    "veinticinco": 25, "veintiseis": 26, "veintisiete": 27, "veintiocho": 28,
    "veintinueve": 29, "treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60,
    "setenta": 70, "ochenta": 80, "noventa": 90, "cien": 100, "ciento": 100,
    "doscientos": 200, "trescientos": 300, "cuatrocientos": 400, "quinientos": 500,
    "seiscientos": 600, "setecientos": 700, "ochocientos": 800, "novecientos": 900,
}
_NUM_TOKEN = "|".join(sorted(_NUM_WORDS, key=len, reverse=True))


def _strip_accents(s: str) -> str:
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _spanish_number(words: str) -> int | None:
    """'dos mil veintiséis' → 2026, 'treinta y uno' → 31; None if the string is not
    entirely a Spanish cardinal (so trailing prose never leaks into a date)."""
    toks = [w for w in _strip_accents(words.lower()).replace("-", " ").split() if w]
    if not toks:
        return None
    total = cur = 0
    for w in toks:
        if w == "y":
            continue
        if w == "mil":
            total += (cur or 1) * 1000
            cur = 0
        elif w in _NUM_WORDS:
            cur += _NUM_WORDS[w]
        else:
            return None
    return total + cur


# All patterns run on the accent-stripped copy of the text (same length, so offsets line up):
# OCR'd Tablón scans drop accents and edicts mix "veintiséis"/"veintiseis".
_TRIG = r"(?P<trig>falleci\w*|defuncion|murio|acaecid\w*|obito)"
_BETWEEN = r"(?:(?!\bnac\w*|\bprotocolo|\bnotar|\bhij[oa]s?\b|\bmatrimonio|\bfalleci|\bdefuncion|\bmurio|\bacaecid|\bobito)[^.]){0,160}?"
_EL = r"\bel\s+(?:dia\s+)?(?:el\s+dia\s+)?"
_YEAR_DIG = r"(?:de|del)\s+(?:ano\s+)?(\d{1,2}\.?\d{3}|\d{4})"
_DEATH_DIGITS = re.compile(rf"{_TRIG}{_BETWEEN}{_EL}(\d{{1,2}})\s+de\s+([a-z]+)\s+{_YEAR_DIG}")
_DEATH_WORDS = re.compile(
    rf"{_TRIG}{_BETWEEN}{_EL}((?:{_NUM_TOKEN})(?:\s+y\s+(?:{_NUM_TOKEN}))?)\s+de\s+([a-z]+)\s+(?:de|del)\s+(?:ano\s+)?"
    rf"((?:dos\s+)?mil(?:\s+(?:y\s+)?(?:{_NUM_TOKEN})){{0,4}})"
)
_DEATH_SLASH = re.compile(rf"{_TRIG}{_BETWEEN}{_EL}(\d{{1,2}})[/.-](\d{{1,2}})[/.-](\d{{4}})\b")
# The trigger belongs to a relative, not the deceased.
_DEATH_REL = re.compile(
    r"\b(?:su|sus)\s+(?:\w+\s+){0,2}(?:hij[oa]s?|herman[oa]s?|espos[oa]|marido|mujer|padres?|madre|conyuge|"
    r"abuel[oa]s?|ti[oa]s?|sobrin[oa]s?|prim[oa]s?|niet[oa]s?|suegr[oa]|progenitores)\b|prefallecid|premuert|"
    r"\bherman[oa]s?\s+fallecid|\bpadres?\s+(?:eran|fueron)\b|\bllamad[oa]s?\b"
)
# "don X falleció con anterioridad, el …" / "excepto Y, quien falleció el …": predeceased relatives.
_DEATH_PREDECEASED = re.compile(r"con\s+anterioridad|anteriormente|\bantes\s+que\b|prefallec|premuer")
_DEATH_EXCEPT = re.compile(r"\b(?:excepto|salvo|menos)\b")
_DEATH_PERSON_BEFORE = re.compile(
    r"(?:don|dona|dna|d\.|d[ao]\.?)\s+[a-z'-]+(?:\s+(?:de\s+|del\s+|la\s+|las\s+|los\s+)?[a-z'-]+){0,5}\s*,?\s*"
    r"(?:y\s+(?:de\s+)?(?:don|dona|dna|d\.)\s+[a-z'-]+(?:\s+[a-z'-]+){0,4}\s*,?\s*)?$"
)
_MIN_DEATH_YEAR = 1990


def _locate_name(u: str, name: str) -> int:
    """Offset of the deceased's name in accent-stripped, lower-cased `u`; -1 if absent."""
    words = [w for w in re.split(r"[\s-]+", _strip_accents(name).lower().strip()) if w]
    if not words:
        return -1
    m = re.search(r"[\s-]+".join(re.escape(w) for w in words), u)
    if m:
        return m.start()
    if len(words) > 2:  # "Maria Del Carmen Perez" vs "Maria Carmen Perez": first + last token
        m = re.search(re.escape(words[0]) + r"\W+(?:\w+\W+){0,4}?" + re.escape(words[-1]) + r"\b", u)
        if m:
            return m.start()
    return -1


def parse_death_date(text: str, name: str = "") -> str:
    """ISO date of the DECEASED's death ("falleció … el día 17 de septiembre de 2026", the
    spelled-out "falleció el veintinueve de mayo de dos mil veintiséis" or "el 14/3/2026"),
    or '' when it can't be pinned on the deceased.

    Edicts also give birth dates and the death dates of relatives ("hija de los cónyuges
    …, fallecidos el …", "su hijo … falleció en La Habana el 21 de noviembre de 2004",
    "(fallecido el …)", "una hija llamada … fallecida el …"). With `name` the search starts at
    the deceased's name and a name that is absent from the text yields ''. The result is
    validated as a real date between 1990 and today."""
    return _death_date_hit(text, name)[0]


def _death_date_hit(text: str, name: str = "") -> tuple[str, str]:
    """(iso date, the matched sentence fragment) — the fragment is what tests/audits read."""
    u = _strip_accents(_collapse(text)).lower()
    own: list[str] = []
    if name:
        i = _locate_name(u, name)
        if i < 0:
            return "", ""
        u = u[i:]
        own = [w for w in re.split(r"[\s-]+", _strip_accents(name).lower().strip())
               if len(w) > 2 and w not in ("del", "las", "los")]
    hits = [(m.start(), "d", m) for m in _DEATH_DIGITS.finditer(u)]
    hits += [(m.start(), "w", m) for m in _DEATH_WORDS.finditer(u)]
    hits += [(m.start(), "s", m) for m in _DEATH_SLASH.finditer(u)]
    own_re = (
        re.compile(r"\W+(?:(?:de|del|la|las|los)\W+)*".join(re.escape(w) for w in own)) if own else None
    )
    today = datetime.date.today()
    found: list[tuple[str, str]] = []
    for _, kind, m in sorted(hits, key=lambda h: h[0]):
        pre = u[max(0, m.start() - 260) : m.start()]
        trig = m.group("trig")
        # If the deceased's own name stands shortly before the trigger, only what lies between
        # the name and the trigger can make the date a relative's ("Doña X; su marido don Y falleció").
        seg, own_found = pre, False
        if own_re is not None:
            nm = list(own_re.finditer(pre))
            if nm and len(pre) - nm[-1].end() <= 250:
                seg, own_found = pre[nm[-1].end() :], True
        if not own_found:
            pre = pre[-110:]
            seg = pre
        if _DEATH_REL.search(seg) or trig in ("fallecidos", "fallecidas", "fallecieron"):
            continue
        if not own_found:
            if trig in ("fallecido", "fallecida") and _DEATH_PERSON_BEFORE.search(pre[-90:]):
                continue
        if _DEATH_EXCEPT.search(seg[-80:]):
            continue
        tail = seg[-80:]
        if tail.count("(") > tail.count(")"):
            # "Doña X (su hijo Don Y, fallecido el …)" is a relative; "Don X (nacido en …, y fallecido el …)" is not
            inner = tail[tail.rfind("(") :]
            if not own_found or re.search(r"\b(?:su|sus|don|dona|dna|hij[oa]s?|herman[oa]s?|esposo|esposa|marido|mujer)\b", inner):
                continue
        if _DEATH_PREDECEASED.search(m.group(0)):
            continue
        try:
            if kind == "s":
                day, mon, year = int(m.group(2)), int(m.group(3)), int(m.group(4))
            else:
                mon = _MONTHS.get(m.group(3))
                if not mon:
                    continue
                if kind == "w":
                    day, year = _spanish_number(m.group(2)), _spanish_number(m.group(4))
                    # bare "dos mil" is almost always a year cut short by the regex/OCR
                    if not day or not year or year == 2000:
                        continue
                else:
                    day, year = int(m.group(2)), int(m.group(4).replace(".", ""))
            d = datetime.date(year, mon, day)
        except (ValueError, TypeError):
            continue
        if datetime.date(_MIN_DEATH_YEAR, 1, 1) <= d <= today:
            found.append((d.isoformat(), u[max(0, m.start() - 40) : m.end()]))
            if name:
                break
    if not found:
        return "", ""
    # Without the deceased's name there is nothing to tell their date from a relative's:
    # trust it only when every plausible date in the text is the same one.
    if not name and len({f[0] for f in found}) > 1:
        return "", ""
    return found[0]


# What precedes a name that is a RELATIVE of the deceased, not the deceased: "hija de don
# Bernardino y de doña Isabel", "casado con doña X", "viudo de doña X", "su hermano don Y".
_REL_BEFORE = re.compile(
    r"(?i)\b(?:hij[oa]s?|padres?|madre|herman[oa]s?|espos[oa]|marido|mujer|viud[oa]|c[oó]nyuges?|casad[oa]|"
    r"divorciad[oa]|separad[oa]|sobrin[oa]s?|niet[oa]s?|t[ií][oa]s?|abuel[oa]s?|prim[oa]s?|suegr[oa]|"
    r"pareja|compa[ñn]er[oa])\s+(?:de\s+|del\s+|con\s+)?(?:los\s+|las\s+|sus?\s+)?(?:c[oó]nyuges\s+|"
    r"padres\s+|progenitores\s+)?$"
)
_CAUSANTE_BAD_TOKENS = {"y", "e", "don", "dona", "doña", "dna", "dña", "d", "ha", "hijo", "hija", "nacido",
                        "nacida", "fallecido", "fallecida", "con"}


def junk_causante(name: str) -> bool:
    """True for a stored/parsed "causante" that is really a clause: 'Bernardino y de doña
    Isabel' (the parents), 'José Francisco Villoria Trasmonte ha' …"""
    toks = [_strip_accents(w).lower().strip(".,;") for w in (name or "").split()]
    return any(w in _CAUSANTE_BAD_TOKENS for w in toks)


def parse_causante_body(text: str) -> str:
    """Deceased's name from the body of a notarial edict, '' when no cue matches or the
    capture doesn't look like a person name (relatives introduced by "hijo de", "casado
    con", … and clause fragments containing y/don/doña/ha are rejected)."""
    t = _collapse(text)
    t = re.sub(r"(?<=[A-ZÁÉÍÓÚÑ]{2})(hij[oa])\b", r" \1", t)  # "ALVAREZ ALONSOhija de don …"
    last = len(_CAUSANTE_CUES) - 1
    for ci, pat in enumerate(_CAUSANTE_CUES):
        for m in pat.finditer(t):
            if ci < last and _REL_BEFORE.search(t[max(0, m.start() - 45) : m.start()]):
                continue  # "hija de [don X]", "casado con [doña Y]": a relative, not the deceased
            cand = m.group(1).strip(" ,.;")
            cand = re.sub(r"(?i)\s+titular\b.*$", "", cand)
            cand = re.sub(r"(?i)\s+(?:fallecid[oa]|nacid[oa]|vecin[oa])\b.*$", "", cand)
            cand = re.split(r"(?<!\b[A-ZÁÉÍÓÚÑ])\.\s", cand)[0]
            while True:  # trailing prose swallowed by the name run ("… ROVIRA a su")
                c2 = re.sub(r"(?i)\s+(?:yo|notario|que|en|el|la|con|y|a|su|al|por|se|fue|ha|era|de|del)$", "", cand)
                if c2 == cand:
                    break
                cand = c2
            if re.search(r"(?i)\b(?:conformidad|art|art[ií]culo|ley|notar\w*|documento|procedimiento|expediente|protocolo|"
                         r"herederos|herencia|acta|requerimiento)\b", cand):
                continue
            cand = re.sub(r"(?i)^(?:don|do[ñn]a|dña|d[ªº]?)\.?\s+", "", cand)
            if junk_causante(cand):
                continue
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
    # the marker must start a word: "Serrano 45" is not "Serra" + "no" + 45
    r"(?:(?<![A-Za-zñÑáéíóúÁÉÍÓÚüÜçÇ])(?:n[uú]meros?|n[uú]ms?\.?|n[º°o]\.?)\s*)?(?P<num>\d{1,4})\b"
    # "números 16-18": keep the first portal, swallow the second so the floor still parses
    r"(?:\s*-\s*\d{2,4}\b)?"
)


_ABBREV = {"avda", "av", "ctra", "pza", "c", "n", "núm", "num", "nº", "pl", "ps", "urb", "dr", "dra", "sr", "sra"}
# Words that end the last-domicile clause: what follows is the death, the requester or the
# notary's own office ("… último domicilio. Por la presente, se cita … a mi notaría, c/ Almagro 38").
_CLAUSE_END = re.compile(
    r"(?i)\b(?:falleci\w*|a\s+instancia|a\s+requerimiento|se\s+cita|se\s+hace|notar[ií]a|notario|despacho|"
    r"comparecer|requirente|protocolo)\b"
)


def _domicile_clause(t: str) -> str:
    """The text of the "último domicilio …" clause, cut at the end of its sentence (also
    when the sentence ends right after "domicilio") and before death/office wording."""
    m = _DOM_CLAUSE.search(t)
    if not m:
        return ""
    rest = m.group("rest")
    for e in re.finditer(r"(?:^|([^\s.]+))\.\s+(?=[A-ZÁÉÍÓÚÑ¿¡])", rest):
        if (e.group(1) or "").lower() not in _ABBREV:
            rest = rest[: e.start() + len(e.group(1) or "")]
            break
    stop = _CLAUSE_END.search(rest)
    return rest[: stop.start()] if stop else rest


def _office_mentions(t: str, name: str, num: str) -> bool:
    """True if this street+number is printed as the notary's office elsewhere in the notice."""
    pat = re.compile(
        r"(?i)(?:notar[ií]a|despacho|oficina|estudio|comparecer)[^.]{0,90}?\b" + re.escape(name) + r"\W+(?:\w+\W+){0,2}?" + re.escape(num) + r"\b"
    )
    return bool(pat.search(t))


def parse_domicile_street(text: str) -> str:
    """Return 'Calle Nombre N' from the deceased's last-domicile clause, or ''.

    Only the clause after "último domicilio" is searched, so the notary's own office
    address (which also appears in every notarial edict) is never returned: the clause stops
    at its sentence end / death / office wording, and a street that the notice also prints
    as the notary's office is rejected. Floor, door and stair are dropped: registry/Catastro
    lookups key on street + number."""
    t = _collapse(text)
    rest = _domicile_clause(t)
    s = _STREET_NUM.search(rest) if rest else None
    if not s:
        return ""
    name = s.group("name").strip(" ,.")
    # "calle calle X" / "la calle Calle X": drop repeated via words
    while True:
        n2 = re.sub(r"^(?:(?:la|el)\s+)?(?:calle|c/|avenida|avda\.?|av\.|paseo|plaza|pza\.?|camino|carretera|ctra\.?|"
                    r"ronda|traves[ií]a|glorieta|pasaje)\s+", "", name, flags=re.IGNORECASE)
        n2 = re.sub(r"^(?:la\s+|el\s+)", "", n2, flags=re.IGNORECASE)
        if n2 == name:
            break
        name = n2
    if len(name) < 2 or _office_mentions(t, name, s.group("num")):
        return ""
    via = s.group("via").rstrip(".").capitalize()
    return f"{via} {name} {s.group('num')}"


_UNIT_TOK = (
    r"(?:planta|piso|puerta|esc(?:alera)?\.?|portal|bloque|bajo|entresuelo|[aá]tico|derecha|izquierda|centro|"
    r"dcha\.?|izda\.?|\d{1,2}\s?[ºª°o]\.?(?:\s?[A-Za-z]\b)?|\d{1,2}\s?[A-Z]\b|[A-Z]\b|\d{1,3}\b)"
)
_UNIT_RUN = re.compile(rf"(?i)^((?:\s*,?\s*(?:{_UNIT_TOK}))+)")


_CITY_JUNK = re.compile(
    r"(?i)\b(?:espa[ñn]a|calle|c/|avda?|avenida|plaza|pza|paseo|ctra|carretera|camino|traves[ií]a|urb|"
    r"urbanizaci[oó]n|r[uú]a|barrio|pol[ií]gono|esta|misma|[uú]ltima|localidad|poblaci[oó]n|residencia|en|"
    r"domicilio|n[uú]mero)\b|\bronda\s+\w|^\W*\w{1,4}\W*$"
)


def clean_domicile_city(raw: str) -> str:
    """'Logroño (La Rioja)' -> 'Logroño'; '' for non-places ("esta última localidad",
    "España", "Avda", "Ronda del Secanillo", "España en Carretera a San Clodio")."""
    c = re.sub(r"\(.*?\)", "", raw or "")
    c = re.sub(r"(?i)^(?:(?:el|la)\s+)?(?:poblaci[oó]n|t[eé]rmino\s+municipal|municipio|ciudad|localidad|lugar|domicilio)\s+de\s+", "", c)
    c = re.sub(r"^\d{5}[\s-]*", "", c)
    c = re.sub(r"\s+", " ", c).strip(" ,.-")
    if not c or _CITY_JUNK.search(c):
        return ""
    return c


def parse_domicile_unit(text: str) -> str:
    """Floor/door that follows the street number in the last-domicile clause
    ("planta 4ª, puerta E", "4º piso, puerta 403"). The registry's address search is per
    unit for flats, so dropping it (as `parse_domicile_street` does) loses information."""
    t = _collapse(text)
    rest = _domicile_clause(t)
    s = _STREET_NUM.search(rest) if rest else None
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


# ── Notary office contact (phone / email printed in the notice) ─────────────
# Roughly 1 in 13 BOE-N notices prints the notary's own office contact, always in a
# labelled form ("(teléfono 984549985; oviedonotaria@gmail.com)", "Teléfono: 973 36 10 07
# e-mail: …", "cita previa en el teléfono 981 767 504", "llamando al 91 005 47 40"). The
# number must follow a phone label and be a valid Spanish number, so the deceased's
# DNI / protocol numbers / dates / postal codes are never read as phones; a label shortly
# after a requester/heir/deceased mention is skipped; a "Fax" number has no label here.
_PHONE_AFTER_LABEL = re.compile(
    r"(?i)(?<![a-zñáéíóú])(?:tel[eé]fonos?|tfnos?|tlfnos?|tlf|tf|tel|llamando\s+al|llamar\s+al|m[oó]vil)\b\.?"
    r"(?:\s+de\s+(?:la\s+notar[ií]a|contacto)|\s+(?:de\s+)?n[uú]mero|\s+n[º°o]\.?|\s+de\s+contacto)*\s*[:.\-]?\s*"
    r"(?:\(?\+?(?:34|0034)\)?[\s.-]*)?"
    r"(?P<num>[6-9](?:[\s.-]?\d){8})(?!\d)"
)
_PHONE_OTHER_PARTY = re.compile(
    r"(?i)\b(?:requirentes?|solicitantes?|herederos?|herederas?|causante|fallecid[oa]|difunt[oa])\b"
)
_EMAIL = re.compile(
    r"(?<![\w.%+-])([A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})"
)
# Institutional mailboxes that are not "the notary's office" (BOE, ministry, the notarial
# General Council's generic addresses).
_EMAIL_BLOCK_DOMAINS = ("boe.es", "mjusticia.gob.es", "justicia.es", "notariado.org", "example.com")


def valid_es_phone(digits: str) -> bool:
    """9-digit Spanish number: mobile 6xx / 71x-74x, landline 8xx/9xx; premium-rate
    (803/806/807/905), all-same-digit and sequential junk rejected."""
    if not re.fullmatch(r"[6-9]\d{8}", digits):
        return False
    if digits[0] == "7" and digits[1] not in "1234":
        return False
    if digits[:3] in {"803", "806", "807", "905"}:
        return False
    if len(set(digits)) <= 2 or digits in {"123456789", "987654321"}:
        return False
    return True


def parse_notary_contact(text: str) -> tuple[str, str]:
    """(phone, email) of the notary's office as printed in the notice, '' when absent.

    Phone is returned as 9 plain digits (same shape `enrich_contact._normalize_es_phone`
    writes), email lower-cased."""
    t = _collapse(text)
    phone = email = ""
    for m in _PHONE_AFTER_LABEL.finditer(t):
        if _PHONE_OTHER_PARTY.search(t[max(0, m.start() - 50) : m.start()]):
            continue
        digits = re.sub(r"\D", "", m.group("num"))
        if valid_es_phone(digits):
            phone = digits
            break
    for m in _EMAIL.finditer(t):
        cand = m.group(1).rstrip(".-_").lower()
        if cand.endswith(_EMAIL_BLOCK_DOMAINS) or _PHONE_OTHER_PARTY.search(t[max(0, m.start() - 40) : m.start()]):
            continue
        email = cand
        break
    return phone, email


# ── Notary signature fallback (Tablón scans have no "NOTARÍA DE …" header) ──
_NOT_SIGNER = re.compile(
    r"([A-ZÁÉÍÓÚÑ][A-Za-zñÑáéíóúÁÉÍÓÚüÜ'-]+(?:\s+(?:(?:de|del|la|las|los)\s+)*[A-ZÁÉÍÓÚÑ][A-Za-zñÑáéíóúÁÉÍÓÚüÜ'-]+){1,5})"
    r"\s*,\s*Notari[oa]\b"
)


def parse_notary_signer(text: str) -> str:
    """'Don Simon Alfonso Pobes Layunta, Notario del Ilustre Colegio …' → 'SIMON ALFONSO
    POBES LAYUNTA' (upper-case like the BOE-N header form). '' if not found."""
    t = _collapse(text)
    for m in _NOT_SIGNER.finditer(t):
        cand = re.sub(r"^(?:(?:Hago|Hace|Yo|Don|Do[ñn]a|Dña)\b\.?\s*)+", "", m.group(1)).strip()
        if is_valid_person_name(cand.title()):
            return cand.upper()
    return ""


# ── Requester / designated heirs ────────────────────────────────────────────
# Precision over recall: a name is only taken when it is introduced by an honorific
# (Don/Doña/D./Dª/Dña) AND sits right after an explicit requester cue ("a instancia de",
# "a requerimiento de", "instada por", …) or is part of the list of designated heirs
# that follows "herederos … a sus hijos/hermanos/sobrinos…". Every entry needs ≥3 name tokens
# (given name + two surnames, or two given names + surname): that drops bare given names such as
# "DON MIGUEL, DOÑA MARIA CANDELARIA Y … DE ARANA MELO" (shared surname) and keeps only complete ones.
_HON_REQ = (
    r"(?<![A-Za-zÁÉÍÓÚáéíóú])(?:(?i:don|do[ñn]a|d[ñn]a)\b\.?|(?i:d)\.(?:\s*[ªº]\.?)?|(?i:d)[ªº]\.?)"
)
_NAME_W = r"(?!(?i:y|e|don|do[ñn]a|d[ñn]a|d|con|dni|nif|en|se)\b)[A-ZÁÉÍÓÚÑÜ][A-Za-zÁÉÍÓÚÑÜáéíóúñüçÇ'’-]*"
_PERSON = re.compile(
    rf"{_HON_REQ}\s*(?P<name>{_NAME_W}(?:\s+(?:(?i:de|del|la|las|los)\s+)*{_NAME_W}){{1,5}})"
)
_SEP = re.compile(r"\s*(?:,|;|(?i:\by\b|\be\b))\s*(?:(?i:y|e)\s+)?(?=" + _HON_REQ + r")")
_NAME_TAIL_STOP = {"con", "dni", "nif", "nie", "y", "e", "en", "se", "vecino", "vecina", "mayor", "natural",
                   "nacido", "nacida", "viudo", "viuda", "soltero", "soltera", "casado", "casada", "hijo", "hija"}
_REQ_CUE = re.compile(
    r"(?i)\b(?:a\s+instancia\s+de|a\s+requerimiento\s+de|a\s+solicitud\s+de|a\s+petici[oó]n\s+de|"
    r"instada\s+por|promovid[oa]\s+por|solicitad[oa]\s+por(?:\s+parte\s+de)?|"
    r"se\s+ha\s+solicitado\s+por\s+(?:parte\s+de)?|requirentes?\s*:)\s*"
    r"(?:(?:su|sus)\s+(?:hij[oa]s?|herman[oa]s?|sobrin[oa]s?|niet[oa]s?|prim[oa]s?|t[ií][oa]s?|padres?|madre|"
    r"espos[oa]|viud[oa]|c[oó]nyuge)\s*(?:de\s+doble\s+v[ií]nculo\s*)?:?\s*)?(?=" + _HON_REQ + r")"
)
_REL = (r"(?:hij[oa]s?|herman[oa]s?|sobrin[oa]s?|niet[oa]s?|prim[oa]s?|t[ií][oa]s?|padres|madre|padre|"
        r"c[oó]nyuge)")
# "… a sus tres hermanos …", "como herederos a los dos hijos del causante", "herencia, sus hijos …".
# Never "de su madre" / "de madre": that introduces the deceased, not an heir.
_HEIR_ANCHOR = re.compile(
    rf"(?i)(?:\b(?:a|para|como)\s+(?:(?:su|sus|los|las|el|la)\s+)?(?:(?!de\b|del\b)[a-záéíóú]+\s+){{0,2}}?|"
    rf"\b(?:herencia|herederos?)[:,]?\s+(?:(?:su|sus|los|las)\s+)?(?:(?!de\b|del\b)[a-záéíóú]+\s+)?){_REL}\b"
)
_HEIR_VERB = re.compile(r"(?i)heredero|heredera|designa|declar|llam[ao]d|propon|pretende|reclam|a\s+favor")
_LIST_STOP = re.compile(
    r"(?i)[.;(]\s|[;(]|\.$|\bsin\s+perjuicio\b|\bpor\s+(?:el\s+presente|lo\s+que|medio|iguales|cuartas|terceras|"
    r"mitad|partes|derecho)\b|\blo\s+que\b|\btodo\s+lo\s+cual\b|\bpremoriencia\b|\bfallecid|\bnotari[oa]\b|"
    r"\bcon\s+(?:domicilio|d\.?n\.?i)|\bpara\s+que\b|\ba\s+fin\s+de\b|\bhijos?\s+de\b|\bviud[oa]\b|\bde\s+su\s+"
)


_DEAD_AFTER = re.compile(
    r"(?i)\W{0,3}(?:(?:hoy|ya|que|quien|y)\s+)?(?:falleci|premuert|difunt|finad|muert)|\W{0,3}\(?\s*(?:q\.?\s?e\.?\s?p\.?\s?d|\+)"
)


def _tidy_person(raw: str) -> str:
    toks = raw.replace("- ", "-").split()
    while toks and toks[-1].lower().strip(".,") in _NAME_TAIL_STOP:
        toks.pop()
    name = " ".join(toks).strip(" ,.;")
    if name.isupper() or name.islower():
        name = name.title()
    return re.sub(r"\b(De|Del|La|Las|Los)\b", lambda x: x.group(1).lower(), name)


def _name_chain(s: str, min_tokens: int, max_names: int = 6, limit: int | None = None) -> list[str]:
    """Honorific-introduced names at the very start of `s`, chained by , ; y e."""
    out: list[str] = []
    pos = 0
    short = False
    while len(out) < max_names:
        m = _PERSON.match(s, pos)
        if not m or (limit is not None and m.start() >= limit):
            break
        name = _tidy_person(m.group("name"))
        after = s[m.end() : m.end() + 40]
        # Deceased relatives are listed too ("hijos del sobrino …, don X, fallecido", "su hija
        # DOÑA Y, hoy fallecida"): they are not people to contact.
        dead = bool(_DEAD_AFTER.match(after))
        toks = [w for w in name.split() if w.lower() not in {"de", "del", "la", "las", "los"}]
        if len(toks) < min_tokens:
            short = True
        if not dead and len(toks) >= min_tokens and is_valid_person_name(name):
            out.append(name)
        sep = _SEP.match(s, m.end())
        if not sep:
            break
        pos = sep.end()
    # A bare-given-name element ("DOÑA MARIA ISABEL, DOÑA MARIA CRISTINA MATILDE Y DOÑA ANA
    # CEBRIAN BLANCO") means the list shares one trailing surname: only that last, complete
    # name is trustworthy, the 3-word given-name groups before it are not.
    return out[-1:] if short else out


def parse_heirs(text: str, causante: str = "", notary: str = "") -> list[str]:
    """Requester and designated heirs named with an honorific in a BOE-N/Tablón notice.

    Returns [] when nothing matches the conservative patterns. The deceased and the
    notary are never returned."""
    t = _collapse(text)
    found: list[str] = []
    for m in _REQ_CUE.finditer(t):
        found += _name_chain(t[m.end() : m.end() + 400], min_tokens=3, max_names=3)
    for m in _HEIR_ANCHOR.finditer(t):
        if not _HEIR_VERB.search(t[max(0, m.start() - 120) : m.start() + 20]):
            continue
        tail = t[m.end() : m.end() + 500]
        stop = _LIST_STOP.search(tail)
        limit = stop.start() if stop else None
        g = re.match(r"[a-záéíóúñ ,:]{0,60}?(?=" + _HON_REQ + r")", tail)
        if not g or (limit is not None and g.end() >= limit):
            continue
        gap = g.group(0)
        # "hijos del sobrino de la causante, don X": a name behind another "de …" is a relative's.
        if re.search(r"\bdel?\b", gap) and not re.search(r"\bde(?:l|\s+la)\s+(?:causante|difunt[oa]|finad[oa])\b", gap):
            continue
        found += _name_chain(tail[g.end() :], min_tokens=3, limit=None if limit is None else limit - g.end())
    skip = {_strip_accents(x).lower() for x in (causante, notary) if x}
    out: list[str] = []
    seen: set[str] = set()
    for n in clean_name_list(found):
        k = _strip_accents(n).lower()
        if k in seen or k in skip or any(s and (s in k or k in s) and len(k) > 8 and len(s) > 8 for s in skip):
            continue
        seen.add(k)
        out.append(n)
    return out[:8]


# Bump when parse_notaria_edict gains fields, so already-processed leads are re-read once.
EDICT_PARSE_VERSION = 3

# Zaragoza's Tablón de edictos (scanned PDFs, read via OCR) — same notarial template as BOE-N.
TABLON_SUBSOURCE = "Tablón"
TABLON_URL_MARK = "zaragoza.es/sede/servicio/tablon-edicto/"

_DNI_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"


def valid_spanish_id(v: str) -> bool:
    """DNI/NIE check-letter validation. OCR confuses 0/O, 1/I, 5/S, 8/B, so an ID read from
    a scan is only trusted when its letter matches its digits."""
    v = (v or "").upper()
    m = re.fullmatch(r"([XYZ]?)(\d{7,8})([A-Z])", v)
    if not m:
        return False
    num = int(({"": "", "X": "0", "Y": "1", "Z": "2"}[m.group(1)]) + m.group(2))
    return _DNI_LETTERS[num % 23] == m.group(3)

_NOT_OFFICE = re.compile(r"(?i)despacho\s+profesional\s+sito\s+en\s+(.+?)[,.](?:\s+a\s+fin|\s+de\s+[A-Z])")


def parse_notaria_edict(text: str, causante: str = "") -> dict:
    """Extract notary, causante, the requesting heir, último domicilio, protocol and
    the notary's office from a BOE-N notarial edict. All fields '' when absent.

    `causante`: the name the lead already carries (index title). When given and sane it is
    trusted over the body's own cues — the death date, ID and heirs are anchored on it."""
    t = _collapse(text)
    out = {"notary": "", "causante": "", "heir": "", "domicile": "", "street": "", "unit": "", "causante_id": "",
           "protocol": "", "office": "", "death_date": "", "phone": "", "email": "", "heirs": []}
    if not t:
        return out
    m = _NOT_NOTARY.search(t)
    if m:
        out["notary"] = m.group(1).strip(" .")
    if not out["notary"]:
        out["notary"] = parse_notary_signer(t)
    if causante and not junk_causante(causante) and is_valid_person_name(causante):
        out["causante"] = causante.strip()
    m = None if out["causante"] else _NOT_CAUSANTE.search(t)
    if m and is_valid_person_name(m.group(1).strip().title()) and not junk_causante(m.group(1)):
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
    out["phone"], out["email"] = parse_notary_contact(t)
    out["heirs"] = parse_heirs(t, out["causante"], out["notary"])
    return out


# ── Backfill ───────────────────────────────────────────────────────────────


MAX_PARSE_ATTEMPTS = 3  # a lead whose document could not be fetched/read this many times is parked
_FETCH_TRIES = 3
_FETCH_BASE_DELAY = 0.75
_sleep = time.sleep


def _fetch_with_retry(fetch, url: str, deadline: float | None) -> str:
    """`fetch(url)` with exponential backoff on an empty result (the fetchers swallow
    errors and return ''); never sleeps past `deadline`."""
    from nadia_ai.run_report import record_fetch

    for i in range(_FETCH_TRIES):
        text = fetch(url)
        if text:
            return text
        delay = _FETCH_BASE_DELAY * (2**i)
        if i == _FETCH_TRIES - 1 or (deadline is not None and time.monotonic() + delay >= deadline):
            break
        record_fetch("edict_pdf", retried=True)
        _sleep(delay)
    record_fetch("edict_pdf", failed=True)
    return ""


def _ensure_attempts_column(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)")}
    if "edict_parse_attempts" not in cols:
        conn.execute("ALTER TABLE leads ADD COLUMN edict_parse_attempts INTEGER DEFAULT 0")
        conn.commit()


def backfill_edict_contacts(
    conn: sqlite3.Connection, limit: int | None = None, deadline: float | None = None
) -> dict:
    """Re-read the source PDFs of judicial/notarial leads and fill the structured
    contact fields the LLM pass leaves blank: the handling office (court/notary), its
    phone/email, the procedure number, and any named interested parties; for notarial
    notices (BOE-N and Tablón de Zaragoza scans, via OCR) also street address, death date
    and the deceased's ID.

    Idempotent and additive — only writes a field that is currently empty (COALESCE
    semantics), so it can run every pipeline pass and never clobbers richer data.
    Returns counts. Network-bound (one PDF fetch per lead), so `limit` caps a pass and
    `deadline` (a `time.monotonic()` timestamp, checked before every lead) stops it early.
    A lead whose document can't be fetched is retried with backoff, counted in
    `edict_parse_attempts`, and parked after MAX_PARSE_ATTEMPTS failed passes so permanent
    failures can't starve the per-run cap.
    """
    from nadia_ai.merge import (
        compute_days_since_death,
        compute_tier,
        compute_tax_deadline,
        compute_urgency_phase,
        normalize_address,
        normalize_name,
    )
    from nadia_ai.scrapers.boe import extract_pdf_text

    conn.row_factory = sqlite3.Row
    _ensure_attempts_column(conn)
    # Tablón de Zaragoza edicts are scanned PDFs: without OCR there is nothing to read, and
    # marking them "done" would hide them forever, so they are skipped (not marked) until the
    # [ocr] extra is installed.
    tablon_ok = False
    try:
        from nadia_ai.utils.pdf_text import fetch_document_text, ocr_available

        tablon_ok = ocr_available()
    except Exception as e:  # pragma: no cover - defensive, pdf_text imports only requests
        logger.warning("Tablón edict backfill disabled (pdf_text unavailable: %s)", e)
    # Leads whose office contact hasn't been resolved yet. `contact_source` marks a
    # lead as office-enriched so re-runs skip it; `edict_parse_v` re-reads notarial/Tablón
    # leads once whenever the notarial parser gains fields.
    tablon_clause = (
        f"OR (subsource = '{TABLON_SUBSOURCE}' AND COALESCE(edict_parse_v, 0) < {EDICT_PARSE_VERSION} "
        f"AND source_urls LIKE '%{TABLON_URL_MARK}%')"
        if tablon_ok
        else ""
    )
    if not tablon_ok:
        logger.info("Edict backfill: OCR not available, Tablón scanned edicts skipped")
    q = f"""
        SELECT id, subsource, causante, heir_name, heir_names_json, source_urls, localidad, region,
               tier, ai_extraction_done, date_of_death, fecha_fallecimiento
        FROM leads
        WHERE COALESCE(edict_parse_attempts, 0) < {MAX_PARSE_ATTEMPTS}
          AND (
            (subsource IN ('BOE-TEJU', 'BOE-N', 'BOE-V.B')
             AND (contact_source IS NULL OR contact_source NOT IN ('juzgado', 'notaria')
                  OR (subsource = 'BOE-N' AND COALESCE(edict_parse_v, 0) < {EDICT_PARSE_VERSION}))
             AND source_urls LIKE '%boe.es%') {tablon_clause}
          )
        ORDER BY first_seen_at DESC
    """
    if limit:
        q += f" LIMIT {int(limit)}"
    leads = conn.execute(q).fetchall()

    stats = {"scanned": 0, "office": 0, "phone": 0, "email": 0, "heirs_added": 0, "causante_filled": 0,
             "tablon_scanned": 0, "fetch_failed": 0, "deadline_hit": 0}

    def _park(lead_id: int, permanent: bool = False) -> None:
        """Count a failed pass (or park the lead for good when there is nothing to fetch)."""
        if permanent:
            conn.execute("UPDATE leads SET edict_parse_attempts = ? WHERE id = ?", (MAX_PARSE_ATTEMPTS, lead_id))
        else:
            conn.execute(
                "UPDATE leads SET edict_parse_attempts = COALESCE(edict_parse_attempts, 0) + 1 WHERE id = ?",
                (lead_id,),
            )
        conn.commit()

    for lead in leads:
        if deadline is not None and time.monotonic() >= deadline:
            stats["deadline_hit"] = 1
            break
        urls = json.loads(lead["source_urls"] or "[]")
        is_tablon = lead["subsource"] == TABLON_SUBSOURCE
        if is_tablon:
            url = next((u for u in urls if TABLON_URL_MARK in u), None)
            if not url:
                _park(lead["id"], permanent=True)
                continue
            base = url.split("?")[0].rstrip("/")
            text = _fetch_with_retry(
                fetch_document_text, base if base.endswith("/document") else base + "/document", deadline
            )
            url = base[: -len("/document")] if base.endswith("/document") else base
        else:
            url = next((u for u in urls if "boe.es" in u), None)
            if not url:
                _park(lead["id"], permanent=True)
                continue
            text = _fetch_with_retry(extract_pdf_text, url, deadline)
        if not text:
            stats["fetch_failed"] += 1
            _park(lead["id"])
            continue
        stats["scanned"] += 1

        is_notarial = lead["subsource"] in ("BOE-N", TABLON_SUBSOURCE)
        lead_causante = (lead["causante"] or "").strip()
        # The lead's own name (index title) is what everything is anchored on; the parser's
        # own guess is only used when the lead has no usable name.
        parsed = parse_notaria_edict(text, causante=lead_causante) if is_notarial else parse_teju_edict(text)
        office = parsed.get("notary") if is_notarial else parsed.get("court")
        source = ("notaria" if office else "") if is_tablon else ("notaria" if is_notarial else "juzgado")
        # Phone/email: TEJU court header, or (BOE-N/Tablón) the notary's office contact printed in the notice.
        phone = parsed.get("phone", "")
        email = parsed.get("email", "")
        procedure = parsed.get("protocol", "") if is_notarial else parsed.get("procedure", "")

        # Named parties/heirs: TEJU `parties`; notarial requester/designated heirs (+ the
        # "por su hermana doña X se está tramitando" template `heir`).
        new_heirs = parsed.get("parties", []) if not is_notarial else (
            list(parsed.get("heirs") or []) + ([parsed["heir"]] if parsed.get("heir") else [])
        )
        existing_heirs = json.loads(lead["heir_names_json"] or "[]")
        merged_heirs = clean_name_list(existing_heirs + new_heirs)
        heir_added = len(merged_heirs) > len(existing_heirs)

        # Name: filled when the lead has none, or has a clause fragment ("Bernardino y de doña
        # Isabel") from an earlier parser. Everything anchored on the name (death date, ID) is
        # only trusted when the notice's deceased IS the lead's causante.
        replace_name = not lead_causante or junk_causante(lead_causante)
        if is_notarial:
            causante_fill = parsed.get("causante", "") if replace_name else ""
        else:
            causante_fill = parsed.get("causante", "") if not lead_causante else ""
        same_person = replace_name or normalize_name(parsed.get("causante")) == normalize_name(lead_causante)
        street = parsed.get("street", "") if is_notarial else ""
        had_death = bool((lead["date_of_death"] or "").strip() or (lead["fecha_fallecimiento"] or "").strip())
        death_date = parsed.get("death_date", "") if (is_notarial and same_person and not had_death) else ""
        unit = parsed.get("unit", "") if is_notarial else ""
        causante_id = parsed.get("causante_id", "") if (is_notarial and same_person) else ""
        if causante_id and not valid_spanish_id(causante_id):
            causante_id = ""  # misread (OCR) or mistyped: the check letter doesn't match the digits
        days = compute_days_since_death(death_date) if death_date else None

        # Place: the domicile's city only replaces `localidad` when it is empty or the city is
        # a known municipality; `region` follows `localidad` (geo, INE data).
        dom_city = parsed.get("domicile", "") if (is_notarial and street) else ""
        new_region = ""
        if dom_city:
            from nadia_ai.utils.geo import resolve_province

            if resolve_province(dom_city, hint=lead["region"], fuzzy=False):
                new_region = resolve_province(dom_city, hint=lead["region"], fuzzy=False) or ""
            elif (lead["localidad"] or "").strip():
                dom_city = ""  # unknown place name: keep the existing localidad
        if dom_city and _strip_accents(dom_city).lower() == _strip_accents(lead["localidad"] or "").lower().strip():
            dom_city, new_region = "", ""

        if not (office or phone or email or heir_added or causante_fill or street or death_date or causante_id):
            # Nothing parseable — still mark scanned so we don't refetch forever.
            conn.execute(
                "UPDATE leads SET contact_source = COALESCE(NULLIF(contact_source,''), NULLIF(?, '')), "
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
                contact_source = COALESCE(NULLIF(?, ''), contact_source),
                edict_parse_v = ?,
                contact_confidence = COALESCE(NULLIF(contact_confidence, ''), NULLIF(?, '')),
                contact_source_url = COALESCE(NULLIF(contact_source_url, ''), NULLIF(?, '')),
                procedimiento = COALESCE(NULLIF(procedimiento, ''), ?),
                causante = COALESCE(NULLIF(?, ''), causante),
                causante_norm = COALESCE(?, causante_norm),
                direccion = COALESCE(NULLIF(direccion, ''), NULLIF(?, '')),
                nif = COALESCE(NULLIF(nif, ''), NULLIF(?, '')),
                localidad = COALESCE(NULLIF(?, ''), localidad),
                region = COALESCE(NULLIF(?, ''), region),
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
                "oficina" if (office or phone or email) else "",
                url if (office or phone or email) else "",
                procedure or "",
                causante_fill or "",
                normalize_name(causante_fill) if causante_fill else None,
                (f"{street}, {unit}" if unit else street) or "",
                causante_id,
                dom_city,
                new_region,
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
        # The update may have added a name, street or death date, which is exactly what the
        # tier is computed from, so re-tier (merge only tiers at scrape time) — but never
        # overwrite an LLM-derived tier (ai_extraction_done) and never demote an A lead.
        if (causante_fill or street or death_date) and not lead["ai_extraction_done"]:
            cur = conn.execute(
                "SELECT sources, causante, direccion, days_since_death, tier FROM leads WHERE id = ?",
                (lead["id"],),
            ).fetchone()
            if cur:
                new_tier = compute_tier(dict(cur))
                if not (cur["tier"] == "A" and new_tier != "A"):
                    conn.execute("UPDATE leads SET tier = ? WHERE id = ?", (new_tier, lead["id"]))
        conn.commit()
        if office:
            stats["office"] += 1
        if phone:
            stats["phone"] += 1
        if email:
            stats["email"] += 1
        if is_tablon:
            stats["tablon_scanned"] += 1
        if heir_added:
            stats["heirs_added"] += 1
        if causante_fill:
            stats["causante_filled"] += 1
        if street:
            stats["street"] = stats.get("street", 0) + 1

    logger.info(
        "Edict-contact backfill: scanned %d (tablón %d), office %d, phone %d, email %d, heirs+ %d, causante+ %d, "
        "fetch failed %d%s",
        stats["scanned"], stats["tablon_scanned"], stats["office"], stats["phone"], stats["email"],
        stats["heirs_added"], stats["causante_filled"], stats["fetch_failed"],
        " (deadline hit)" if stats["deadline_hit"] else "",
    )
    return stats
