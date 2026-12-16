"""Turn a BOE notary notice into "who died, who inherits, where they lived".

Pure functions: no network, no database. A language model proposes the fields
(see notary_list.py); everything here checks them against the notice text, so a
name or address that is not written in the notice never reaches the list.
"""

from __future__ import annotations

import html
import re
import unicodedata

from nadia_ai.utils.names import strip_honorific

PROVINCES = ("ZARAGOZA", "HUESCA", "TERUEL")

_INDEX_TOKEN = re.compile(r'<h6[^>]*>(.*?)</h6>|<li class="notif">(.*?)</li>', re.DOTALL)
_DECLARATION = re.compile(
    r"declaraci[oó]n\s+de\s+(?:los\s+|notoriedad\s+de\s+)?herederos"
    r"|herederos?\s+(?:ab[\s-]*intestato|intestados)"
    r"|ab[\s-]*intestato|sucesi[oó]n\s+intestada",
    re.IGNORECASE,
)
_NO_ASSETS = re.compile(r"\bsin\s+bienes\b|\bcarec\w+\s+de\s+bienes\b", re.IGNORECASE)
_STATE = re.compile(
    r"\bestado\b|comunidad aut|diputaci|gobierno de|hacienda|ayuntamiento|generalitat|xunta"
)
# Words that introduce where the deceased lived, and where the notary sits.
_HOME_CUE = re.compile(r"domicili|residencia|vecin[oa]")
_OFFICE_CUE = re.compile(r"notaria|despacho|oficina|residencia en|comparec")
_RELATIVE = re.compile(
    r"hij|herman|sobrin|niet|padre|madre|c[oó]nyuge|espos|viud|prim|t[ií][oa]|pareja|abuel",
    re.IGNORECASE,
)
_RENOUNCED_AFTER = re.compile(r"\bque\s+(?:ha\s+)?renunci")
_SIGNED = re.compile(r"(\d{1,2}) de (\w+) de (\d{4})\.- el notario")
_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
           "septiembre", "octubre", "noviembre", "diciembre")
_STOPWORDS = {"de", "del", "la", "las", "los", "y", "don", "dona", "d"}


def _fold(value: str) -> str:
    """Lowercase, no accents, single spaces — for comparing with the notice."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.lower().split())


def _words(value: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", _fold(value)) if w not in _STOPWORDS]


def parse_index(page: str, provinces: tuple[str, ...] = PROVINCES) -> list[dict]:
    """Notary notices of the wanted provinces from a BOE-N daily notary index."""
    items, province = [], ""
    for heading, entry in _INDEX_TOKEN.findall(page or ""):
        if heading:
            province = html.unescape(heading).strip()
            continue
        match = re.search(r'href="(/boe_n/[^"]*?id=(BOE-N-[\d-]+))"', entry)
        if match and province in provinces:
            items.append({
                "id": match.group(2),
                "province": province,
                "url": "https://www.boe.es" + html.unescape(match.group(1)),
            })
    return items


def is_heir_declaration(text: str) -> bool:
    return bool(_DECLARATION.search(text or ""))


NO_ASSETS_REASON = "el aviso dice que no hay bienes"


def has_no_assets(text: str) -> bool:
    return bool(_NO_ASSETS.search(text or ""))


def _named_in(name: str, words: set[str]) -> bool:
    parts = _words(name)
    return len(parts) >= 2 and all(p in words for p in parts)


def _is_home_address(address: str, folded: str) -> bool:
    """True when the address appears where the notice talks about a home."""
    parts = _words(address)
    number = re.search(r"\d+", address)
    anchor = number.group(0) if number else (parts[-1] if parts else "")
    street = [p for p in parts if len(p) > 3 and not p.isdigit()]
    if not anchor or any(p not in folded for p in street):
        return False
    for match in re.finditer(rf"\b{re.escape(anchor)}\b", folded):
        before = folded[max(0, match.start() - 250):match.start()]
        home = max((m.start() for m in _HOME_CUE.finditer(before)), default=-1)
        office = max((m.start() for m in _OFFICE_CUE.finditer(before)), default=-1)
        if home > office:
            return True
    return False


def _dni(dni: str, deceased: str, folded: str) -> str:
    """Keep a DNI only if it is written right after the deceased's name."""
    wanted = re.sub(r"[^0-9a-z]", "", _fold(dni))
    surname = _words(deceased)[-1:]
    if len(wanted) < 7 or not surname:
        return ""
    for match in re.finditer(re.escape(surname[0]), folded):
        nearby = re.sub(r"[^0-9a-z]", "", folded[match.start():match.start() + 120])
        if wanted in nearby:
            return wanted.upper()
    return ""


