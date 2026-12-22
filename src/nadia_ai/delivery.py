"""Google Sheets + email delivery for daily lead summaries.

Writes new leads to a shared Google Sheet and sends a morning email
to Nadia with the top leads and a link to the Sheet.
"""

import csv
import html as _html
import logging
import os
import smtplib
import sqlite3
from datetime import UTC, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from nadia_ai.config import (
    DEV_ALERT_EMAIL,
    GOOGLE_SERVICE_ACCOUNT_JSON,
    LEADS_SHEET_ID,
    MAMA_EMAIL,
    SMTP_PASSWORD,
    SMTP_USER,
)
from nadia_ai.merge import get_todays_leads
from nadia_ai.models import LeadRow

logger = logging.getLogger("nadia_ai.delivery")

SHEET_URL_TEMPLATE = "https://docs.google.com/spreadsheets/d/{sheet_id}"


def compute_todays_leads(conn: sqlite3.Connection) -> list[LeadRow]:
    """Query today's leads from the merged leads table.

    Reads from the deduplicated, tier-classified leads table.
    Only returns leads first seen today (daily delta — no re-emission).
    """
    import json

    rows = get_todays_leads(conn)
    leads = []
    for row in rows:
        if row.get("days_since_death") is not None and row["days_since_death"] > 730:
            continue

        sources = json.loads(row["sources"])
        source_urls = json.loads(row["source_urls"])

        # Compute urgency label for display
        days = row.get("days_since_death")
        urgency = row.get("urgency_phase") or ""

        leads.append(
            LeadRow(
                tier=row["tier"],
                fecha_deteccion=row["first_seen_at"][:10],
                fuentes=", ".join(sources),
                causante=row["causante"] or "",
                heir_name=row.get("heir_name") or "",
                fecha_fallecimiento=row["fecha_fallecimiento"] or "",
                days_since_death=days,
                urgency_phase=urgency,
                localidad=row["localidad"] or "",
                direccion=row["direccion"] or "",
                referencia_catastral=row["referencia_catastral"] or "",
                m2=row["m2"],
                tipo_inmueble=row["use_class"] or "",
                estado=row["estado"] or "Nuevo",
                outreach_ok="Sí" if row["outreach_allowed"] else "No",
                notas_sistema=row["outreach_notes"] or "",
                notas=row["notas"] or "",
                link_edicto=source_urls[0] if source_urls else "",
                social_profile_url=row.get("social_profile_url") or "",
                subasta_activa=row.get("subasta_activa") or "",
                obras_recientes=row.get("obras_recientes") or "",
            )
        )

    logger.info("Today's leads: %d (A=%d, B=%d, C=%d, X=%d)",
        len(leads),
        sum(1 for l in leads if l.tier == "A"),
        sum(1 for l in leads if l.tier == "B"),
        sum(1 for l in leads if l.tier == "C"),
        sum(1 for l in leads if l.tier == "X"),
    )
    return leads


def deliver(leads: list[LeadRow], summary: dict) -> None:
    """Surface today's leads.

    Delivery is now the self-hosted dashboard (nadia_ai.dashboard.app), which
    reads nadia_ai.db live — so the pipeline only needs to populate the DB, which
    the merge step already did. Google Sheets and the daily Gmail summary were
    discontinued; their helper functions remain only for the INE calibration cron.

    Here we just write a local CSV snapshot (a cheap offline backup of the day's
    delta) and log the count. No external services, no credentials, no failures.
    """
    csv_path = write_csv_fallback(leads)
    logger.info(
        "%d lead(s) today written to %s — view live in the dashboard (nadia_ai.dashboard)",
        len(leads),
        csv_path,
    )


