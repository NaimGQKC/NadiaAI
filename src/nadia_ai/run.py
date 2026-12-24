"""Pipeline entry point: python -m nadia_ai

Phase 2: Inheritance Capture Engine — Death & Heirs niche only.
Deleted sources: Solares, Licencias, Servihabitat.
New steps: LLM heir extraction (Ollama), Plusvalía Clock recomputation.
"""

import logging
import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta

from nadia_ai.config import SPAIN_WIDE
from nadia_ai.db import get_connection, init_db, purge_expired_persons
from nadia_ai.logging_config import setup_logging

logger = logging.getLogger("nadia_ai.run")


def run_pipeline(days: int = 90) -> dict:
    """Execute the full daily pipeline. Returns a summary dict."""
    start = time.monotonic()
    structured = "--cron" in sys.argv
    if "--dry-run-email" in sys.argv:  # write the email HTML to logs/email_preview, send nothing
        import os as _os

        _os.environ["EMAIL_DRY_RUN"] = "1"
    setup_logging(structured=structured)

    # Override days from CLI if present
    if "--days" in sys.argv:
        try:
            idx = sys.argv.index("--days")
            days = int(sys.argv[idx + 1])
        except (ValueError, IndexError):
            pass

    logger.info("Pipeline started for last %d days at %s", days, datetime.now(UTC).isoformat())

    # Step 1: Database setup and TTL cleanup
    conn = get_connection()
    init_db(conn)
    purged = purge_expired_persons(conn)
    logger.info("TTL cleanup: purged %d expired person records", purged)

    summary = {
        "started_at": datetime.now(UTC).isoformat(),
        "purged_persons": purged,
        "tablon_new": 0,
        "boa_new": 0,
        "bop_new": 0,
        "boe_new": 0,
        "borme_new": 0,
        "esquelas_new": 0,
        "defunciones_new": 0,
        "iesquelas_new": 0,
        "cee_new": 0,
        "traspasos_new": 0,
        "ite_new": 0,
        "enriched": 0,
        "obras_enriched": 0,
        "deadlines_recomputed": 0,
        "heirs_extracted": 0,
        "leads_today": 0,
        "errors": [],
    }

    # Soft wall-clock budget. The network-heavy enrichment steps below fetch one
    # BOE PDF per lead; with a large notarial backlog they can run for tens of
    # minutes and, on CI, overran the job timeout before the worklist email could
    # send. Once this budget is spent we skip the remaining *optional* enrichment
    # and go straight to merge/export/deliver (which never depend on it), so a
    # slow BOE day can never again starve delivery. 0 disables the guard.
    from nadia_ai.health import attach_health
    from nadia_ai.pipeline_guard import PipelineGuard, env_int, run_scrapers
    from nadia_ai.run_report import RunReport

    # Soft budget: optional steps are not started once spent (and get it as a
    # `deadline=` where they support one). Hard budget (default soft+240s): an optional
    # step still running is interrupted. Core steps (merge, delivery, call-list, email)
    # are never skipped. Every step is isolated + recorded in the run report.
    _budget_s = env_int("PIPELINE_SOFT_BUDGET_SECONDS", 1080)  # 18 min
    _hard_s = env_int("PIPELINE_HARD_BUDGET_SECONDS", -1)
    _t0 = time.monotonic()
    report = RunReport()
    report.snapshot_before(conn)
    guard = PipelineGuard(
        report, summary, conn=conn, soft_s=_budget_s, hard_s=None if _hard_s < 0 else _hard_s, t0=_t0
    )
    report.config = guard.config_snapshot()
    _budget_ok = guard.budget_ok

    # Step 1b: Recompute Plusvalía Clock for all existing leads
    with guard.step("deadlines", error_key="deadlines", optional=False, hard=False) as st:
        from nadia_ai.merge import recompute_all_deadlines, init_leads_schema

        init_leads_schema(conn)
        recomputed = recompute_all_deadlines(conn)
        summary["deadlines_recomputed"] = recomputed
        logger.info("Plusvalía Clock: recomputed %d lead deadlines", recomputed)

    # Step 2-5: Parallel Scraping
    cutoff_date = datetime.now(UTC) - timedelta(days=days)
    
    # Mapping of scraper keys to (module_path, function_name, args)
    scrapers_config = {
        "tablon": ("nadia_ai.scrapers.tablon", "scrape_tablon", {"since": cutoff_date}),
        "boa": ("nadia_ai.scrapers.boa", "scrape_boa", {"since": cutoff_date}),
        "bop": ("nadia_ai.scrapers.bop", "scrape_bop", {"since": cutoff_date}),
        "boe": ("nadia_ai.scrapers.boe", "scrape_boe", {"days": 10}), # Increased days for deeper scan
        "borme": ("nadia_ai.scrapers.borme", "scrape_borme", {}),
        "esquelas": ("nadia_ai.scrapers.esquelas", "scrape_esquelas", {"since": cutoff_date}),
        "heraldo": ("nadia_ai.scrapers.heraldo", "scrape_heraldo", {"since": cutoff_date}),
        "dnavarra": ("nadia_ai.scrapers.dnavarra", "scrape_dnavarra", {"since": cutoff_date}),
        "altoaragon": ("nadia_ai.scrapers.altoaragon", "scrape_altoaragon", {"since": cutoff_date}),
        "defunciones": ("nadia_ai.scrapers.defunciones", "scrape_defunciones", {"since": cutoff_date}),
        "rememori": ("nadia_ai.scrapers.rememori", "scrape_rememori", {"since": cutoff_date}),
        "iesquelas": ("nadia_ai.scrapers.iesquelas", "scrape_iesquelas", {"since": cutoff_date}),
        "cee": ("nadia_ai.scrapers.cee", "scrape_cee", {}),
        "ite": ("nadia_ai.scrapers.ite", "scrape_ite", {}),
        # NOTE: subastas removed as a lead source per client decision — auctions
        # are buy-side deals for investors, not listing leads. Kept only as the
        # subasta_activa context flag in Step 7c enrichment (Tier X, no outreach).
        "traspasos": ("nadia_ai.scrapers.traspasos", "scrape_traspasos", {"zaragoza_only": not SPAIN_WIDE}),
    }

    logger.info("Starting concurrent scrapers (isolated, time-boxed)...")
    _scrape_phase_s = env_int("SCRAPE_PHASE_BUDGET_SECONDS", 720)
    all_records = run_scrapers(
        scrapers_config,
        report,
        summary,
        max_workers=env_int("SCRAPER_MAX_WORKERS", 5),
        per_scraper_timeout_s=env_int("SCRAPER_TIMEOUT_SECONDS", 480),
        phase_budget_s=min(_scrape_phase_s, _budget_s) if _budget_s > 0 else _scrape_phase_s,
    )
    # Persist per-source results NOW: health grading works even if the run dies later.
    report.persist(conn)

    # ── AGGREGATE & PROCESS ────────────────────────────────────────

    # Step 6: Enrich via Catastro and persist
    with guard.step("catastro_enrich", error_key="catastro", optional=True, hard=True) as st:
        from nadia_ai.catastro import enrich_and_persist

        enriched = enrich_and_persist(conn, all_records)
        summary["enriched"] = enriched
        st.set(rows_in=len(all_records), rows_out=enriched)
        logger.info("Enriched %d records via Catastro", enriched)

    # Step 7: Merge leads (dedup, tier classification, Plusvalía Clock)
    with guard.step("merge", error_key="merge", optional=False, hard=False) as st:
        from nadia_ai.merge import merge_leads

        merge_stats = merge_leads(conn, all_records)
        summary["leads_created"] = merge_stats["created"]
        st.set(rows_in=len(all_records), rows_out=merge_stats["created"] + merge_stats["merged"])
        summary["leads_merged"] = merge_stats["merged"]
        summary["leads_skipped"] = merge_stats["skipped"]
        logger.info(
            "Merge: %d created, %d merged, %d skipped",
            merge_stats["created"],
            merge_stats["merged"],
            merge_stats["skipped"],
        )

    # Step 7b: LLM Heir Extraction (Ollama — optional, graceful degradation)
    with guard.step("heir_extraction", error_key="llm_extraction", optional=True, hard=True) as st:
        from nadia_ai.utils.extraction import run_heir_extraction

        # Pass the budget deadline INTO extraction: each lead can cost ~80s on a
        # slow/garbled LLM (4 retries), so the per-lead loop must stop at the
        # deadline itself — checking only before the step (like the others) let it
        # overrun to 30 min in run #54.
        _deadline = (_t0 + _budget_s) if _budget_s > 0 else None
        extracted = run_heir_extraction(
            conn, limit=env_int("LLM_EXTRACTION_MAX_PER_RUN", 400), deadline=_deadline
        ) if _budget_ok("heir extraction") else 0
        summary["heirs_extracted"] = extracted
        st.set(rows_out=extracted)
        logger.info("LLM heir extraction: %d leads enriched", extracted)

    # Step 7b2: Resolve street addresses → referencia catastral via Catastro
    # callejero. Only leads with a street number are candidates (most obituary
    # leads are city-only and cannot get an RC). Runs after heir extraction so
    # any address extracted from edict text is included before the obras join.
    with guard.step("rc_resolve", error_key="rc_resolve", optional=True, hard=True) as st:
        from nadia_ai.catastro import resolve_lead_addresses

        rc_resolved = resolve_lead_addresses(conn, limit=env_int("CATASTRO_RC_MAX_PER_RUN", 200)) if _budget_ok("catastro RC") else 0
        summary["rc_resolved"] = rc_resolved
        st.set(rows_out=rc_resolved)
        logger.info("Catastro address→RC: %d leads resolved", rc_resolved)

    # Step 7b2b: Office-contact backfill — fill the handling office (notaría for
    # BOE-N, court for BOE-TEJU/V.B), its phone/email, the procedure number and any
    # named parties straight from the structured edict text. Deterministic (regex,
    # no LLM), idempotent, and free. THIS is the real contact path for inheritance
    # leads; citizen-heir web search (Step 7b3) is ~0% in Spain.
    with guard.step("office_backfill", error_key="office_backfill", optional=True, hard=True) as st:
        from nadia_ai.utils.edict_parse import backfill_edict_contacts

        # limit caps a single pass (one BOE PDF fetch per lead); the budget guard
        # caps the cumulative time across enrichment steps.
        _backfill_limit = env_int("BOE_BACKFILL_MAX_PER_RUN", 400)
        office_stats = (
            backfill_edict_contacts(
                conn,
                limit=_backfill_limit,
                deadline=(_t0 + _budget_s) if _budget_s > 0 else None,
            )
            if _budget_ok("office-contact backfill")
            else {}
        )
        summary["office_contacts"] = office_stats
        st.set(rows_out=office_stats.get("office", 0), stats=office_stats)
        logger.info("Office-contact backfill: %s", office_stats)

    # Step 7b2b2: Postal-code backfill — street direcciones (mostly parsed from notarial
    # edicts above) get a código postal + confidence, which the property-registry nota
    # simple by address needs. CartoCiudad (IGN) with Nominatim fallback, SQLite-cached
    # (negatives included), never raises. POSTAL_BACKFILL_MAX_PER_RUN caps network
    # lookups per run (cache hits are free); 0 disables the step.
    with guard.step("postal_codes", error_key="postal_codes", optional=True, hard=True) as st:
        from nadia_ai.utils.postal import backfill_postal_codes

        _postal_limit = env_int("POSTAL_BACKFILL_MAX_PER_RUN", 300)
        postal_stats = (
            backfill_postal_codes(conn, limit=_postal_limit)
            if _postal_limit > 0 and _budget_ok("postal-code backfill")
            else {}
        )
        summary["postal_codes"] = postal_stats
        st.set(rows_out=postal_stats.get("filled", 0), stats=postal_stats)
        logger.info("Postal-code backfill: %s", postal_stats)

    # Step 7b2c2: Address check — does the parsed street/number/flat exist in the Catastro,
    # and is it precise enough for a nota simple? Stores a verdict and the flat's reference.
    # ADDRESS_CHECK_MAX_PER_RUN caps leads per run (~5 s each, 4 min at most); 0 disables the step.
    with guard.step("address_check", error_key="address_check", optional=True, hard=True) as st:
        from nadia_ai.utils.address_check import backfill_address_checks

        _check_limit = env_int("ADDRESS_CHECK_MAX_PER_RUN", 60)
        check_stats = (
            backfill_address_checks(conn, limit=_check_limit, deadline=time.monotonic() + 240)
            if _check_limit > 0 and _budget_ok("address check")
            else {}
        )
        summary["address_check"] = check_stats
        st.set(rows_out=check_stats.get("checked", 0), stats=check_stats)
        logger.info("Address check: %s", check_stats)

    # Step 7b2d: Heraldo heir backfill — fill named family (spouse/children) parsed
    # deterministically from the "Sus apenados" block of Heraldo de Aragón esquelas.
    # This is the highest-value LOCAL signal (a death notice that names the heirs).
    # merge already persists these at scrape time; this is the idempotent safety net
    # for any Heraldo lead created without them (e.g. via a cross-source merge).
    with guard.step("heraldo_heirs", error_key="heraldo_heirs", optional=True, hard=True) as st:
        from nadia_ai.scrapers.heraldo import backfill_heraldo_heirs

        heraldo_heirs = (
            backfill_heraldo_heirs(conn, limit=env_int("HERALDO_BACKFILL_MAX_PER_RUN", 200))
            if _budget_ok("heraldo heir backfill")
            else {}
        )
        summary["heraldo_heirs"] = heraldo_heirs
        st.set(stats=heraldo_heirs)
        logger.info("Heraldo heir backfill: %s", heraldo_heirs)

    # Step 7b2e: Early-signal linker — join obituary leads to their later BOE-N/Tablón edict
    # lead (name + municipality/province + death date; ambiguity -> no link; weak links are
    # stored but never applied). Fills the edict's missing death date/heirs from the obituary
    # and sets expected_edict_window on obituary leads still waiting for their edict.
    # Pure SQLite, no network, runs after the edict + Heraldo backfills so both sides are as
    # complete as they will get.
    with guard.step("linking", error_key="linking", optional=True, hard=True) as st:
        from nadia_ai.linking import run_linking

        link_stats = run_linking(conn)
        summary["linking"] = link_stats
        logger.info("Early-signal linking: %s", link_stats)

    # Step 7b2c: Notaría phone resolution — fill the public phone of the notaría
    # handling each BOE-N declaración (name+city known from the edict, no phone in
    # the text). Unlike heir search this CONVERTS (~100%): notarías are public, so
    # this makes the warmest cohort callable. Citation+format guarded; only touches
    # leads missing a phone, so it's ~12 calls/day in steady state.
    with guard.step("office_phones", error_key="office_phones", optional=True, hard=True) as st:
        from nadia_ai.enrich_contact import resolve_office_phones

        office_phones = resolve_office_phones(conn, limit=env_int("OFFICE_PHONE_MAX_PER_RUN", 400)) if _budget_ok("notaría phone") else 0
        summary["office_phones"] = office_phones
        st.set(rows_out=office_phones)
        logger.info("Notaría phone resolution: %d leads got a phone", office_phones)

    # Step 7b3: Contact discovery — search-native LLM (Perplexity Sonar) turns an
    # heir/causante name + city into a personal contact path. OFF by default
    # (CONTACT_ENRICH_MAX_PER_RUN=0): measured ~0% for citizen heirs in Spain, so it
    # only burns budget. Left wired for a real skip-trace provider or a manual pass.
    with guard.step("contact_enrichment", error_key="contact_enrichment", optional=True, hard=True) as st:
        from nadia_ai.enrich_contact import run_contact_enrichment

        contacts = run_contact_enrichment(conn) if _budget_ok("contact discovery") else 0
        summary["contacts_found"] = contacts
        st.set(rows_out=contacts)
        logger.info("Contact enrichment: %d leads got a contact path", contacts)

    # Step 7c: Enrichment — cross-join subastas and obras data to leads
    with guard.step("enrichment", error_key="enrichment", optional=True, hard=True) as st:
        from nadia_ai.enrichment import (
            enrich_leads_from_obras,
            enrich_leads_from_subastas,
            fetch_obras,
            fetch_subastas,
            init_enrichment_schema,
        )

        init_enrichment_schema(conn)
        # Network fetches hit subastas.boe.es (often IP-blocked from CI, 60s
        # timeouts) — skip them once the budget is spent, but still cross-join any
        # data already cached so delivery is never delayed by this step.
        if _budget_ok("subastas/obras fetch"):
            fetch_subastas(conn)
            fetch_obras(conn)
        subastas_enriched = enrich_leads_from_subastas(conn)
        obras_enriched = enrich_leads_from_obras(conn)
        summary["subastas_enriched"] = subastas_enriched
        summary["obras_enriched"] = obras_enriched
        logger.info("Enrichment: %d obras matched, %d subastas matched", obras_enriched, subastas_enriched)

    # Step 7d: Export to Phantombuster (Tier A only)
    with guard.step("phantombuster", error_key="phantombuster", optional=True, hard=True) as st:
        from nadia_ai.export_for_enrichment import run_export
        run_export()
        logger.info("Phantombuster export complete")

    # Step 8: Compute today's leads and deliver
    leads: list = []
    with guard.step("delivery", error_key="delivery", optional=False, hard=False) as st:
        from nadia_ai.delivery import compute_todays_leads, deliver

        leads = compute_todays_leads(conn)
        summary["leads_today"] = len(leads)
        st.set(rows_out=len(leads))
        summary["tier_a"] = sum(1 for l in leads if l.tier == "A")
        summary["tier_b"] = sum(1 for l in leads if l.tier == "B")
        logger.info("Today's leads: %d (A=%d, B=%d)", len(leads), summary["tier_a"], summary["tier_b"])

        deliver(leads, summary)

    # Health verdict BEFORE the email so the digest carries run health + an alert subject.
    attach_health(conn, report, summary)

    # Step 8b: Refresh the agent-facing actionable call-list (exports/*.xlsx).
    # The dashboard is the primary delivery; this is the offline worklist the agent
    # opens — ranked by open legal-deadline + action class. Never break the run.
    if isinstance(conn, sqlite3.Connection):
        with guard.step("call_list", error_key="call_list", optional=False, hard=False) as st:
            from tools.export_call_list import build

            xlsx = build()
            summary["call_list"] = xlsx
            logger.info("Actionable call-list written to %s", xlsx)

            # Email the worklist to Nadia as an attachment (skips silently if
            # SMTP/recipient not configured). The dashboard is the live view;
            # this is the zero-setup copy in her inbox each morning.
            with guard.step("worklist_email", error_key="worklist_email", optional=False, hard=False) as st:
                from nadia_ai.delivery import email_worklist

                if email_worklist(xlsx, summary, leads=leads):
                    summary["worklist_emailed"] = True

    # Alert path: if the worklist email did not go out (call-list failed / SMTP error) but the
    # run is WARN/FAIL, send the health digest alone so a problem is never silent.
    _alert = (
        not summary.get("worklist_emailed")
        and isinstance(conn, sqlite3.Connection)
        and (attach_health(conn, report, summary) or {}).get("status") in ("WARN", "FAIL")
    )
    if _alert:
        with guard.step("alert_email", optional=False, hard=False):
            from nadia_ai.delivery import email_run_digest

            if email_run_digest(summary, leads):
                summary["alert_emailed"] = True

    # Step 8c: FSBO ("venta por particular") feed — scrape pisos.com ONCE and write
    # the FSBO call-list, then hand the same listings to the outreach pack (8d) so
    # the owner-phone scrape isn't repeated. Standalone product (NOT merged into the
    # inheritance DB); never break the run.
    fsbo_leads: list = []
    if isinstance(conn, sqlite3.Connection) and _budget_ok("FSBO feed"):
        with guard.step("fsbo", error_key="fsbo", optional=True, hard=True) as st:
            from nadia_ai.config import FSBO_LOCALIDADES
            from nadia_ai.scrapers.fsbo import scrape_fsbo
            from tools.fsbo_export import build as build_fsbo

            fsbo_leads = scrape_fsbo(localidades=FSBO_LOCALIDADES, max_per_loc=60)
            fsbo_xlsx = build_fsbo(leads=fsbo_leads)
            summary["fsbo_listings"] = len(fsbo_leads)
            summary["fsbo_with_phone"] = sum(1 for x in fsbo_leads if x.get("phone"))
            logger.info("FSBO feed: %d listings (%d w/ phone) -> %s",
                        len(fsbo_leads), summary["fsbo_with_phone"], fsbo_xlsx)

    # Step 8d: Outreach pack — per-lead, channel-appropriate Spanish copy (FSBO call
    # scripts + inheritance/obituary letters). Deterministic by default (free, no
    # LLM); reuses the Step-8c FSBO listings. The agent's ready-to-send morning pack.
    if isinstance(conn, sqlite3.Connection) and _budget_ok("outreach pack"):
        with guard.step("outreach", error_key="outreach", optional=True, hard=True) as st:
            from tools.generate_outreach import build as build_outreach

            outreach_xlsx = build_outreach(fsbo_leads=fsbo_leads, use_llm=False)
            summary["outreach_export"] = outreach_xlsx
            logger.info("Outreach pack -> %s", outreach_xlsx)

    elapsed = time.monotonic() - start
    summary["elapsed_seconds"] = round(elapsed, 2)
    logger.info(
        "Pipeline finished in %.2fs — %d leads, %d errors",
        elapsed,
        summary["leads_today"],
        len(summary["errors"]),
    )

    # Final run report: new leads by tier/source, backfill deltas, LLM cost, health verdict.
    # Stored in the run_reports table (history for `python -m nadia_ai.health`) and as a
    # JSON artifact (logs/run_report_*.json). Counts only — no personal data.
    try:
        report.finalize(conn, summary, elapsed_s=elapsed)
        summary["new_leads_by_tier"] = report.new_leads.get("by_tier", {})
        attach_health(conn, report, summary)
        if isinstance(conn, sqlite3.Connection):
            summary["run_report"] = str(report.write_json() or "")
            logger.info(
                "Run report %s: health=%s", report.run_id, (summary.get("health") or {}).get("status")
            )
    except Exception as e:
        logger.error("Run report failed (non-critical): %s", e)

    # Persist the summary so per-scraper counts and errors survive the run.
    # Scrapers that silently yield 0 records are invisible otherwise.
    try:
        import json
        from pathlib import Path

        logs_dir = Path("logs")
        logs_dir.mkdir(exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
        summary_path = logs_dir / f"run_summary_{stamp}.json"
        summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        logger.info("Run summary written to %s", summary_path)
        zero_scrapers = [
            k.removesuffix("_new") for k, v in summary.items() if k.endswith("_new") and v == 0
        ]
        if zero_scrapers:
            logger.warning("Scrapers with ZERO records this run: %s", ", ".join(zero_scrapers))
    except Exception as e:
        logger.error("Failed to write run summary: %s", e)

    # Append a cumulative-metrics snapshot + refresh docs/METRICS.md so engine
    # health is tracked over time (never let this break the pipeline). Guard on a
    # real sqlite connection so a mocked conn under test can't pollute the file.
    if isinstance(conn, sqlite3.Connection):
        try:
            from tools.metrics_snapshot import append_snapshot, render_doc, snapshot

            append_snapshot(snapshot(conn), label="daily run")
            render_doc()
            logger.info("Metrics snapshot appended (docs/METRICS.md)")
        except Exception as e:
            logger.error("Metrics snapshot failed (non-critical): %s", e)

    conn.close()
    return summary


if __name__ == "__main__":
    run_pipeline()