def _renounced_in_text(name: str, folded: str) -> bool:
    """The notice says, right after this name, that the person renounced."""
    return any(
        _RENOUNCED_AFTER.search(folded[m.end():m.end() + 250])
        for m in re.finditer(re.escape(_fold(name)), folded)
    )


def _people(value) -> list[dict]:
    """The model sometimes answers with bare names instead of objects."""
    return [p if isinstance(p, dict) else {"nombre": str(p)} for p in value or []]


def _death_date(value: str, folded: str) -> str:
    """Drop the date the notary signed, which the model can mistake for the death."""
    value = (value or "").strip()
    signed = {
        f"{year}-{_MONTHS.index(month) + 1:02d}-{int(day):02d}"
        for day, month, year in _SIGNED.findall(folded)
        if month in _MONTHS
    }
    if not re.fullmatch(r"(19|20)\d\d-\d\d-\d\d", value) or value in signed:
        return ""
    return value


def build_record(text: str, data: dict) -> tuple[dict | None, str]:
    """Check the proposed fields against the notice.

    Returns (record, "") for a usable lead, or (None, reason in Spanish).
    """
    folded = _fold(text)
    words = set(_words(text))
    if has_no_assets(text):
        return None, NO_ASSETS_REASON

    deceased = [c for c in _people(data.get("causantes")) if _named_in(c.get("nombre"), words)]
    if not deceased:
        return None, "no se identifica al fallecido"

    deceased = [{**c, "nombre": strip_honorific(c["nombre"].strip())} for c in deceased]
    dead = {_fold(c["nombre"]) for c in deceased}
    renounced = {
        _fold(strip_honorific(p.get("nombre") or "")) for p in _people(data.get("renuncian"))
    }
    state_named = False
    renounced_named = False
    heirs: list[str] = []
    seen: set[str] = set()

    def add(person: dict, label: str) -> None:
        nonlocal state_named, renounced_named
        name = strip_honorific((person.get("nombre") or "").strip())
        key = _fold(name)
        if _STATE.search(key):
            state_named = True
        elif key in renounced or _renounced_in_text(name, folded):
            renounced_named = True
        elif key not in dead and key not in seen and _named_in(name, words):
            seen.add(key)
            heirs.append(f"{name} ({label})" if label else name)

    for person in _people(data.get("herederos")):
        add(person, (person.get("parentesco") or "").strip())
    if not heirs:
        surnames = {w for c in deceased for w in _words(c["nombre"])[1:]}
        for person in _people(data.get("solicitantes")):
            related = _RELATIVE.search(person.get("parentesco") or "")
            if related or surnames & set(_words(person.get("nombre"))[1:]):
                add(person, "solicitante")

    if not heirs:
        if renounced_named or renounced:
            return None, "el heredero nombrado renunció"
        if state_named:
            return None, "hereda el Estado"
        return None, "no nombra a ningún familiar"

    main = deceased[0]
    address = (main.get("ultimo_domicilio") or "").strip()
    has_number = bool(re.search(r"\d|\bs/n\b", address, re.IGNORECASE))
    if has_number:
        address = address if _is_home_address(address, folded) else ""
    elif not set(_words(address)) <= words:
        address = ""
    spouse = strip_honorific((main.get("conyuge_vivo") or "").strip())

    return {
        "causante": "; ".join(c["nombre"] for c in deceased),
        "dni": _dni(main.get("dni") or "", main["nombre"], folded),
        "fecha_fallecimiento": _death_date(main.get("fecha_fallecimiento"), folded),
        "domicilio": address,
        "domicilio_con_numero": bool(address) and has_number,
        "municipio": (main.get("municipio") or "").strip() if address else "",
        "conyuge_vivo": spouse if _named_in(spouse, words) else "",
        "herederos": heirs,
    }, ""