def write_to_sheets(leads: list[LeadRow]) -> None:
    """Append new leads to the Google Sheet."""
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    creds = Credentials.from_service_account_file(GOOGLE_SERVICE_ACCOUNT_JSON, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(LEADS_SHEET_ID)

    # Get or create the Leads tab
    try:
        ws = sh.worksheet("Leads")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Leads", rows=1000, cols=20)
        # Write headers (15 columns for Phase 2)
        headers = LeadRow.sheet_headers()
        end_col = chr(ord("A") + len(headers) - 1)
        ws.update(f"A1:{end_col}1", [headers])
        # Freeze header row
        ws.freeze(rows=1)
        logger.info("Created 'Leads' worksheet with headers")

    # Read existing causante names to avoid duplicates
    existing_causantes = set()
    try:
        col_values = ws.col_values(3)  # Column C = Causante
        existing_causantes = set(col_values[1:])  # Skip header
    except Exception:
        pass

    # Filter to only new leads (dedup by causante name)
    new_leads = [lead for lead in leads if lead.causante not in existing_causantes]

    if not new_leads:
        logger.info("No new leads to append to Sheet")
        return

    # Append rows
    rows = [lead.to_row() for lead in new_leads]
    ws.append_rows(rows, value_input_option="USER_ENTERED")
    logger.info("Appended %d new leads to Google Sheet", len(new_leads))

    # Apply formatting to new rows
    try:
        _apply_formatting(ws)
    except Exception as e:
        logger.warning("Sheet formatting failed (non-critical): %s", e)


def _apply_formatting(ws) -> None:
    """Apply conditional formatting to the Sheet for tier-based coloring."""
    from gspread_formatting import (
        BooleanCondition,
        BooleanRule,
        CellFormat,
        Color,
        ConditionalFormatRule,
        GridRange,
        get_conditional_format_rules,
        set_conditional_format_rules,
    )

    rules = get_conditional_format_rules(ws)

    # Tier X rows → gray background (column A = "X")
    rules.append(
        ConditionalFormatRule(
            ranges=[GridRange.from_a1_range("A2:O1000", ws)],
            booleanRule=BooleanRule(
                condition=BooleanCondition("CUSTOM_FORMULA", ['=$A2="X"']),
                format=CellFormat(backgroundColor=Color(0.85, 0.85, 0.85)),
            ),
        )
    )

    # Tier A rows → light green background
    rules.append(
        ConditionalFormatRule(
            ranges=[GridRange.from_a1_range("A2:O1000", ws)],
            booleanRule=BooleanRule(
                condition=BooleanCondition("CUSTOM_FORMULA", ['=$A2="A"']),
                format=CellFormat(backgroundColor=Color(0.85, 0.94, 0.85)),
            ),
        )
    )

    set_conditional_format_rules(ws, rules)


def write_calibracion_tab(calibration_rows: list[dict]) -> None:
    """Write INE calibration data to the 'Calibracion' tab in Google Sheets.

    This tab is a read-only dashboard for the dev to monitor pipeline health.
    """
    if not GOOGLE_SERVICE_ACCOUNT_JSON or not LEADS_SHEET_ID:
        logger.warning("Google Sheets not configured — skipping Calibración tab")
        return

    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(GOOGLE_SERVICE_ACCOUNT_JSON, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(LEADS_SHEET_ID)

    headers = [
        "Periodo",
        "Defunciones Zaragoza",
        "ETDP Herencias Zaragoza",
        "Leads pipeline",
        "Cobertura %",
        "Alerta",
    ]

    try:
        ws = sh.worksheet("Calibración")
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title="Calibración", rows=100, cols=len(headers))
        ws.freeze(rows=1)
        logger.info("Created 'Calibración' worksheet")

    # Clear and rewrite (small dataset, idempotent)
    ws.clear()
    rows = [headers]
    for row in calibration_rows:
        rows.append([
            row.get("periodo", ""),
            row.get("defunciones_zaragoza", ""),
            row.get("etdp_herencias_zaragoza", ""),
            row.get("leads_pipeline", ""),
            f"{row.get('reach_pct', 0):.1f}%" if row.get("reach_pct") else "",
            row.get("outage_flag", ""),
        ])
    ws.update(f"A1:F{len(rows)}", rows, value_input_option="USER_ENTERED")
    logger.info("Calibración tab updated with %d rows", len(calibration_rows))


def write_csv_fallback(leads: list[LeadRow]) -> Path:
    """Write leads to a local CSV as fallback."""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    csv_path = Path(f"leads_{today}.csv")

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(LeadRow.sheet_headers())
        for lead in leads:
            writer.writerow(lead.to_row())

    return csv_path


def send_email(leads: list[LeadRow], sheet_ok: bool) -> None:
    """Send the daily lead summary email to Nadia."""
    today = datetime.now(UTC).strftime("%d/%m/%Y")
    n_new = len(leads)
    sheet_url = SHEET_URL_TEMPLATE.format(sheet_id=LEADS_SHEET_ID)

    if n_new == 0:
        subject = "NadiaAI — Leads del día — Hoy sin novedades"
        body_text = (
            f"Hola Nadia,\n\n"
            f"Hoy ({today}) no hay nuevos leads de herencia.\n\n"
            f"Tu hoja de leads: {sheet_url}\n\n"
            f"¡Buen día!\nNadiaAI"
        )
        body_html = (
            f"<p>Hola Nadia,</p>"
            f"<p>Hoy ({today}) no hay nuevos leads de herencia.</p>"
            f'<p><a href="{sheet_url}">Abrir hoja de leads</a></p>'
            f"<p>¡Buen día!<br>NadiaAI</p>"
        )
    else:
        tier_a = [ld for ld in leads if ld.tier == "A"]
        tier_b = [ld for ld in leads if ld.tier == "B"]
        # High priority: 120-180 days since death (tax deadline approaching)
        high_priority = [ld for ld in leads if ld.days_since_death and 120 <= ld.days_since_death <= 180]

        # Show top Tier A leads, then top B
        top_leads = (tier_a + tier_b)[:5]
        top_text = "\n".join(
            f"  [{ld.tier}] {ld.causante or 'Sin nombre'} — {ld.fuentes} — {ld.localidad or 'Zaragoza'}"
            + (f" — {ld.direccion}" if ld.direccion else "")
            + (f" — ⚠️ {ld.days_since_death}d desde fallecimiento" if ld.days_since_death and ld.days_since_death >= 120 else "")
            for ld in top_leads
        )
        top_html = "".join(
            f"<li><span style='color:{'#2e7d32' if ld.tier == 'A' else '#f57c00'}'>[{ld.tier}]</span> "
            f"<strong>{ld.causante or 'Sin nombre'}</strong>"
            f" — {ld.fuentes} — {ld.localidad or 'Zaragoza'}"
            + (f" — <em>{ld.direccion}</em>" if ld.direccion else "")
            + (f" — <span style='color:#ef4444'>⚠️ {ld.days_since_death}d (plazo fiscal)</span>" if ld.days_since_death and ld.days_since_death >= 120 else "")
            + "</li>"
            for ld in top_leads
        )

        # Collect active source names
        all_sources = set()
        for ld in leads:
            all_sources.update(s.strip() for s in ld.fuentes.split(",") if s.strip())
        fuentes_line = ", ".join(sorted(all_sources))

        # Highlight urgent tax deadline leads
        urgency_line = ""
        if high_priority:
            urgency_line = f"\n⚠️ {len(high_priority)} leads con plazo fiscal próximo (120-180 días)\n"

        subject = f"NadiaAI — {len(tier_a)} accionables, {len(high_priority)} urgentes ({n_new} total)"
        body_text = (
            f"Hola Nadia,\n\n"
            f"Hoy ({today}) hay {n_new} nuevos leads"
            f" ({len(tier_a)} Tier A, {len(tier_b)} Tier B):\n\n"
            f"Top leads:\n{top_text}\n"
            f"{urgency_line}\n"
            f"Fuentes activas: {fuentes_line}\n\n"
            f"Tu hoja de leads: {sheet_url}\n\n"
            f"¡Buen día!\nNadiaAI"
        )
        body_html = (
            f"<p>Hola Nadia,</p>"
            f"<p>Hoy ({today}) hay <strong>{n_new}</strong> nuevos leads"
            f" (<strong>{len(tier_a)}</strong> Tier A, {len(tier_b)} Tier B):</p>"
            f"<ul>{top_html}</ul>"
            + (f"<p style='color:#ef4444;font-weight:bold'>⚠️ {len(high_priority)} leads con plazo fiscal próximo (120-180 días)</p>" if high_priority else "")
            + f"<p style='color:#666'>Fuentes activas: {fuentes_line}</p>"
            f'<p><a href="{sheet_url}">Abrir hoja de leads</a></p>'
            f"<p>¡Buen día!<br>NadiaAI</p>"
        )

    _send_smtp(MAMA_EMAIL, subject, body_text, body_html)
    logger.info("Daily email sent to Nadia — %d leads", n_new)


_ALERT_PREFIX = {"WARN": "⚠️ [AVISO] ", "FAIL": "🚨 [FALLO] "}


def render_run_digest(summary: dict | None, leads: list | None = None) -> tuple[str, str, str]:
    """Run-health + top-new-leads block for the daily email.

    Returns ``(subject_prefix, text, html)``. ``summary['health']`` (from
    ``nadia_ai.health``) drives the subject prefix: empty when OK, an alert marker
    on WARN/FAIL. Pure function — no I/O — so it is easy to preview and test.
    """
    summary = summary or {}
    health = summary.get("health") or {}
    status = health.get("status", "")
    prefix = _ALERT_PREFIX.get(status, "")
    esc = _html.escape

    lines_t: list[str] = []
    lines_h: list[str] = []
    color = {"OK": "#2e7d32", "WARN": "#f57c00", "FAIL": "#c62828"}.get(status, "#666")
    if status:
        lines_t.append(f"Estado del sistema: {status}")
        lines_h.append(f"<p>Estado del sistema: <strong style='color:{color}'>{esc(status)}</strong></p>")
        problems = [s for s in health.get("sources", []) if s.get("status") != "OK"]
        problems_t = [f"  {s['status']} {s['source']}: {s['message']}" for s in problems]
        problems_t += [f"  RUN: {m}" for m in health.get("run_messages", [])]
        if problems_t:
            lines_t.append("Incidencias:\n" + "\n".join(problems_t))
            lines_h.append("<ul>" + "".join(f"<li>{esc(x.strip())}</li>" for x in problems_t) + "</ul>")
    parts = []
    if "tier_a" in summary:
        parts.append(f"{summary.get('tier_a', 0)} Tier A / {summary.get('tier_b', 0)} Tier B nuevos")
    if summary.get("elapsed_seconds") is not None:
        parts.append(f"{summary['elapsed_seconds']:.0f}s")
    if summary.get("errors"):
        parts.append(f"{len(summary['errors'])} errores")
    if parts:
        lines_t.append("Resumen de la ejecución: " + ", ".join(parts))
        lines_h.append(f"<p style='color:#666'>Resumen de la ejecución: {esc(', '.join(parts))}</p>")

    top = [ld for ld in (leads or []) if getattr(ld, "tier", "") in ("A", "B")]
    top.sort(key=lambda ld: (ld.tier, -(ld.days_since_death or 0)))
    if top:
        lines_t.append("Mejores leads nuevos:")
        items_h = []
        for ld in top[:5]:
            where = ld.localidad or "—"
            who = ld.causante or "Sin nombre"
            lines_t.append(f"  [{ld.tier}] {who} — {where} — {ld.fuentes}")
            items_h.append(f"<li>[{esc(ld.tier)}] <strong>{esc(who)}</strong> — {esc(where)} — {esc(ld.fuentes or '')}</li>")
        lines_h.append("<p>Mejores leads nuevos:</p><ul>" + "".join(items_h) + "</ul>")
    return prefix, "\n".join(lines_t), "".join(lines_h)


def _dry_run() -> bool:
    return os.getenv("EMAIL_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


def email_run_digest(summary: dict | None, leads: list | None = None) -> bool:
    """Digest-only email (no attachment): health + top leads. Used as the alert path
    when the worklist could not be built, so a WARN/FAIL is never silent."""
    return email_worklist(None, summary, leads=leads)


def email_worklist(
    xlsx_path: str | Path | None,
    summary: dict | None = None,
    leads: list | None = None,
) -> bool:
    """Email the daily actionable worklist (leads_accionables .xlsx) to Nadia.

    The dashboard remains the live view; this puts the same A/B worklist in her
    inbox every morning as an attachment she can open with no setup, plus a run
    health summary and the top new leads. The subject carries an alert marker on
    health WARN/FAIL. With ``xlsx_path=None`` it sends the digest alone.

    Gracefully skips (returns False) when SMTP or the recipient is not configured,
    so it can never break the pipeline run. With ``EMAIL_DRY_RUN=1`` nothing is
    sent: the HTML/text are written to ``EMAIL_PREVIEW_DIR`` (default logs/email_preview).
    """
    dry = _dry_run()
    path = Path(xlsx_path) if xlsx_path else None
    if not dry and not (SMTP_USER and SMTP_PASSWORD and MAMA_EMAIL):
        logger.info("SMTP/recipient not configured — worklist email skipped")
        return False
    if path is not None and not path.exists():
        logger.warning("Worklist file %s not found — sending digest without attachment", path)
        path = None

    summary = summary or {}
    today = datetime.now(UTC).strftime("%d/%m/%Y")
    n_a = summary.get("tier_a")
    n_b = summary.get("tier_b")
    counts = (
        f" ({n_a} Tier A, {n_b} Tier B nuevos hoy)"
        if n_a is not None and n_b is not None
        else ""
    )
    prefix, digest_t, digest_h = render_run_digest(summary, leads)

    if path is not None:
        subject = f"{prefix}NadiaAI — Lista de leads accionables {today}"
        main_t = (
            f"Adjunto la lista de leads accionables de hoy ({today}){counts}.\n\n"
            f"Ábrela y trabaja de arriba abajo: ya viene ordenada por prioridad y "
            f"plazo legal, con las hojas Zaragoza-Aragón, España y una Guía.\n"
            f"Solo incluye leads Tier A (calientes) y B (templados)."
        )
        main_h = (
            f"<p>Adjunto la <strong>lista de leads accionables</strong> de hoy "
            f"({today}){counts}.</p>"
            f"<p>Ábrela y trabaja de arriba abajo: ya viene ordenada por prioridad y "
            f"plazo legal, con las hojas <em>Zaragoza-Aragón</em>, <em>España</em> y "
            f"una <em>Guía</em>. Solo incluye leads <strong>Tier A</strong> (calientes) "
            f"y <strong>B</strong> (templados).</p>"
        )
    else:
        subject = f"{prefix or '⚠️ [AVISO] '}NadiaAI — Resumen del día {today} (sin lista adjunta)"
        main_t = f"Hoy ({today}) no se pudo generar la lista de leads accionables."
        main_h = f"<p>Hoy ({today}) no se pudo generar la lista de leads accionables.</p>"

    body_text = "Hola Nadia,\n\n" + main_t + ("\n\n" + digest_t if digest_t else "") + "\n\n¡Buen día!\nNadiaAI"
    body_html = "<p>Hola Nadia,</p>" + main_h + digest_h + "<p>¡Buen día!<br>NadiaAI</p>"

    _send_smtp(MAMA_EMAIL, subject, body_text, body_html, attachment=path)
    logger.info("Worklist %s — %s", "previewed (dry run)" if dry else "emailed", subject)
    return True


def send_dev_alert(error_msg: str) -> None:
    """Send a failure alert to the developer."""
    if not DEV_ALERT_EMAIL:
        return
    subject = "NadiaAI — Pipeline error"
    body = f"Pipeline failed:\n\n{error_msg}"
    _send_smtp(DEV_ALERT_EMAIL, subject, body, f"<p>{body}</p>")


def _send_smtp(
    to: str,
    subject: str,
    body_text: str,
    body_html: str,
    attachment: Path | None = None,
) -> None:
    """Send an email via Gmail SMTP, optionally with a file attachment.

    ``EMAIL_DRY_RUN=1``: write the HTML/text to ``EMAIL_PREVIEW_DIR`` instead of sending.
    """
    if _dry_run():
        out = Path(os.getenv("EMAIL_PREVIEW_DIR", "logs/email_preview"))
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        (out / f"email_{stamp}.html").write_text(
            f"<!doctype html><meta charset='utf-8'><title>{_html.escape(subject)}</title>"
            f"<p><small>To: {_html.escape(to)} — Subject: {_html.escape(subject)}"
            f"{' — attachment: ' + attachment.name if attachment else ''}</small></p>{body_html}",
            encoding="utf-8",
        )
        (out / f"email_{stamp}.txt").write_text(f"Subject: {subject}\nTo: {to}\n\n{body_text}", encoding="utf-8")
        logger.info("EMAIL_DRY_RUN: preview written to %s", out)
        return
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = to

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(body_text, "plain", "utf-8"))
    alt.attach(MIMEText(body_html, "html", "utf-8"))
    msg.attach(alt)

    if attachment is not None:
        from email.mime.base import MIMEBase
        from email import encoders

        part = MIMEBase("application", "octet-stream")
        part.set_payload(attachment.read_bytes())
        encoders.encode_base64(part)
        part.add_header(
            "Content-Disposition", f'attachment; filename="{attachment.name}"'
        )
        msg.attach(part)

    # Port 465 (SSL) preferred over 587 (STARTTLS) — more reliable from GitHub Actions runners
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)
