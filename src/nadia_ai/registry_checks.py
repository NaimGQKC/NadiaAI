"""Registry checks: the measured answer to "does the deceased actually own property?".

Every lead is a *death notice*; whether the deceased owned a flat or house is the
question the whole product rests on, and it was never measured. Each nota simple (or
equivalent registry lookup) the agent pays for is logged here, one row per lookup, so
the board can show the **ownership rate** and what a confirmed owner costs.

Results (per lookup)::

    owner_confirmed   the registry shows the deceased as owner (the lead is real)
    owner_other       a property exists at the address but another person owns it
    no_property       the deceased owns nothing (lookup by person came back empty)
    not_found         inconclusive: bad data, no match, finca not located

Routes: ``persona`` (by DNI/NIE or name), ``finca`` (by address / CP),
``catastral`` (by referencia catastral) or ``otra``.

Metrics semantics (see :func:`metrics`)
---------------------------------------
* The **ownership rate is per lead**, not per lookup: a lead re-checked by a second
  route counts once — ``owner_confirmed`` if *any* lookup confirmed it, else the result
  of its latest lookup. ``None`` (never ``0.0``) means "not measured yet".
* ``ownership_rate_conclusive`` leaves out leads whose outcome is ``not_found``.
* Per-route rates are per lookup (they answer "which route works?"); per-source rates
  are per lead (they answer "which source finds owners?").
* ``cost_per_confirmed_eur`` = total spent on *all* lookups / confirmed-owner leads, so
  misses are paid for by the hits — the real acquisition cost of an owner lead.

    python -m nadia_ai.registry_checks metrics [--db FILE]
    python -m nadia_ai.registry_checks import results.csv [--db FILE]
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sqlite3
import unicodedata
from datetime import UTC, datetime

logger = logging.getLogger("nadia_ai.registry_checks")

RESULTS = ("owner_confirmed", "owner_other", "no_property", "not_found")
ROUTES = ("persona", "finca", "catastral", "otra")

RESULT_LABELS_ES = {
    "owner_confirmed": "Titular confirmado",
    "owner_other": "Otro titular",
    "no_property": "Sin propiedad",
    "not_found": "No encontrado",
}
ROUTE_LABELS_ES = {
    "persona": "Por persona",
    "finca": "Por finca",
    "catastral": "Por ref. catastral",
    "otra": "Otra vía",
}


# ~€9.02 per nota simple (docs/contact_methods.md); the form pre-fills it so logging is
# one click. Override per deployment with NADIA_NOTA_SIMPLE_EUR.
def default_cost_eur() -> float:
    try:
        return float(os.getenv("NADIA_NOTA_SIMPLE_EUR", "9.02"))
    except ValueError:
        return 9.02


_SCHEMA = """
CREATE TABLE IF NOT EXISTS registry_checks (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id              INTEGER NOT NULL,
    route                TEXT NOT NULL,
    checked_at           TEXT NOT NULL,
    cost_eur             REAL,
    result               TEXT NOT NULL,
    owner_name           TEXT NOT NULL DEFAULT '',
    share                TEXT NOT NULL DEFAULT '',
    property_description TEXT NOT NULL DEFAULT '',
    referencia_catastral TEXT NOT NULL DEFAULT '',
    notes                TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_registry_checks_lead ON registry_checks(lead_id);
CREATE INDEX IF NOT EXISTS idx_registry_checks_result ON registry_checks(result);
"""

_COLUMNS = (
    "id, lead_id, route, checked_at, cost_eur, result, owner_name, share, "
    "property_description, referencia_catastral, notes"
)


def init_registry_checks_schema(conn: sqlite3.Connection) -> None:
    """Create the ``registry_checks`` table if missing. Idempotent; safe on every start."""
    conn.executescript(_SCHEMA)
    conn.commit()


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------


def _fold(s: str) -> str:
    """Lowercase, accent-free, alnum-and-underscore key ('Vía registral' → 'via_registral')."""
    s = "".join(
        c for c in unicodedata.normalize("NFD", str(s or "")) if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


_RESULT_ALIASES = {
    "owner_confirmed": "owner_confirmed",
    "titular_confirmado": "owner_confirmed",
    "confirmado": "owner_confirmed",
    "propietario": "owner_confirmed",
    "propietario_confirmado": "owner_confirmed",
    "es_titular": "owner_confirmed",
    "si": "owner_confirmed",
    "owner_other": "owner_other",
    "otro_titular": "owner_other",
    "otro_propietario": "owner_other",
    "otro": "owner_other",
    "no_property": "no_property",
    "sin_propiedad": "no_property",
    "sin_propiedades": "no_property",
    "no_tiene": "no_property",
    "no": "no_property",
    "not_found": "not_found",
    "no_encontrado": "not_found",
    "no_localizado": "not_found",
    "sin_resultado": "not_found",
}

_ROUTE_ALIASES = {
    "persona": "persona",
    "por_persona": "persona",
    "titular": "persona",
    "finca": "finca",
    "por_finca": "finca",
    "direccion": "finca",
    "catastral": "catastral",
    "ref_catastral": "catastral",
    "referencia_catastral": "catastral",
    "otra": "otra",
    "otro": "otra",
}


def normalize_result(value: str) -> str:
    """Map a code or a Spanish label ('Titular confirmado') to a RESULTS code, '' if unknown."""
    return _RESULT_ALIASES.get(_fold(value), "")


def normalize_route(value: str) -> str:
    """Map a code or text ('Por persona (titular 123X)') to a ROUTES code, '' if unknown."""
    key = _fold(value)
    if key in _ROUTE_ALIASES:
        return _ROUTE_ALIASES[key]
    for prefix, code in (("por_persona", "persona"), ("por_finca", "finca")):
        if key.startswith(prefix):
            return code
    return ""


def parse_cost(value) -> float | None:
    """'9,02 €' / '9.02' / 9 → 9.02; blank → None; garbage or negative → ValueError."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        cost = float(value)
    else:
        s = re.sub(r"[€\s]|eur(?:os?)?", "", str(value), flags=re.I)
        if not s:
            return None
        if "," in s and "." in s:  # 1.234,56 (es) or 1,234.56 (en): the later mark is decimal
            if s.rfind(",") > s.rfind("."):
                s = s.replace(".", "").replace(",", ".")
            else:
                s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
        try:
            cost = float(s)
        except ValueError:
            raise ValueError(f"coste no válido: {value!r}") from None
    if cost < 0 or cost != cost:
        raise ValueError(f"coste no válido: {value!r}")
    return round(cost, 2)


def _parse_date(value: str) -> str:
    """ISO / dd/mm/yyyy / dd-mm-yyyy → ISO-8601 UTC timestamp; ValueError otherwise."""
    s = (value or "").strip()
    m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", s)
    if m:
        d, mo, y = (int(x) for x in m.groups())
        return datetime(y, mo, d, tzinfo=UTC).isoformat()
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"fecha no válida: {value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def default_route_for_lead(conn: sqlite3.Connection, lead_id: int) -> str:
    """'persona' when the lead has a DNI/NIE (the unambiguous key), else 'finca'."""
    row = conn.execute("SELECT nif FROM leads WHERE id = ?", (lead_id,)).fetchone()
    return "persona" if row and (row[0] or "").strip() else "finca"


# ---------------------------------------------------------------------------
# Core API
# ---------------------------------------------------------------------------


def record_check(
    conn: sqlite3.Connection,
    lead_id: int,
    route: str,
    result: str,
    *,
    cost_eur: float | str | None = None,
    owner_name: str = "",
    share: str = "",
    property_description: str = "",
    referencia_catastral: str = "",
    notes: str = "",
    checked_at: str | None = None,
) -> int:
    """Log one registry lookup. Returns the new row id.

    Raises ``ValueError`` for an unknown lead, route, result, or a bad cost/date, so a
    typo never silently pollutes the ownership rate.
    """
    init_registry_checks_schema(conn)
    route = normalize_route(route) or route
    if route not in ROUTES:
        raise ValueError(f"Vía no válida: {route!r}. Opciones: {', '.join(ROUTES)}")
    result = normalize_result(result) or result
    if result not in RESULTS:
        raise ValueError(f"Resultado no válido: {result!r}. Opciones: {', '.join(RESULTS)}")
    if not conn.execute("SELECT 1 FROM leads WHERE id = ?", (lead_id,)).fetchone():
        raise ValueError(f"Lead desconocido: {lead_id}")
    cost = parse_cost(cost_eur)
    when = _parse_date(checked_at) if checked_at else datetime.now(UTC).isoformat()
    cur = conn.execute(
        """
        INSERT INTO registry_checks
            (lead_id, route, checked_at, cost_eur, result, owner_name, share,
             property_description, referencia_catastral, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            lead_id,
            route,
            when,
            cost,
            result,
            (owner_name or "").strip(),
            (share or "").strip(),
            (property_description or "").strip(),
            (referencia_catastral or "").strip(),
            (notes or "").strip(),
        ),
    )
    conn.commit()
    logger.info("Registry check logged: lead_id=%s route=%s result=%s", lead_id, route, result)
    return int(cur.lastrowid)


def list_checks(
    conn: sqlite3.Connection, lead_id: int | None = None, *, limit: int = 500
) -> list[dict]:
    """Checks newest first, optionally for one lead."""
    init_registry_checks_schema(conn)
    sql = f"SELECT {_COLUMNS} FROM registry_checks"
    params: list = []
    if lead_id is not None:
        sql += " WHERE lead_id = ?"
        params.append(lead_id)
    sql += " ORDER BY checked_at DESC, id DESC LIMIT ?"
    params.append(limit)
    cols = [c.strip() for c in _COLUMNS.split(",")]
    return [dict(zip(cols, r, strict=True)) for r in conn.execute(sql, params).fetchall()]


def delete_check(conn: sqlite3.Connection, check_id: int) -> bool:
    """Remove a mistyped check. True if a row was deleted."""
    init_registry_checks_schema(conn)
    cur = conn.execute("DELETE FROM registry_checks WHERE id = ?", (check_id,))
    conn.commit()
    return cur.rowcount > 0


def latest_results(conn: sqlite3.Connection, lead_ids: list[int]) -> dict[int, str]:
    """lead_id → effective result (``owner_confirmed`` if any lookup confirmed, else latest)."""
    if not lead_ids:
        return {}
    init_registry_checks_schema(conn)
    out: dict[int, str] = {}
    for i in range(0, len(lead_ids), 500):
        chunk = lead_ids[i : i + 500]
        q = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT lead_id, result FROM registry_checks WHERE lead_id IN ({q}) "
            "ORDER BY checked_at ASC, id ASC",
            chunk,
        ).fetchall()
        for lead_id, result in rows:
            if out.get(lead_id) != "owner_confirmed":
                out[lead_id] = result
    return out


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _source_of(sub: str, sources_json: str) -> str:
    if (sub or "").strip():
        return sub.strip()
    try:
        srcs = json.loads(sources_json or "[]")
    except ValueError:
        srcs = []
    first = next((s for s in srcs if isinstance(s, str) and s.strip()), "")
    return first or "desconocida"


def metrics(conn: sqlite3.Connection) -> dict:
    """Ownership rate overall / per route / per source, plus what it costs. See module doc."""
    init_registry_checks_schema(conn)
    checks = list_checks(conn, limit=1_000_000)

    # ── per lead ─────────────────────────────────────────────────────────
    per_lead: dict[int, str] = {}
    for c in sorted(checks, key=lambda c: (c["checked_at"], c["id"])):
        if per_lead.get(c["lead_id"]) != "owner_confirmed":
            per_lead[c["lead_id"]] = c["result"]
    counts = dict.fromkeys(RESULTS, 0)
    for res in per_lead.values():
        counts[res] += 1
    n_leads = len(per_lead)

    # ── costs ────────────────────────────────────────────────────────────
    costs = [c["cost_eur"] for c in checks if c["cost_eur"] is not None]
    total_cost = round(sum(costs), 2)
    confirmed = counts["owner_confirmed"]

    # ── per route (per lookup) ───────────────────────────────────────────
    by_route: dict[str, dict] = {}
    for c in checks:
        r = by_route.setdefault(c["route"], {"checks": 0, "owner_confirmed": 0, "_costs": []})
        r["checks"] += 1
        r["owner_confirmed"] += c["result"] == "owner_confirmed"
        if c["cost_eur"] is not None:
            r["_costs"].append(c["cost_eur"])
    for r in by_route.values():
        cs = r.pop("_costs")
        r["ownership_rate"] = _rate(r["owner_confirmed"], r["checks"])
        r["avg_cost_eur"] = round(sum(cs) / len(cs), 2) if cs else None

    # ── per source (per lead) ────────────────────────────────────────────
    by_source: dict[str, dict] = {}
    if per_lead:
        q = ",".join("?" for _ in per_lead)
        src_rows = conn.execute(
            "SELECT id, COALESCE(subsource,''), COALESCE(sources,'[]') "
            f"FROM leads WHERE id IN ({q})",
            list(per_lead),
        ).fetchall()
        src_of = {r[0]: _source_of(r[1], r[2]) for r in src_rows}
        for lead_id, res in per_lead.items():
            s = by_source.setdefault(
                src_of.get(lead_id, "desconocida"), {"leads": 0, "owner_confirmed": 0}
            )
            s["leads"] += 1
            s["owner_confirmed"] += res == "owner_confirmed"
        for s in by_source.values():
            s["ownership_rate"] = _rate(s["owner_confirmed"], s["leads"])

    return {
        "checks": len(checks),
        "leads_checked": n_leads,
        "owner_confirmed": confirmed,
        "owner_other": counts["owner_other"],
        "no_property": counts["no_property"],
        "not_found": counts["not_found"],
        "ownership_rate": _rate(confirmed, n_leads),
        "ownership_rate_conclusive": _rate(confirmed, n_leads - counts["not_found"]),
        "total_cost_eur": total_cost,
        "avg_cost_eur": round(total_cost / len(costs), 2) if costs else None,
        "checks_with_cost": len(costs),
        "cost_per_confirmed_eur": round(total_cost / confirmed, 2) if confirmed and costs else None,
        "by_route": by_route,
        "by_source": by_source,
    }


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------

_HEADER_ALIASES = {
    "lead_id": ("lead_id", "lead", "id", "id_lead"),
    "result": ("result", "resultado"),
    "route": ("route", "ruta", "via", "via_registral", "mejor_via_registral"),
    "cost_eur": ("cost_eur", "coste", "coste_eur", "precio", "importe"),
    "owner_name": ("owner_name", "titular", "propietario", "nombre_titular"),
    "share": ("share", "cuota", "participacion", "porcentaje"),
    "property_description": (
        "property_description",
        "descripcion",
        "descripcion_finca",
        "descripcion_de_la_finca",
        "finca",
    ),
    "referencia_catastral": (
        "referencia_catastral",
        "ref_catastral",
        "ref_catastral_confirmada",
        "catastro",
    ),
    "notes": ("notes", "notas", "observaciones"),
    "checked_at": ("checked_at", "fecha", "fecha_consulta", "fecha_comprobacion"),
}
_ALIAS_TO_FIELD = {a: f for f, aliases in _HEADER_ALIASES.items() for a in aliases}


def import_results_csv(conn: sqlite3.Connection, source: str | bytes) -> dict:
    """Import registry results from CSV text (``;`` or ``,`` delimited, UTF-8 with/without BOM).

    The sheet exported by "Hoja de registro" round-trips: fill in its *Resultado* column
    (and optionally Titular, Cuota, …) and import it back. Required per row: a lead id
    (``Lead ID``) and a result (code or Spanish label). Rows with a blank result are
    skipped silently (not checked yet); bad rows are reported, never abort the import.
    A row identical to one already stored (same lead, route, result, date) is skipped, so
    re-importing the same file is harmless.

    Returns ``{"imported": n, "skipped": n, "errors": [{"row": line, "error": msg}]}``.
    """
    init_registry_checks_schema(conn)
    text = source.decode("utf-8-sig", errors="replace") if isinstance(source, bytes) else source
    text = text.lstrip("﻿")
    out = {"imported": 0, "skipped": 0, "errors": []}
    if not text.strip():
        out["errors"].append({"row": 0, "error": "archivo vacío"})
        return out
    first_line = text.splitlines()[0]
    delim = ";" if first_line.count(";") >= first_line.count(",") and ";" in first_line else ","
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    header = next(reader, [])
    col: dict[str, int] = {}
    for i, h in enumerate(header):
        field = _ALIAS_TO_FIELD.get(_fold(h))
        if field and field not in col:
            col[field] = i
    missing = [f for f in ("lead_id", "result") if f not in col]
    if missing:
        out["errors"].append(
            {
                "row": 1,
                "error": "faltan columnas obligatorias: "
                + ", ".join({"lead_id": "Lead ID", "result": "Resultado"}[m] for m in missing),
            }
        )
        return out

    def cell(row: list[str], field: str) -> str:
        i = col.get(field)
        return row[i].strip() if i is not None and i < len(row) else ""

    for line_no, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue
        raw_result = cell(row, "result")
        if not raw_result:
            out["skipped"] += 1
            continue
        try:
            lead_id = int(re.sub(r"\D", "", cell(row, "lead_id")) or "x")
        except ValueError:
            out["errors"].append({"row": line_no, "error": "Lead ID no válido"})
            continue
        result = normalize_result(raw_result)
        if not result:
            msg = f"resultado no reconocido: {raw_result!r}"
            out["errors"].append({"row": line_no, "error": msg})
            continue
        raw_route = cell(row, "route")
        route = normalize_route(raw_route) if raw_route else ""
        if raw_route and not route:
            out["errors"].append({"row": line_no, "error": f"vía no reconocida: {raw_route!r}"})
            continue
        try:
            if not conn.execute("SELECT 1 FROM leads WHERE id = ?", (lead_id,)).fetchone():
                raise ValueError(f"Lead desconocido: {lead_id}")
            route = route or default_route_for_lead(conn, lead_id)
            when = cell(row, "checked_at")
            when_iso = _parse_date(when) if when else ""
            if (
                when_iso
                and conn.execute(
                    "SELECT 1 FROM registry_checks WHERE lead_id=? AND route=? AND result=? "
                    "AND checked_at=?",
                    (lead_id, route, result, when_iso),
                ).fetchone()
            ):
                out["skipped"] += 1
                continue
            record_check(
                conn,
                lead_id,
                route,
                result,
                cost_eur=cell(row, "cost_eur") or None,
                owner_name=cell(row, "owner_name"),
                share=cell(row, "share"),
                property_description=cell(row, "property_description"),
                referencia_catastral=cell(row, "referencia_catastral"),
                notes=cell(row, "notes"),
                checked_at=when or None,
            )
            out["imported"] += 1
        except ValueError as e:
            out["errors"].append({"row": line_no, "error": str(e)})
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    import argparse
    from pathlib import Path

    ap = argparse.ArgumentParser(prog="python -m nadia_ai.registry_checks", description=__doc__)
    ap.add_argument("command", choices=["metrics", "import"])
    ap.add_argument("csv_file", nargs="?", help="CSV to import (import command)")
    ap.add_argument("--db", default="", help="SQLite DB (default: NADIA_DB_PATH)")
    args = ap.parse_args(argv)

    from nadia_ai.db import get_connection
    from nadia_ai.merge import init_leads_schema

    conn = get_connection(Path(args.db) if args.db else None)
    try:
        init_leads_schema(conn)
        if args.command == "metrics":
            print(json.dumps(metrics(conn), indent=2, ensure_ascii=False))
            return 0
        if not args.csv_file:
            ap.error("import needs a CSV file")
        res = import_results_csv(conn, Path(args.csv_file).read_bytes())
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 1 if res["errors"] and not res["imported"] else 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
