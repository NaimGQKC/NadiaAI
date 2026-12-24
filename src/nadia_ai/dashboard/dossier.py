"""Per-lead dossier, registry-check endpoints and the "Hoja de registro" export.

Everything the agent needs to work one lead on one page: who died and when, which tax
clock is running, how to reach the notary, what to type into the Registro de la
Propiedad form (with copy buttons), a data-completeness checklist, the source
timeline, the outreach history and the registry results.

``build_dossier`` is a pure function of a DB connection (testable without Flask);
``register_routes`` wires it, the registry-check API and the export onto the dashboard
app without importing it (the app owns the DB connection factory).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from flask import Response, abort, jsonify, render_template, request

from nadia_ai import registry_checks as rchecks
from nadia_ai.merge import (
    compute_days_since_death,
    compute_tax_deadline,
    compute_urgency_phase,
)
from nadia_ai.registry_sheet import (
    _CONFIDENCE_ES,
    HEADERS,
    RESULT_HEADERS,
    _edict_url,
    _heirs,
    best_registry_route,
    build_rows,
    expand_regions,
    write_sheet,
)
from nadia_ai.utils import address_check
from nadia_ai.utils.postal import SOURCE_TEXT, parse_address

logger = logging.getLogger("nadia_ai.dashboard.dossier")

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_SHEET_IDS = 5000

PHASE_ES = {
    "monitoring": (
        "Monitoreo (0–90 días)",
        "Aún pronto: trato respetuoso, sin presión comercial.",
        "ok",
    ),
    "high_motivation": (
        "Alta motivación (91–150 días)",
        "El plazo fiscal se acerca y los herederos empiezan a decidir.",
        "warn",
    ),
    "urgent_distress": (
        "Urgente (150+ días)",
        "Plazo fiscal inminente o vencido: máxima motivación para vender.",
        "bad",
    ),
}

SOURCE_LABELS = {
    "boe_n": "BOE · Notarial",
    "boe_teju": "BOE · Juzgado (TEJU)",
    "boe_secv": "BOE · Sección V",
    "borme_i": "BORME",
    "boa": "BOA",
    "tablon": "Tablón de edictos Zaragoza",
    "defunciones": "Defunciones",
    "esquelas": "Esquelas",
    "iesquelas": "iEsquelas",
    "heraldo": "Heraldo",
    "dnavarra": "Diario de Navarra",
    "altoaragon": "Diario del Alto Aragón",
    "traspasos": "Traspasos",
}
EDICT_TYPE_ES = {
    "declaracion_herederos_abintestato": "Declaración de herederos",
    "inheritance_lead": "Herencia yacente / sucesión",
    "sucesion_legal_boa": "Sucesión legal (Aragón)",
    "defuncion_esquela": "Esquela / defunción",
    "esquela_prensa": "Esquela en prensa",
    "disolucion_borme": "Disolución (BORME)",
    "traspaso_negocio": "Traspaso de negocio",
}

_PARTICLES = {"de", "del", "la", "las", "los", "y", "e", "da", "do", "dos", "van", "von"}

# Registry form "tipo de vía" values, keyed by what is written in the lead.
_VIA_TYPES = {
    "calle": "Calle",
    "c": "Calle",
    "cl": "Calle",
    "c/": "Calle",
    "avenida": "Avenida",
    "avda": "Avenida",
    "av": "Avenida",
    "avd": "Avenida",
    "plaza": "Plaza",
    "pza": "Plaza",
    "pl": "Plaza",
    "paseo": "Paseo",
    "pº": "Paseo",
    "po": "Paseo",
    "camino": "Camino",
    "carretera": "Carretera",
    "ctra": "Carretera",
    "ronda": "Ronda",
    "travesia": "Travesía",
    "travesía": "Travesía",
    "urbanizacion": "Urbanización",
    "urbanización": "Urbanización",
    "urb": "Urbanización",
    "pasaje": "Pasaje",
    "glorieta": "Glorieta",
    "callejon": "Callejón",
    "callejón": "Callejón",
    "cuesta": "Cuesta",
    "rambla": "Rambla",
    "plazuela": "Plazuela",
    "poligono": "Polígono",
    "polígono": "Polígono",
    "barrio": "Barrio",
    "lugar": "Lugar",
    "partida": "Partida",
    "via": "Vía",
    "vía": "Vía",
    "bajada": "Bajada",
    "costera": "Costera",
}


# ── small pure helpers ──────────────────────────────────────────────────────


def split_spanish_name(full: str) -> tuple[str, str, str]:
    """'María del Carmen Pérez López' → ('María del Carmen', 'Pérez', 'López').

    Registry forms ask for nombre / primer apellido / segundo apellido separately. This is
    a heuristic (two trailing surnames, particles stay glued to the surname they precede);
    the dossier tells the agent to eyeball it.
    """
    toks = [t for t in re.split(r"\s+", (full or "").strip()) if t]
    if not toks:
        return "", "", ""
    if len(toks) == 1:
        return toks[0], "", ""

    def take_surname(end: int) -> int:
        """Start index of the surname ending just before ``end`` (includes its particles)."""
        i = end - 1
        while i - 1 > 0 and toks[i - 1].lower() in _PARTICLES:
            i -= 1
        return i

    if len(toks) == 2:
        return toks[0], toks[1], ""
    s2 = take_surname(len(toks))
    s1 = take_surname(s2) if s2 > 1 else s2
    if s1 < 1:
        s1 = 1
    return " ".join(toks[:s1]), " ".join(toks[s1:s2]), " ".join(toks[s2:])


def split_via(street: str) -> tuple[str, str]:
    """'Calle Pablo y Juan Hurus' → ('Calle', 'Pablo y Juan Hurus'); ('', street) if unknown."""
    street = (street or "").strip()
    m = re.match(r"^([A-Za-zÀ-ÿº/]+)\.?\s+(.+)$", street)
    if m:
        key = m.group(1).lower().rstrip(".")
        if key in _VIA_TYPES:
            return _VIA_TYPES[key], m.group(2).strip()
    return "", street


def _safe_url(url: str) -> str:
    u = (url or "").strip()
    return u if urlparse(u).scheme in ("http", "https") and urlparse(u).netloc else ""


def _iso_date(s: str | None) -> str:
    """First valid date in ``s`` as YYYY-MM-DD ('' if none). Accepts ISO and dd/mm/yyyy."""
    s = (s or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", s)
        if not m:
            return ""
        d, mo, y = map(int, m.groups())
    try:
        return datetime(y, mo, d).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _json_list(s: str | None) -> list:
    try:
        v = json.loads(s or "[]")
    except ValueError:
        return []
    return v if isinstance(v, list) else []


def _host_label(url: str) -> str:
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return host or url


def _fmt_dt(s: str | None) -> str:
    """ISO timestamp → 'YYYY-MM-DD HH:MM' (date only when no time)."""
    s = (s or "").strip()
    return s[:16].replace("T", " ") if len(s) > 10 else s


# ── dossier assembly ────────────────────────────────────────────────────────


def _field(key: str, label: str, value: str, hint: str = "") -> dict:
    return {"key": key, "label": label, "value": value or "", "hint": hint}


def build_dossier(conn: sqlite3.Connection, lead_id: int) -> dict | None:
    """Everything the dossier page shows, as plain data. ``None`` when the lead is unknown."""
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    if row is None:
        return None
    lead = dict(row)
    g = lambda k: (lead.get(k) or "") if not isinstance(lead.get(k), (int, float)) else lead.get(k)  # noqa: E731
    today = datetime.now(UTC).date()

    # ── death + tax clock (recomputed live: the stored days_since_death goes stale) ──
    dod = _iso_date(g("date_of_death")) or _iso_date(g("fecha_fallecimiento"))
    days = compute_days_since_death(dod) if dod else None
    phase = compute_urgency_phase(days)
    deadline = compute_tax_deadline(dod) if dod else _iso_date(g("tax_deadline"))
    days_left = None
    deadline_state = ""
    if deadline:
        days_left = (datetime.strptime(deadline, "%Y-%m-%d").date() - today).days
        deadline_state = "bad" if days_left < 0 else "warn" if days_left <= 30 else "ok"
    phase_label, phase_advice, phase_tone = PHASE_ES.get(phase, ("Sin datos", "", "muted"))
    death = {
        "date": dod,
        "days_since": days,
        "phase": phase,
        "phase_label": phase_label,
        "phase_advice": phase_advice,
        "phase_tone": phase_tone,
        "place": g("lugar_fallecimiento"),
        "tax_deadline": deadline,
        "days_to_deadline": days_left,
        "deadline_state": deadline_state,
    }

    # ── sources / edict ──
    urls = [
        u for u in (_safe_url(u) for u in _json_list(g("source_urls")) if isinstance(u, str)) if u
    ]
    edict_url = _safe_url(_edict_url(g("source_urls")))

    # ── notary / court contact ──
    office = g("juzgado")
    kind = (
        "Juzgado"
        if g("contact_source") == "juzgado" or re.match(r"(?i)\s*juzgado", office)
        else ("Notaría" if office or g("contact_source") == "notaria" else "")
    )
    phone, email = g("contact_phone").strip(), g("contact_email").strip()
    contact = {
        "kind": kind or "Notaría / juzgado",
        "office": office,
        "phone": phone,
        "phone_href": re.sub(r"[^\d+]", "", phone),
        "email": email,
        "source_url": _safe_url(g("contact_source_url")),
    }

    # ── heirs ──
    heirs = [
        h.strip() for h in _json_list(g("heir_names_json")) if isinstance(h, str) and h.strip()
    ]
    if not heirs and g("heir_name").strip():
        heirs = [g("heir_name").strip()]
    heirs_text = _heirs(g("heir_names_json"), g("heir_name"))

    # ── address ──
    raw_addr = g("direccion").strip()
    pa = parse_address(raw_addr)
    cp, conf = g("codigo_postal").strip(), g("cp_confidence").strip()
    if not cp and pa.postal_code:
        cp, conf = pa.postal_code, SOURCE_TEXT
    nif = g("nif").strip()
    rc = g("referencia_catastral").strip()
    municipality, province = g("localidad").strip(), g("region").strip()
    address = {
        "raw": raw_addr,
        "street": pa.street,
        "number": pa.number,
        "unit": pa.unit,
        "postal_code": cp,
        "cp_confidence": conf,
        "cp_confidence_label": _CONFIDENCE_ES.get(conf, conf),
        "municipality": municipality,
        "province": province,
        "parsed": bool(pa.street),
        "check": g("address_check"),
        "check_label": address_check.describe(g("address_check"), g("address_check_detail")),
        "refs": [r for r in _json_list(g("address_refs")) if isinstance(r, str)],
    }

    # ── completeness checklist ──
    checklist = [
        (
            "name",
            "Nombre del causante",
            bool(g("causante").strip()),
            True,
            "Sin nombre no se puede pedir nota simple por persona.",
        ),
        (
            "death",
            "Fecha de fallecimiento",
            bool(dod),
            True,
            "Pedirla a la notaría; activa el reloj fiscal.",
        ),
        (
            "nif",
            "DNI / NIE del causante",
            bool(nif),
            True,
            "Pedirlo a la notaría: permite nota simple por persona (cubre todas sus fincas).",
        ),
        ("street", "Calle", bool(pa.street), True, "Sin calle no hay búsqueda por finca."),
        ("number", "Número", bool(pa.number), True, "Falta el número de portal."),
        (
            "unit",
            "Piso / puerta",
            bool(pa.unit),
            False,
            "Necesario para pisos; no para casas o fincas.",
        ),
        ("cp", "Código postal", bool(cp), True, "Se puede deducir de calle + número + municipio."),
        ("municipality", "Municipio", bool(municipality), True, "Falta el municipio."),
        ("heirs", "Herederos", bool(heirs), True, "Preguntar a la notaría quién solicita."),
        (
            "contact",
            "Teléfono o email de la notaría / juzgado",
            bool(phone or email),
            True,
            "Buscar la notaría por nombre o llamar a la centralita del colegio notarial.",
        ),
        ("edict", "Enlace al edicto", bool(edict_url), True, "Sin edicto no hay fuente que citar."),
        ("rc", "Referencia catastral", bool(rc), False, "Opcional; acelera la búsqueda por finca."),
    ]
    items = [
        {"key": k, "label": lbl, "ok": ok, "required": req, "hint": "" if ok else hint}
        for k, lbl, ok, req, hint in checklist
    ]
    req_items = [i for i in items if i["required"]]
    completeness = {
        "rows": items,
        "ok": sum(i["ok"] for i in req_items),
        "total": len(req_items),
        "missing": [i["label"] for i in req_items if not i["ok"]],
    }

    # ── registry route + the exact fields to type ──
    route_text = best_registry_route(
        nif, pa.street, pa.number, cp, municipality, rc, g("address_check")
    )
    if nif:
        code = "persona"
    elif pa.street and pa.number and cp and municipality:
        code = "finca"
    elif pa.street:
        code = "incompleta"
    else:
        code = "sin_datos"
    name, ap1, ap2 = split_spanish_name(g("causante"))
    via_type, via_name = split_via(pa.street)
    persona_fields = [
        _field("nif", "DNI / NIE", nif, "Documento del causante"),
        _field("nombre", "Nombre", name, "Revisar: división automática"),
        _field("apellido1", "Primer apellido", ap1),
        _field("apellido2", "Segundo apellido", ap2),
        _field("provincia", "Provincia", province, "Si el formulario la pide"),
    ]
    finca_fields = [
        _field("provincia", "Provincia", province),
        _field("municipio", "Municipio", municipality),
        _field("tipo_via", "Tipo de vía", via_type),
        _field("nombre_via", "Nombre de la vía", via_name if via_type else pa.street),
        _field("numero", "Número", pa.number),
        _field("piso_puerta", "Piso / puerta", pa.unit, "Tal como figura en el edicto"),
        _field("cp", "Código postal", cp, address["cp_confidence_label"]),
        _field("ref_catastral", "Ref. catastral", " / ".join(address["refs"]) or rc, "Opcional"),
    ]
    if code == "persona":
        primary = {"code": "persona", "title": "Nota simple por persona", "fields": persona_fields}
        alt_code, alt_title, alt_fields = "finca", "Alternativa: por finca", finca_fields
        alt_ok = bool(pa.street and pa.number and cp and municipality)
    else:
        primary = {"code": "finca", "title": "Nota simple por finca", "fields": finca_fields}
        alt_code, alt_title, alt_fields = "persona", "Alternativa: por persona", persona_fields
        alt_ok = bool(nif)
    for f in primary["fields"]:
        f["missing"] = not f["value"]
    for f in alt_fields:
        f["missing"] = not f["value"]
    route = {
        "code": code,
        "text": route_text,
        "primary": primary,
        "alternative": {"code": alt_code, "title": alt_title, "fields": alt_fields}
        if alt_ok
        else None,
        "default_check_route": "persona" if code == "persona" else "finca",
        "complete": code in ("persona", "finca"),
        "missing": [
            f["label"]
            for f in primary["fields"]
            if f["missing"] and f["label"] not in ("Ref. catastral", "Piso / puerta", "Provincia")
        ],
    }

    # ── outreach / registry history ──
    outreach = _outreach_rows(conn, lead_id)
    checks = rchecks.list_checks(conn, lead_id)
    for c in checks:
        c["result_label"] = rchecks.RESULT_LABELS_ES.get(c["result"], c["result"])
        c["route_label"] = rchecks.ROUTE_LABELS_ES.get(c["route"], c["route"])
        c["when"] = _fmt_dt(c["checked_at"])
    effective = rchecks.latest_results(conn, [lead_id]).get(lead_id, "")
    registry = {
        "checks": checks,
        "status": effective,
        "status_label": rchecks.RESULT_LABELS_ES.get(effective, "Sin comprobar"),
        "default_route": route["default_check_route"],
        "default_cost": f"{rchecks.default_cost_eur():.2f}".replace(".", ","),
        "default_rc": rc,
        "causante": g("causante"),
        "results": [(r, rchecks.RESULT_LABELS_ES[r]) for r in rchecks.RESULTS],
        "routes": [(r, rchecks.ROUTE_LABELS_ES[r]) for r in rchecks.ROUTES],
    }
    last_outcome = outreach[0]["outcome"] if outreach else ""

    return {
        "id": lead_id,
        "tier": g("tier"),
        "causante": g("causante"),
        "estado": g("estado"),
        "kanban_status": g("kanban_status"),
        "notas": g("notas"),
        "outreach_allowed": bool(lead.get("outreach_allowed", 1)),
        "outreach_notes": g("outreach_notes"),
        "subsource": g("subsource"),
        "sources": [s for s in _json_list(g("sources")) if isinstance(s, str)],
        "death": death,
        "edict_url": edict_url,
        "source_links": [{"url": u, "label": _host_label(u)} for u in urls],
        "contact": contact,
        "heirs": heirs,
        "heirs_text": heirs_text,
        "nif": nif,
        "referencia_catastral": rc,
        "address": address,
        "property": {
            "m2": lead.get("m2"),
            "use_class": g("use_class"),
            "year_built": lead.get("year_built"),
            "neighborhood": g("neighborhood"),
        },
        "completeness": completeness,
        "route": route,
        "registry": registry,
        "outreach": outreach,
        "last_outcome": last_outcome,
        "timeline": _timeline(conn, lead, death, outreach, checks, today),
        "next_step": _next_step(lead, route, registry["status"], last_outcome, completeness),
        "first_seen_at": g("first_seen_at"),
        "last_updated_at": g("last_updated_at"),
    }


def _outreach_rows(conn: sqlite3.Connection, lead_id: int) -> list[dict]:
    from nadia_ai.outreach_log import init_outreach_log_schema

    init_outreach_log_schema(conn)
    rows = conn.execute(
        "SELECT id, channel, tipo, notes, created_at, outcome, outcome_at "
        "FROM outreach_log WHERE lead_id = ? ORDER BY created_at DESC, id DESC",
        (lead_id,),
    ).fetchall()
    labels = {
        "pending": "Contactado — sin respuesta aún",
        "no_answer": "Sin respuesta",
        "interested": "Interesado",
        "listed": "Captado",
        "not_interested": "No interesado",
        "opted_out": "No contactar",
    }
    channels = {"call": "Llamada", "whatsapp": "WhatsApp", "letter": "Carta"}
    return [
        {
            "id": r[0],
            "channel": channels.get(r[1], r[1] or "—"),
            "tipo": r[2] or "",
            "notes": r[3] or "",
            "when": _fmt_dt(r[4]),
            "outcome": r[5] or "pending",
            "outcome_label": labels.get(r[5] or "pending", r[5]),
            "outcome_when": _fmt_dt(r[6]),
        }
        for r in rows
    ]


def _timeline(
    conn, lead: dict, death: dict, outreach: list[dict], checks: list[dict], today
) -> list[dict]:
    """Chronological events: publications, death, tax deadline, outreach, registry checks."""
    ev: list[dict] = []
    try:
        edicts = conn.execute(
            "SELECT e.source, e.edict_type, e.published_at, e.source_url FROM lead_edicts le "
            "JOIN edicts e ON e.id = le.edict_id WHERE le.lead_id = ?",
            (lead["id"],),
        ).fetchall()
    except sqlite3.OperationalError:
        edicts = []
    for source, etype, published, url in edicts:
        ev.append(
            {
                "date": _iso_date(published) or "",
                "kind": "source",
                "label": f"Publicado en {SOURCE_LABELS.get(source, source)}",
                "detail": EDICT_TYPE_ES.get(etype or "", etype or ""),
                "url": _safe_url(url),
            }
        )
    if death["date"]:
        ev.append(
            {
                "date": death["date"],
                "kind": "death",
                "label": "Fallecimiento",
                "detail": death["place"],
                "url": "",
            }
        )
    if death["tax_deadline"]:
        left = death["days_to_deadline"]
        detail = (
            ""
            if left is None
            else (
                f"vencido hace {-left} días"
                if left < 0
                else "vence hoy"
                if left == 0
                else f"quedan {left} días"
            )
        )
        ev.append(
            {
                "date": death["tax_deadline"],
                "kind": "deadline",
                "label": "Límite fiscal (plusvalía, 180 días)",
                "detail": detail,
                "url": "",
            }
        )
    if lead.get("first_seen_at"):
        ev.append(
            {
                "date": _iso_date(lead["first_seen_at"]),
                "kind": "system",
                "label": "Detectado por NadiaAI",
                "detail": "",
                "url": "",
            }
        )
    for o in outreach:
        ev.append(
            {
                "date": _iso_date(o["when"]),
                "kind": "outreach",
                "label": f"{o['channel']} · {o['outcome_label']}",
                "detail": o["notes"],
                "url": "",
            }
        )
    for c in checks:
        ev.append(
            {
                "date": _iso_date(c["checked_at"]),
                "kind": "registry",
                "label": f"Registro ({c['route_label'].lower()}): {c['result_label']}",
                "detail": c["owner_name"],
                "url": "",
            }
        )
    ev = [e for e in ev if e["date"]]
    ev.sort(key=lambda e: e["date"])
    today_s = today.strftime("%Y-%m-%d")
    for e in ev:
        e["future"] = e["date"] > today_s
    return ev


def _next_step(lead: dict, route: dict, status: str, last_outcome: str, completeness: dict) -> dict:
    """One sentence on what to do now, and how urgent it is."""
    if last_outcome == "opted_out":
        return {"tone": "bad", "text": "No contactar: esta persona pidió la baja."}
    if not lead.get("outreach_allowed", 1):
        why = (lead.get("outreach_notes") or "").strip()
        return {"tone": "bad", "text": "Contacto desactivado" + (f": {why}" if why else ".")}
    if status == "owner_confirmed":
        return {
            "tone": "ok",
            "text": "Titularidad confirmada: llama a la notaría / herederos para la captación.",
        }
    if status in ("owner_other", "no_property"):
        return {
            "tone": "muted",
            "text": "El causante no figura como titular: descártalo o revisa los datos.",
        }
    if status == "not_found":
        return {
            "tone": "warn",
            "text": "Nota simple sin resultado: completa los datos y prueba otra vía.",
        }
    if route["complete"]:
        label = "por persona" if route["code"] == "persona" else "por finca"
        return {
            "tone": "info",
            "text": f"Pide la nota simple {label} (campos abajo) y registra el resultado.",
        }
    missing = ", ".join(route["missing"]) if route["missing"] else "DNI o domicilio"
    return {
        "tone": "warn",
        "text": f"Faltan datos para la nota simple ({missing}): pídelos a la notaría.",
    }


# ── routes ──────────────────────────────────────────────────────────────────


def _payload() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else request.form.to_dict()


def register_routes(app, get_conn) -> None:
    """Attach dossier / registry-check / export routes to ``app``.

    ``get_conn`` is the app's connection factory (opens + migrates the leads DB). Registry
    tables are created lazily here so the dashboard needs no migration step.
    """
    app.config.setdefault("MAX_CONTENT_LENGTH", MAX_UPLOAD_BYTES)

    def conn_():
        conn = get_conn()
        rchecks.init_registry_checks_schema(conn)
        return conn

    def _dossier_or_404(conn, lead_id):
        d = build_dossier(conn, lead_id)
        if d is None:
            abort(404, description=f"Lead {lead_id} no existe")
        return d

    @app.errorhandler(404)
    def _not_found(e):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(e, "description", "No encontrado")}), 404
        return (
            render_template("dossier_404.html", message=getattr(e, "description", "")),
            404,
        )

    @app.errorhandler(413)
    def _too_big(_e):
        return jsonify({"error": "Archivo demasiado grande (máx. 5 MB)"}), 413

    @app.route("/lead/<int:lead_id>")
    def lead_dossier(lead_id: int):
        conn = conn_()
        try:
            return render_template("dossier.html", d=_dossier_or_404(conn, lead_id))
        finally:
            conn.close()

    @app.route("/lead/<int:lead_id>/ficha")
    def lead_ficha(lead_id: int):
        conn = conn_()
        try:
            return render_template(
                "ficha.html",
                d=_dossier_or_404(conn, lead_id),
                today=datetime.now(UTC).strftime("%d/%m/%Y"),
                auto_print=request.args.get("print") == "1",
            )
        finally:
            conn.close()

    @app.route("/api/leads/<int:lead_id>/dossier")
    def api_dossier(lead_id: int):
        conn = conn_()
        try:
            return jsonify(_dossier_or_404(conn, lead_id))
        finally:
            conn.close()

    @app.route("/api/leads/<int:lead_id>/registry-checks", methods=["GET", "POST"])
    def api_registry_checks(lead_id: int):
        conn = conn_()
        try:
            if request.method == "GET":
                return jsonify({"checks": rchecks.list_checks(conn, lead_id)})
            data = _payload()
            try:
                check_id = rchecks.record_check(
                    conn,
                    lead_id,
                    data.get("route") or rchecks.default_route_for_lead(conn, lead_id),
                    data.get("result", ""),
                    cost_eur=data.get("cost_eur"),
                    owner_name=data.get("owner_name", ""),
                    share=data.get("share", ""),
                    property_description=data.get("property_description", ""),
                    referencia_catastral=data.get("referencia_catastral", ""),
                    notes=data.get("notes", ""),
                    checked_at=data.get("checked_at") or None,
                )
            except ValueError as e:
                status = 404 if str(e).startswith("Lead desconocido") else 400
                return jsonify({"error": str(e)}), status
            return jsonify(
                {"ok": True, "id": check_id, "lead_id": lead_id, "metrics": kpi(conn)}
            ), 201
        finally:
            conn.close()

    @app.route("/api/registry-checks/<int:check_id>", methods=["DELETE"])
    def api_delete_registry_check(check_id: int):
        conn = conn_()
        try:
            if not rchecks.delete_check(conn, check_id):
                return jsonify({"error": f"Comprobación {check_id} no existe"}), 404
            return jsonify({"ok": True, "id": check_id, "metrics": kpi(conn)})
        finally:
            conn.close()

    @app.route("/api/registry/metrics")
    def api_registry_metrics():
        conn = conn_()
        try:
            return jsonify(rchecks.metrics(conn))
        finally:
            conn.close()

    @app.route("/api/registry/import", methods=["POST"])
    def api_registry_import():
        upload = request.files.get("file")
        raw = upload.read() if upload else request.get_data()
        if not raw or not raw.strip():
            return jsonify({"error": "No se recibió ningún archivo CSV"}), 400
        conn = conn_()
        try:
            res = rchecks.import_results_csv(conn, raw)
            res["metrics"] = kpi(conn)
            res["ok"] = bool(res["imported"]) or not res["errors"]
            return jsonify(res), 200 if res["ok"] else 422
        finally:
            conn.close()

    @app.route("/registro/hoja", methods=["GET", "POST"])
    def registry_sheet_export():
        """Hoja de registro for the given lead ids (or a region), as .xlsx or .csv.

        ids: comma/space separated lead ids (selected or filtered rows on the board).
        region: province(s) or 'Aragón'. todos=1 keeps leads with neither DNI nor street.
        plantilla=0 drops the blank result columns (default keeps them, for re-import).
        """
        src = request.values
        ids: list[int] | None = None
        if src.get("ids", "").strip():
            ids = [int(i) for i in re.findall(r"\d+", src["ids"])][:MAX_SHEET_IDS]
        region = src.get("region", "").strip()
        fmt = "csv" if src.get("fmt", "xlsx").lower() == "csv" else "xlsx"
        template = src.get("plantilla", "1") != "0"
        conn = conn_()
        try:
            rows = build_rows(
                conn,
                expand_regions(region) if region else None,
                include_all=src.get("todos") == "1",
                lead_ids=ids,
            )
        finally:
            conn.close()
        if not rows:
            return jsonify(
                {"error": "Ningún lead tiene DNI ni dirección para la hoja registral."}
            ), 422
        headers = HEADERS + RESULT_HEADERS if template else HEADERS
        if template:
            rows = [r + [""] * len(RESULT_HEADERS) for r in rows]
        stamp = datetime.now(UTC).strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as tmp:
            out = write_sheet(rows, Path(tmp) / f"hoja_registro_{stamp}.{fmt}", headers)
            payload = out.read_bytes()
        mime = (
            "text/csv; charset=utf-8"
            if fmt == "csv"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return Response(
            payload,
            mimetype=mime,
            headers={
                "Content-Disposition": f'attachment; filename="hoja_registro_{stamp}.{fmt}"',
                "X-Row-Count": str(len(rows)),
                "Access-Control-Expose-Headers": "X-Row-Count",
            },
        )


def kpi(conn: sqlite3.Connection) -> dict:
    """The few numbers the board header shows (subset of ``registry_checks.metrics``)."""
    m = rchecks.metrics(conn)
    return {
        k: m[k]
        for k in (
            "checks",
            "leads_checked",
            "owner_confirmed",
            "ownership_rate",
            "ownership_rate_conclusive",
            "avg_cost_eur",
            "total_cost_eur",
            "cost_per_confirmed_eur",
        )
    }
