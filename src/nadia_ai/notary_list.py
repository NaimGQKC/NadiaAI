"""Daily Aragón list of notary heir declarations: who died, heirs, last home.

    python -m nadia_ai.notary_list

Reads the BOE notary notices of the last 90 days (BOE takes them down after
about three months, so older entries are forgotten too) and writes an Excel file
to <data dir>/exports. Logs carry counts only, never names: the CI logs of this
repository may be visible to others.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from nadia_ai.notary import (
    NO_ASSETS_REASON,
    build_record,
    has_no_assets,
    is_heir_declaration,
    parse_index,
)

logger = logging.getLogger("nadia_ai.notary_list")

KEEP_DAYS = 90
INDEX_URL = "https://www.boe.es/boe_n/dias/{:%Y/%m/%d}/index.php?l=N&e=NOT999999"

PROMPT = """Lee este anuncio notarial español y responde SOLO con JSON:
{{"causantes": [{{"nombre": "", "dni": null, "fecha_fallecimiento": "AAAA-MM-DD",
   "ultimo_domicilio": null, "municipio": null, "conyuge_vivo": null}}],
 "herederos": [{{"nombre": "", "parentesco": ""}}],
 "renuncian": [],
 "solicitantes": [{{"nombre": "", "parentesco": ""}}]}}

Reglas:
- causantes: los fallecidos cuya herencia se declara.
- ultimo_domicilio: la dirección donde vivía el FALLECIDO, copiada tal cual, con calle
  y número si aparecen (si solo consta el pueblo o ciudad, pon eso). Nunca la de la
  notaría ni la del solicitante.
- dni: solo el del fallecido.
- herederos: personas VIVAS señaladas como herederas, con nombre y apellidos completos
  (si varias comparten apellidos, repítelos en cada una).
  No incluyas a quien falleció antes ni al fallecido, ni a parientes que el anuncio
  menciona pero no llama a heredar.
- renuncian: quienes renunciaron a la herencia.
- solicitantes: quien pide el acta, con su parentesco si consta.
- No inventes nada. Usa null o [] si no consta.

