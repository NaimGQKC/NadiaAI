"""NadiaAI Dashboard — Simple Flask Kanban for inheritance leads.

Run with: python -m nadia_ai.dashboard.app
"""

import json
import logging
import os
from pathlib import Path

from flask import Flask, jsonify, render_template, request

from nadia_ai.config import DASHBOARD_PORT, DB_PATH
from nadia_ai.dashboard.dossier import kpi as _registry_kpi
from nadia_ai.dashboard.dossier import register_routes as _register_dossier_routes
from nadia_ai.db import get_connection
from nadia_ai.merge import init_leads_schema

logger = logging.getLogger("nadia_ai.dashboard")

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

app = Flask(
    __name__,
    template_folder=str(TEMPLATE_DIR),
    static_folder=str(STATIC_DIR),
)


def _get_conn():
    """Get a read/write connection to the leads DB."""
    conn = get_connection()
    init_leads_schema(conn)
    return conn


@app.route("/")
def index():
    """Serve the Kanban board."""
    return render_template("index.html")


@app.route("/api/leads")
def api_leads():
    """JSON feed of all actionable leads, grouped for Kanban columns."""
    limit = request.args.get("limit", 50, type=int)
    offset = request.args.get("offset", 0, type=int)
    tier_filter = request.args.get("tier")
    asset_filter = request.args.get("asset_type", "all") 
    
    conn = _get_conn()
    try:
        # Focus the board on actionable leads only: Tier A (hot) and B (warm).
        # Tier C (insufficient data) and Tier X (distress/auction, outreach
        # disabled) are intentionally excluded — they are not worked leads.
        query_where = (
            "(days_since_death IS NULL OR days_since_death <= 730) "
            "AND tier IN ('A', 'B')"
        )
        params = []

        # An explicit tier filter can only narrow within A/B (never re-add C/X).
        if tier_filter in ("A", "B"):
            query_where += " AND tier = ?"
            params.append(tier_filter)
            
        if asset_filter and asset_filter != "all":
            query_where += " AND use_class = ?"
            params.append(asset_filter)
            
        # Get total count for pagination metadata
        total_count = conn.execute(f"SELECT COUNT(*) FROM leads WHERE {query_where}", params).fetchone()[0]
        
        params.extend([limit, offset])
        rows = conn.execute(
            f"""SELECT id, tier, causante, heir_name, heir_names_json,
                      direccion, localidad, region,
                      referencia_catastral, fecha_fallecimiento, date_of_death,
                      days_since_death, urgency_phase, tax_deadline,
                      sources, source_urls, social_profile_url, kanban_status,
                      outreach_allowed, outreach_notes, m2, use_class,
                      year_built, neighborhood, juzgado,
                      lugar_fallecimiento, lugar_nacimiento,
                      first_seen_at, last_updated_at, estado, notas
               FROM leads
               WHERE {query_where}
               ORDER BY
                   CASE tier WHEN 'A' THEN 0 WHEN 'B' THEN 1 ELSE 2 END,
                   days_since_death DESC NULLS LAST
               LIMIT ? OFFSET ?""",
            params
        ).fetchall()

        leads = []
        for row in rows:
            lead = dict(row)
            lead["sources"] = json.loads(lead.get("sources") or "[]")
            leads.append(lead)

        # Registry (nota simple) result per lead, for the board's ownership badge.
        from nadia_ai.registry_checks import latest_results

        reg = latest_results(conn, [lead["id"] for lead in leads])
        for lead in leads:
            lead["registry_result"] = reg.get(lead["id"], "")

        # Group into Kanban columns
        columns = {
            "new_to_call": [],
            "tax_followup": [],
            "urgent": [],
            "signed": [],
        }

        for lead in leads:
            status = lead.get("kanban_status") or "new_to_call"
            days = lead.get("days_since_death")

            if status == "signed":
                columns["signed"].append(lead)
            elif days is not None and days >= 150:
                columns["urgent"].append(lead)
            elif days is not None and 91 <= days < 150:
                columns["tax_followup"].append(lead)
            else:
                columns[status if status in columns else "new_to_call"].append(lead)

        return jsonify({
            "columns": columns,
            "total": total_count,
            "limit": limit,
            "offset": offset,
            "count": len(leads),
            "stats": {
                "tier_a": sum(1 for l in leads if l["tier"] == "A"),
                "tier_b": sum(1 for l in leads if l["tier"] == "B"),
                "urgent": len(columns["urgent"]),
            },
        })
    finally:
        conn.close()


