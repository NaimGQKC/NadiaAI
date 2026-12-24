"""Anti-hallucination gate: an extracted value must be in the document it came from.

An LLM can return a fluent name, street or date that the notice never printed. Such a
value looks like good data downstream (an invented cadastral reference can even exist),
so everything the model returns is checked against the source text and dropped if absent.
Comparison ignores case, accents and punctuation, and tolerates OCR that glues words.
"""

from __future__ import annotations

import re
import unicodedata

_MONTHS = (
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre"
).split()
_FILLER = {"de", "del", "la", "las", "los", "el", "y", "i", "don", "dona", "d", "da"}
# words an address may carry that the notice abbreviates or omits
_ADDRESS_FILLER = _FILLER | {
    "calle", "c", "cl", "avenida", "avda", "av", "plaza", "pza", "paseo", "camino", "carretera",
    "ctra", "ronda", "travesia", "numero", "num", "n", "piso", "planta", "puerta", "pta",
    "escalera", "esc", "portal", "bajo", "cp", "o", "a", "espana",
}  # fmt: skip


def _plain(s: str) -> str:
    s = unicodedata.normalize("NFD", (s or "").replace("º", " ").replace("ª", " "))
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z]+|\d+", _plain(s))


class SourceText:
    """The source document, indexed once for many lookups."""

    def __init__(self, text: str):
        self.sequence = _words(text)
        self.words = set(self.sequence)
        self.glued = "".join(self.sequence)

    def _has(self, word: str) -> bool:
        return word in self.words or (len(word) >= 5 and not word.isdigit() and word in self.glued)

    def has_name(self, name: str) -> bool:
        """Every word of the name is printed. Not necessarily together: "sus hermanas doña
        Ana y doña Luisa Gil Mur" legitimately yields "Ana Gil Mur"."""
        words = [w for w in _words(name) if w not in _FILLER]
        return bool(words) and all(self._has(w) for w in words)

    def has_address(self, address: str) -> bool:
        """The street's words are printed and its number follows them closely."""
        words = _words(address)
        numbers = [w for w in words if w.isdigit() and len(w) <= 4]
        street = []
        for w in words:
            if w.isdigit():
                break
            if w not in _ADDRESS_FILLER:
                street.append(w)
        if not street or not all(self._has(w) for w in street):
            return False
        if not numbers:
            return True
        last = street[-1]
        for i, w in enumerate(self.sequence):
            if w != last and not (len(last) >= 5 and last in w):
                continue
            if numbers[0].lstrip("0") in {x.lstrip("0") for x in self.sequence[i + 1 : i + 7]}:
                return True
        return False

    def has_reference(self, ref: str) -> bool:
        ref = "".join(_words(ref))
        return len(ref) >= 14 and ref in self.glued

    def has_date(self, iso: str) -> bool:
        """The date is printed in digits, with the month's name, or spelled out."""
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso or "")
        if not m:
            return False
        year, month, day = (int(x) for x in m.groups())
        if not 1 <= month <= 12:
            return False
        name = _MONTHS[month - 1]
        months = {name, "setiembre"} if month == 9 else {name}
        spelled_year, spelled_day = _spell_year(year), _spell(day)
        seq = [w.lstrip("0") or w for w in self.sequence]
        for i, w in enumerate(seq):
            if w not in months and w != str(month):
                continue
            before, after = seq[max(0, i - 5) : i], seq[i + 1 : i + 11]
            tail = " ".join(after)
            if w == str(month):  # 12/03/2026, 12.03.26 or 2026-03-12
                if before[-1:] == [str(day)] and after[:1] in ([str(year)], [str(year % 100)]):
                    return True
                if before[-1:] == [str(year)] and after[:1] == [str(day)]:
                    return True
                continue
            day_ok = str(day) in before or " ".join(before).endswith((spelled_day + " de", spelled_day))
            # "2026", or with a thousands separator: "2.026" → "2", "26"
            dotted = [str(year // 1000), str(year % 1000)]
            year_ok = str(year) in after or any(after[j : j + 2] == dotted for j in range(len(after)))
            if day_ok and (year_ok or spelled_year in tail):
                return True
        return False


_UNITS = (
    "cero uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece catorce quince "
    "dieciseis diecisiete dieciocho diecinueve veinte veintiuno veintidos veintitres "
    "veinticuatro veinticinco veintiseis veintisiete veintiocho veintinueve"
).split()
_TENS = {3: "treinta", 4: "cuarenta", 5: "cincuenta", 6: "sesenta", 7: "setenta", 8: "ochenta", 9: "noventa"}


def _spell(n: int) -> str:
    if n < 30:
        return _UNITS[n]
    return _TENS[n // 10] + (f" y {_UNITS[n % 10]}" if n % 10 else "")


def _spell_year(year: int) -> str:
    head = "dos mil" if year >= 2000 else "mil novecientos"
    return f"{head} {_spell(year % 100)}" if year % 100 else head


def drop_ungrounded(data: dict, text: str) -> tuple[dict, list[str]]:
    """Return ``data`` without the values the text does not support, and what was dropped."""
    src, out, dropped = SourceText(text), dict(data), []
    checks = {
        "deceased_name": src.has_name,
        "property_address": src.has_address,
        "referencia_catastral": src.has_reference,
        "date_of_death": src.has_date,
    }
    for key, ok in checks.items():
        value = out.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        if value and not ok(str(value)):
            out[key] = None
            dropped.append(key)
    heirs = out.get("list_of_heirs") or []
    kept = [h for h in heirs if src.has_name(str(h))]
    if len(kept) != len(heirs):
        dropped.append(f"list_of_heirs x{len(heirs) - len(kept)}")
        out["list_of_heirs"] = kept
    return out, dropped
