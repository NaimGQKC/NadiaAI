"""Registry sheet: one row per lead with what a Registro de la Propiedad request needs.

A *nota simple* can be requested **by person** (titular DNI/NIE) or **by address**
(street + number + postal code + municipality [+ floor/door]). This export lays out,
per lead, everything needed for either route and says which one to use.

    python -m nadia_ai.registry_sheet --region Aragón            # → registry_sheet_aragon.xlsx
    python -m nadia_ai.registry_sheet --region Zaragoza --out sheet.csv --resolve
    python -m nadia_ai.registry_sheet --db other.db --region Aragón --all

Read-only on the database. Works on DBs that predate the ``codigo_postal`` columns;
``--resolve`` looks up missing postal codes on the fly (cached, never written back).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

from nadia_ai.utils import address_check
from nadia_ai.utils.postal import (
    EXACT,
    SOURCE_TEXT,
    STREET_ONLY,
    parse_address,
    resolve_postal_code,
)

logger = logging.getLogger("nadia_ai.registry_sheet")

# `leads.region` holds the province; accept a community name too.
REGION_PROVINCES = {
    "aragon": ["Zaragoza", "Huesca", "Teruel"],
}

HEADERS = [
    "Lead ID",
    "Nombre (causante)",
    "DNI/NIE",
    "Calle",
    "Número",
    "Piso/Puerta",
    "Código postal",
    "Confianza CP",
    "Municipio",
    "Provincia",
    "Ref. catastral",
    "Fecha fallecimiento",
    "Herederos",
    "Notaría / Juzgado",
    "URL edicto",
    "Comprobación dirección",
    "Ref. catastral del piso",
    "Mejor vía registral",
]

_CONFIDENCE_ES = {
    EXACT: "exacto (nº de portal)",
    STREET_ONLY: "solo calle",
    SOURCE_TEXT: "indicado en el edicto",
    "": "",
}


def _norm(s: str) -> str:
    return (
        "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn")
        .lower()
        .strip()
    )


def expand_regions(arg: str) -> list[str]:
    """'Aragón' → [Zaragoza, Huesca, Teruel]; 'Zaragoza,Huesca' → both; else passthrough."""
    out: list[str] = []
    for part in re.split(r"[,;]", arg):
        part = part.strip()
        if part:
            out.extend(REGION_PROVINCES.get(_norm(part), [part]))
    return out


def best_registry_route(
    nif: str, street: str, number: str, postal_code: str, municipality: str, ref_catastral: str = "",
    address_status: str = "",
) -> str:
    """Which nota-simple request to file. By person when a DNI/NIE is known (it is the
    unambiguous key and covers every property of the deceased); otherwise by address,
    unless the address check (utils/address_check.py) found it unusable."""
    if (nif or "").strip():
        return f"Por persona (titular {nif.strip()})"
    if address_status in address_check.BAD:
        return "No pedir por finca — la dirección no figura en el Catastro (revisar municipio)"
    if address_status == address_check.NEEDS_UNIT:
        return "Por finca — incompleto (falta el piso)"
    if street and number and postal_code and municipality:
        extra = f"; ref. catastral {ref_catastral}" if ref_catastral else ""
        return "Por finca (dirección + CP)" + extra
    if street:
        missing = [
            n
            for n, v in (("nº", number), ("CP", postal_code), ("municipio", municipality))
            if not v
        ]
        return "Por finca — incompleto (falta " + ", ".join(missing) + ")"
    return "Sin datos — pedir DNI/domicilio a la notaría"


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(leads)")}


def _edict_url(source_urls: str) -> str:
    try:
        urls = json.loads(source_urls or "[]")
    except ValueError:
        return ""
    urls = [u for u in urls if isinstance(u, str)]
    return next((u for u in urls if "boe.es" in u), urls[0] if urls else "")


def _heirs(heir_json: str, heir_name: str) -> str:
    try:
        names = [n for n in json.loads(heir_json or "[]") if isinstance(n, str) and n.strip()]
    except ValueError:
        names = []
    if not names and heir_name:
        names = [heir_name]
    return "; ".join(names)


def build_rows(
    conn: sqlite3.Connection,
    regions: list[str] | None = None,
    *,
    include_all: bool = False,
    resolve: bool = False,
    cache_path: str | None = None,
    network: bool = True,
    lead_ids: list[int] | None = None,
) -> list[list[str]]:
    """One row per lead. By default only actionable leads (a DNI/NIE or a street).

    ``lead_ids`` restricts the sheet to those leads (the board's selected/filtered rows)."""
    cols = _columns(conn)
    cp_expr = "COALESCE(codigo_postal,'')" if "codigo_postal" in cols else "''"
    conf_expr = "COALESCE(cp_confidence,'')" if "cp_confidence" in cols else "''"
    check_expr = (
        "COALESCE(address_check,''), COALESCE(address_check_detail,''), COALESCE(address_refs,'[]')"
        if "address_check" in cols
        else "'', '', '[]'"
    )
    sql = f"""
        SELECT id, causante, COALESCE(nif,''), COALESCE(direccion,''), COALESCE(localidad,''),
               COALESCE(region,''), COALESCE(referencia_catastral,''),
               COALESCE(NULLIF(date_of_death,''), COALESCE(fecha_fallecimiento,'')),
               COALESCE(heir_names_json,'[]'), COALESCE(heir_name,''), COALESCE(juzgado,''),
               COALESCE(source_urls,'[]'), {cp_expr}, {conf_expr}, {check_expr}
        FROM leads
        WHERE COALESCE(subsource,'') NOT IN ('Traspasos','BORME-I')
    """
    params: list = []
    if regions:
        sql += f" AND region IN ({','.join('?' for _ in regions)})"
        params += regions
    if lead_ids is not None:
        ids = [int(i) for i in lead_ids]
        sql += f" AND id IN ({','.join('?' for _ in ids)})"
        params += ids
    sql += " ORDER BY region, localidad, id"

    rows: list[list[str]] = []
    for (
        lead_id,
        name,
        nif,
        direccion,
        loc,
        region,
        rc,
        died,
        heirs_json,
        heir_name,
        office,
        urls,
        cp,
        conf,
        check,
        check_detail,
        check_refs,
    ) in conn.execute(sql, params).fetchall():
        p = parse_address(direccion)
        if not include_all and not (nif.strip() or p.street):
            continue
        if not cp and p.postal_code:
            cp, conf = p.postal_code, SOURCE_TEXT
        if not cp and resolve and p.street and loc:
            r = resolve_postal_code(
                p.street, p.number, loc, region, cache_path=cache_path, network=network
            )
            cp, conf = r.postal_code, r.confidence
        rows.append(
            [
                str(lead_id),
                name or "",
                nif.strip(),
                p.street,
                p.number,
                p.unit,
                cp,
                _CONFIDENCE_ES.get(conf, conf),
                loc,
                region,
                rc,
                died,
                _heirs(heirs_json, heir_name),
                office,
                _edict_url(urls),
                address_check.describe(check, check_detail),
                " / ".join(json.loads(check_refs or "[]")),
                best_registry_route(nif, p.street, p.number, cp, loc, rc, check),
            ]
        )
    return rows


# Blank columns appended when the sheet doubles as a results form: fill them in and
# re-import with ``registry_checks.import_results_csv`` (or the board's "Importar").
RESULT_HEADERS = [
    "Resultado",
    "Titular",
    "Cuota",
    "Descripción finca",
    "Coste (€)",
    "Fecha consulta",
    "Notas",
]
RESULT_CHOICES = ["Titular confirmado", "Otro titular", "Sin propiedad", "No encontrado"]


def write_sheet(rows: list[list[str]], out: Path, headers: list[str] | None = None) -> Path:
    """Write ``rows`` as .xlsx or .csv. ``headers`` defaults to :data:`HEADERS`; pass
    ``HEADERS + RESULT_HEADERS`` (rows padded with blanks) for a fill-in-and-import sheet."""
    headers = headers or HEADERS
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".xlsx":
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = "Hoja registral"
        ws.append(headers)
        for r in rows:
            ws.append(r)
        for c in ws[1]:
            c.font = Font(bold=True)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for i, h in enumerate(headers, 1):
            width = max([len(h)] + [len(str(r[i - 1])) for r in rows[:200] if i - 1 < len(r)]) + 2
            ws.column_dimensions[get_column_letter(i)].width = min(width, 60)
        if "Resultado" in headers and rows:
            from openpyxl.worksheet.datavalidation import DataValidation

            col = get_column_letter(headers.index("Resultado") + 1)
            dv = DataValidation(
                type="list", formula1='"' + ",".join(RESULT_CHOICES) + '"', allow_blank=True
            )
            ws.add_data_validation(dv)
            dv.add(f"{col}2:{col}{len(rows) + 1}")
        wb.save(out)
    else:
        # utf-8-sig so Excel opens accents correctly; ';' is Excel's default in es-ES.
        with out.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(headers)
            w.writerows(rows)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m nadia_ai.registry_sheet", description=__doc__)
    ap.add_argument("--region", default="", help="community or province(s), e.g. Aragón")
    ap.add_argument("--db", default="", help="SQLite DB (default: NADIA_DB_PATH)")
    ap.add_argument("--out", default="", help="output .xlsx or .csv")
    ap.add_argument("--all", action="store_true", help="include leads with no DNI and no street")
    ap.add_argument("--resolve", action="store_true", help="look up missing postal codes (cached)")
    args = ap.parse_args(argv)

    if args.db:
        db_path = Path(args.db)
    else:
        from nadia_ai.config import DB_PATH

        db_path = Path(DB_PATH)
    out = Path(args.out or f"registry_sheet_{_norm(args.region).replace(' ', '_') or 'all'}.xlsx")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = build_rows(
            conn,
            expand_regions(args.region) if args.region else None,
            include_all=args.all,
            resolve=args.resolve,
        )
    finally:
        conn.close()
    write_sheet(rows, out)
    print(f"{len(rows)} rows → {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