@app.route("/api/leads/<int:lead_id>/status", methods=["POST"])
def update_status(lead_id: int):
    """Update Kanban status for a lead (drag-and-drop)."""
    data = request.get_json()
    new_status = data.get("status", "new_to_call")

    valid_statuses = {"new_to_call", "tax_followup", "urgent", "signed"}
    if new_status not in valid_statuses:
        return jsonify({"error": f"Invalid status: {new_status}"}), 400

    conn = _get_conn()
    try:
        conn.execute(
            "UPDATE leads SET kanban_status = ?, last_updated_at = datetime('now') WHERE id = ?",
            (new_status, lead_id),
        )
        # If marked as signed, update estado too
        if new_status == "signed":
            conn.execute(
                "UPDATE leads SET estado = 'Firmado' WHERE id = ?", (lead_id,)
            )
        conn.commit()
        return jsonify({"ok": True, "lead_id": lead_id, "status": new_status})
    finally:
        conn.close()


@app.route("/api/leads/<int:lead_id>/outcome", methods=["POST"])
def update_outcome(lead_id: int):
    """Record an outreach outcome for a lead (conversion tracking).

    Drives the `outreach_log` funnel straight from the board: the agent clicks
    "Interesado" / "Captado" / "No contactar" on a lead and we persist it. If the
    lead has never been logged as contacted (the common case when she marks an
    outcome without first generating the outreach pack), we open an outreach row
    first so `record_outcome` has something to attach to. An `opted_out` outcome
    also propagates to the suppression list inside `record_outcome`.
    """
    from nadia_ai.outreach_log import (
        VALID_OUTCOMES,
        init_outreach_log_schema,
        log_outreach,
        record_outcome,
    )

    data = request.get_json(silent=True) or {}
    outcome = data.get("outcome", "")
    notes = data.get("notes", "")
    channel = data.get("channel", "call")

    if outcome not in VALID_OUTCOMES:
        return jsonify({"error": f"Invalid outcome: {outcome}"}), 400

    conn = _get_conn()
    try:
        if not conn.execute("SELECT 1 FROM leads WHERE id = ?", (lead_id,)).fetchone():
            return jsonify({"error": f"Unknown lead: {lead_id}"}), 404
        init_outreach_log_schema(conn)
        # record_outcome updates the most-recent outreach row; if none exists yet,
        # open one (idempotent within cooldown) and retry so the click never no-ops.
        if not record_outcome(conn, lead_id, outcome, notes=notes):
            log_outreach(conn, lead_id, channel=channel, tipo="dashboard")
            record_outcome(conn, lead_id, outcome, notes=notes)
        return jsonify({"ok": True, "lead_id": lead_id, "outcome": outcome})
    finally:
        conn.close()


@app.route("/api/leads/<int:lead_id>/notes", methods=["POST"])
def update_notes(lead_id: int):
    """Update agent notes for a lead."""
    data = request.get_json()
    notes = data.get("notes", "")

    conn = _get_conn()
    try:
        conn.execute(
            "UPDATE leads SET notas = ?, last_updated_at = datetime('now') WHERE id = ?",
            (notes, lead_id),
        )
        conn.commit()
        return jsonify({"ok": True, "lead_id": lead_id})
    finally:
        conn.close()


@app.route("/api/stats")
def api_stats():
    """Pipeline stats summary."""
    conn = _get_conn()
    try:
        total = conn.execute("SELECT COUNT(*) as c FROM leads").fetchone()["c"]
        tier_a = conn.execute("SELECT COUNT(*) as c FROM leads WHERE tier = 'A'").fetchone()["c"]
        tier_b = conn.execute("SELECT COUNT(*) as c FROM leads WHERE tier = 'B'").fetchone()["c"]
        urgent = conn.execute(
            "SELECT COUNT(*) as c FROM leads WHERE days_since_death >= 150"
        ).fetchone()["c"]
        today = conn.execute(
            "SELECT COUNT(*) as c FROM leads WHERE date(first_seen_at) = date('now')"
        ).fetchone()["c"]

        # Conversion funnel (contacted → responded → interested → listed). This is
        # the pilot's outcome signal — empty until outreach is logged / outcomes
        # are marked, but live the moment either happens.
        from nadia_ai.outreach_log import funnel as outreach_funnel
        from nadia_ai.outreach_log import init_outreach_log_schema

        init_outreach_log_schema(conn)
        funnel = outreach_funnel(conn)

        return jsonify({
            "total_leads": total,
            "tier_a": tier_a,
            "tier_b": tier_b,
            "urgent": urgent,
            "new_today": today,
            "funnel": funnel,
            "registry": _registry_kpi(conn),
        })
    finally:
        conn.close()


# Dossier page, printable ficha, registry-check API and "Hoja de registro" export.
_register_dossier_routes(app, _get_conn)


def main():
    """Run the dashboard server."""
    logging.basicConfig(level=logging.INFO, format="%(name)s — %(message)s")
    print(f"\n  NadiaAI Dashboard -> http://localhost:{DASHBOARD_PORT}\n")
    # Local-only by default: the board has write endpoints and no auth.
    app.run(
        host=os.environ.get("DASHBOARD_HOST", "127.0.0.1"),
        port=DASHBOARD_PORT,
        debug=os.environ.get("DASHBOARD_DEBUG") == "1",
    )


if __name__ == "__main__":
    main()