Anuncio:
{text}"""

COLUMNS = [
    ("Nuevo", 8), ("Publicado", 11), ("Fallecido", 32), ("DNI (si consta)", 14),
    ("Fecha fallecimiento", 13), ("Último domicilio", 46), ("Calle y número", 9),
    ("Municipio", 16), ("Ref. catastral (edificio)", 18), ("Cónyuge viudo/a", 28),
    ("Herederos", 70), ("Aviso BOE", 40),
]


def update(cache: dict, items: list[dict], *, fetch_text, extract, lookup_rc, today: date) -> dict:
    """Process the notices not seen before; drop the expired ones."""
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    for key in [k for k, v in cache.items() if v["day"] < cutoff]:
        del cache[key]

    stats = {"added": 0, "rejected": 0, "failed": 0}
    for item in items:
        if item["id"] in cache or item["day"] < cutoff:
            continue
        text = " ".join((fetch_text(item["url"]) or "").split())
        if not text:
            stats["failed"] += 1
            continue
        entry = {"day": item["day"], "province": item["province"], "url": item["url"],
                 "first_seen": today.isoformat(), "record": None, "reason": ""}
        if is_heir_declaration(text) and has_no_assets(text):
            entry["reason"] = NO_ASSETS_REASON
            stats["rejected"] += 1
        elif is_heir_declaration(text):
            data = extract(text)
            if data is None:
                stats["failed"] += 1
                continue
            record, entry["reason"] = build_record(text, data)
            if record:
                record["ref_catastral"] = ""
                if record["domicilio_con_numero"]:
                    record["ref_catastral"] = lookup_rc(
                        item["province"], record["municipio"], record["domicilio"]
                    ) or ""
                entry["record"] = record
                stats["added"] += 1
            else:
                stats["rejected"] += 1
        cache[item["id"]] = entry
    return stats


def _sheet(book: Workbook, title: str, headers: list[tuple[str, int]], rows: list[list]):
    sheet = book.create_sheet(title)
    sheet.append([h for h, _ in headers])
    for row in rows:
        sheet.append(row)
    for i, (_, width) in enumerate(headers, 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
        sheet.cell(1, i).font = Font(bold=True, color="FFFFFF")
        sheet.cell(1, i).fill = PatternFill("solid", fgColor="1F4E79")
    for line in sheet.iter_rows(min_row=2):
        for cell in line:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if str(cell.value or "").startswith("https://"):
                cell.hyperlink = cell.value
    sheet.freeze_panes = "A2"
    return sheet


def write_workbook(cache: dict, path: Path, today: date) -> Path:
    book = Workbook()
    book.remove(book.active)
    usable = [e for e in cache.values() if e["record"]]
    # Street addresses first, newest first within each group.
    usable.sort(key=lambda e: e["day"], reverse=True)
    usable.sort(key=lambda e: not e["record"]["domicilio_con_numero"])

    def row(entry: dict) -> list:
        r = entry["record"]
        return [
            "Sí" if entry["first_seen"] == today.isoformat() else "", entry["day"],
            r["causante"], r["dni"], r["fecha_fallecimiento"], r["domicilio"],
            "Sí" if r["domicilio_con_numero"] else "No", r["municipio"],
            r["ref_catastral"], r["conyuge_vivo"], "\n".join(r["herederos"]), entry["url"],
        ]

    _sheet(book, "Zaragoza", COLUMNS, [row(e) for e in usable if e["province"] == "ZARAGOZA"])
    _sheet(book, "Huesca y Teruel", COLUMNS,
           [row(e) for e in usable if e["province"] != "ZARAGOZA"])
    _sheet(book, "Descartados", [("Publicado", 11), ("Provincia", 12), ("Motivo", 40),
                                 ("Aviso BOE", 60)],
           [[e["day"], e["province"].title(), e["reason"], e["url"]]
            for e in sorted(cache.values(), key=lambda e: e["day"], reverse=True) if e["reason"]])
    _sheet(book, "Guía", [("Cómo usar esta lista", 110)], [[line] for line in (
        "Cada fila es un aviso de un notario en el BOE: declaración de herederos sin testamento.",
        "El último domicilio es donde vivía el fallecido. No prueba que fuera suyo.",
        "La nota simple confirma la propiedad y qué parte tenía (por ejemplo, el 50%).",
        "Si hay cónyuge viudo/a, puede que la mitad de la vivienda sea suya.",
        "Sin calle y número: se puede pedir la búsqueda en el Registro por nombre y DNI.",
        "La referencia catastral es del edificio, no necesariamente del piso.",
        "Los enlaces del BOE dejan de funcionar a los tres meses, más o menos.",
    )])
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path


def delete_expired_workbooks(folder: Path, today: date) -> None:
    """Old lists hold personal data whose notices BOE has already taken down."""
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    for path in folder.glob("herederos_aragon_*.xlsx"):
        if path.stem.rsplit("_", 1)[-1] < cutoff:
            path.unlink()


# ── Network edges ──────────────────────────────────────────────────────────

def fetch_items(today: date) -> list[dict]:
    from nadia_ai.scrapers import boe

    items = []
    for back in range(KEEP_DAYS):
        day = today - timedelta(days=back)
        if day.weekday() == 6:  # no BOE on Sundays
            continue
        response = boe._boe_get(INDEX_URL.format(day))
        if response.status_code != 200:  # Saturdays and holidays have no notices
            continue
        items += [{**i, "day": day.isoformat()} for i in parse_index(response.text)]
    return items


def fetch_text(url: str) -> str:
    from nadia_ai.scrapers.boe import extract_pdf_text

    time.sleep(0.5)
    return extract_pdf_text(url)


def extract(text: str) -> dict | None:
    from nadia_ai.utils.extraction import _extract_via_llm

    return _extract_via_llm(PROMPT.format(text=text[:12000]))


def lookup_rc(province: str, town: str, address: str) -> str:
    from nadia_ai.catastro import lookup_rc_by_address

    rc, _reason = lookup_rc_by_address(province, town, address)
    return rc or ""


def data_dir() -> Path:
    return Path(os.getenv("NADIA_DATA_DIR") or Path.home() / "nadia-ai-data")


def main() -> int:
    from nadia_ai import config  # also loads .env

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # The shared scraper and lookup modules log URLs and addresses; keep them quiet.
    for noisy in ("nadia_ai.scrapers.boe", "nadia_ai.catastro", "pdfminer"):
        logging.getLogger(noisy).setLevel(logging.CRITICAL)
    if not config.EXTRACTION_API_KEY:
        logger.error("EXTRACTION_API_KEY is not set")
        return 1

    today = date.today()
    cache_path = data_dir() / "notary_cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}

    items = fetch_items(today)
    if not items:
        logger.error("BOE returned no Aragón notary notices — not writing a list")
        return 1
    stats = update(cache, items, fetch_text=fetch_text, extract=extract,
                   lookup_rc=lookup_rc, today=today)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    path = write_workbook(cache, data_dir() / "exports" / f"herederos_aragon_{today}.xlsx", today)

    delete_expired_workbooks(path.parent, today)

    usable = [e for e in cache.values() if e["record"]]
    zaragoza = [e for e in usable if e["province"] == "ZARAGOZA"]
    logger.info(
        "%d notices | new %d, rejected %d, failed %d | list: %d leads (%d Zaragoza, "
        "%d of those with street address)",
        len(items), stats["added"], stats["rejected"], stats["failed"], len(usable),
        len(zaragoza), sum(e["record"]["domicilio_con_numero"] for e in zaragoza),
    )
    logger.info("Saved: %s", path)

    if os.getenv("NADIA_SEND_EMAIL") == "1" and stats["added"]:
        from nadia_ai.delivery import email_notary_list

        email_notary_list(path, stats["added"])

    # Fail the run when most new notices could not be read (dead model key, BOE down).
    done = stats["added"] + stats["rejected"]
    return 1 if stats["failed"] > max(3, done) else 0


if __name__ == "__main__":
    sys.exit(main())
