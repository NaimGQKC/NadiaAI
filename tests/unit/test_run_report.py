"""Run report, pipeline guard (isolation + time budgets) and digest rendering — synthetic data."""

import json
import logging
import sqlite3
import sys
import time
import types
from datetime import UTC, datetime, timedelta

from nadia_ai.delivery import render_run_digest
from nadia_ai.pipeline_guard import PipelineGuard, env_int, run_scrapers
from nadia_ai.run_report import (
    COUNTERS,
    RunReport,
    ScraperLogCounter,
    SourceResult,
    StepRecord,
    coverage_snapshot,
    new_leads_since,
    record_fetch,
    record_llm_call,
)


def _lead(conn, tier="B", sources='["Esquelas"]', **cols):
    cols.setdefault("causante", "SYNTH TEST")
    names = ["tier", "sources", *cols]
    conn.execute(
        f"INSERT INTO leads ({','.join(names)}) VALUES ({','.join('?' * len(names))})",
        [tier, sources, *cols.values()],
    )
    conn.commit()


class TestCoverageAndNewLeads:
    def test_backfill_delta_is_after_minus_before(self, db_conn):
        _lead(db_conn)
        rep = RunReport()
        rep.snapshot_before(db_conn)
        _lead(db_conn, direccion="Calle Mayor 3", nif="12345678Z", contact_phone="976000000",
              heir_names_json='["X Y"]', codigo_postal="50001")
        rep.finalize(db_conn, {"errors": []})
        assert rep.coverage_before["leads_total"] == 1
        assert rep.coverage_after["leads_total"] == 2
        assert rep.backfill_stats() == {"street": 1, "dni": 1, "phone": 1, "heirs": 1, "postal": 1}

    def test_street_requires_a_number(self, db_conn):
        _lead(db_conn, direccion="Zaragoza")
        assert coverage_snapshot(db_conn)["street"] == 0

    def test_new_leads_by_tier_and_source(self, db_conn):
        since = datetime.now(UTC) - timedelta(minutes=5)
        _lead(db_conn, "A", '["BOE Notarial", "Esquelas"]')
        _lead(db_conn, "B", '["Esquelas"]')
        db_conn.execute("UPDATE leads SET first_seen_at='2001-01-01 00:00:00' WHERE id=2")
        _lead(db_conn, "A", '["Heraldo"]')
        res = new_leads_since(db_conn, since)
        assert res["total"] == 2
        assert res["by_tier"] == {"A": 2}
        assert res["by_source"] == {"BOE Notarial": 1, "Esquelas": 1, "Heraldo": 1}

    def test_non_sqlite_connection_is_tolerated(self):
        assert coverage_snapshot(object())["leads_total"] == 0
        assert new_leads_since(object(), datetime.now(UTC))["total"] == 0
        assert RunReport().persist(object()) is False


class TestPersistence:
    def test_persist_roundtrip_and_upsert(self, db_conn):
        rep = RunReport()
        rep.add_step(StepRecord("merge", duration_s=1.5, rows_in=10, rows_out=7))
        rep.add_source(SourceResult("esquelas", 350, "ok", 12.0))
        rep.add_source(SourceResult("rememori", 0, "ok", 3.0, "0 records; first warning: 403", 4, 4))
        assert rep.persist(db_conn)
        rep.finalize(db_conn, {"errors": ["x: boom"]})
        assert rep.persist(db_conn)  # upsert, not duplicate
        assert db_conn.execute("SELECT COUNT(*) FROM run_reports").fetchone()[0] == 1
        row = db_conn.execute("SELECT status, error_count, report_json FROM run_reports").fetchone()
        assert row[0] == "complete" and row[1] == 1
        data = json.loads(row[2])
        assert data["steps"][0]["rows_out"] == 7
        assert data["sources"]["rememori"]["fetch_failures"] == 4
        src = db_conn.execute(
            "SELECT records, fetch_failures FROM run_source_results WHERE source='rememori'"
        ).fetchone()
        assert tuple(src) == (0, 4)

    def test_write_json_artifact(self, tmp_path):
        rep = RunReport()
        rep.finalize(sqlite3.connect(":memory:"), {"errors": []})
        path = rep.write_json(tmp_path)
        assert path.exists()
        latest = json.loads((tmp_path / "run_report_latest.json").read_text(encoding="utf-8"))
        assert latest["run_id"] == rep.run_id
        assert {"steps", "sources", "new_leads", "backfill", "llm", "fetch"} <= set(latest)


class TestCounters:
    def test_llm_cost_estimate(self, monkeypatch):
        monkeypatch.setenv("LLM_COST_PER_MTOK_IN", "1.0")
        monkeypatch.setenv("LLM_COST_PER_MTOK_OUT", "2.0")
        monkeypatch.setenv("LLM_COST_PER_SEARCH", "0.01")
        COUNTERS.reset()
        record_llm_call("extraction", True, 1_000_000, 500_000)
        record_llm_call("extraction", False)
        record_llm_call("perplexity", True)
        snap = COUNTERS.snapshot()
        assert snap["llm_calls"] == 3 and snap["llm_failed"] == 1
        assert snap["llm_by_provider"]["extraction"]["cost_usd"] == 2.0
        assert snap["llm_cost_usd_estimate"] == 2.01

    def test_fetch_counters(self):
        COUNTERS.reset()
        record_fetch("edict_pdf", retried=True)
        record_fetch("edict_pdf", failed=True)
        snap = COUNTERS.snapshot()
        assert snap["fetch_failures"] == {"edict_pdf": 1}
        assert snap["fetch_retries"] == {"edict_pdf": 1}

    def test_scraper_log_counter_flags_http_failures(self):
        c = ScraperLogCounter().attach()
        try:
            logging.getLogger("nadia_ai.scrapers.rememori").warning("GET failed: 403 Forbidden")
            logging.getLogger("nadia_ai.scrapers.rememori").warning("parsed 0 cards")
            logging.getLogger("nadia_ai.other").warning("ignored")
        finally:
            c.detach()
        assert c.warnings["rememori"] == 2
        assert c.fetch_failures["rememori"] == 1
        assert "403" in c.first_message["rememori"]

    def test_env_int_tolerates_garbage(self, monkeypatch):
        monkeypatch.setenv("X_CAP", "abc")
        assert env_int("X_CAP", 7) == 7
        monkeypatch.setenv("X_CAP", " 12 ")
        assert env_int("X_CAP", 7) == 12
        monkeypatch.setenv("X_CAP", "")
        assert env_int("X_CAP", 7) == 7


def _fake_scrapers(**funcs):
    mod = types.ModuleType("fake_scrapers_mod")
    for k, v in funcs.items():
        setattr(mod, k, v)
    sys.modules["fake_scrapers_mod"] = mod
    return {k.removeprefix("scrape_"): ("fake_scrapers_mod", k, {}) for k in funcs}


class TestScraperIsolation:
    def test_one_failure_one_hang_do_not_stop_the_rest(self):
        def ok():
            return [1, 2, 3]

        def boom():
            raise RuntimeError("403 Forbidden")

        def hang():
            time.sleep(30)

        cfg = _fake_scrapers(scrape_ok=ok, scrape_boom=boom, scrape_hang=hang)
        cfg["missing"] = ("no_such_module_xyz", "scrape_missing", {})
        rep, summary = RunReport(), {"errors": []}
        t = time.monotonic()
        records = run_scrapers(cfg, rep, summary, max_workers=3, per_scraper_timeout_s=1, phase_budget_s=30)
        assert time.monotonic() - t < 10
        assert records == [1, 2, 3]
        assert rep.sources["ok"].status == "ok" and rep.sources["ok"].records == 3
        assert rep.sources["boom"].status == "error"
        assert rep.sources["hang"].status == "timeout"
        assert rep.sources["missing"].status == "error"
        assert summary["ok_new"] == 3 and summary["boom_new"] == 0
        assert any(e.startswith("boom: ") for e in summary["errors"])
        assert any(e.startswith("hang: ") for e in summary["errors"])
        assert any(e.startswith("submit_missing: ") for e in summary["errors"])

    def test_phase_budget_skips_unstarted_scrapers(self):
        def slow():
            time.sleep(30)

        def later():
            return [1]

        cfg = _fake_scrapers(scrape_slow=slow, scrape_later=later)
        rep, summary = RunReport(), {"errors": []}
        run_scrapers(cfg, rep, summary, max_workers=1, per_scraper_timeout_s=60, phase_budget_s=1)
        assert rep.sources["slow"].status == "timeout"
        assert rep.sources["later"].status == "skipped"

    def test_zero_records_with_warning_is_annotated(self):
        def quiet():
            logging.getLogger("nadia_ai.scrapers.quiet").warning("HTTP 403 from site")
            return []

        cfg = _fake_scrapers(scrape_quiet=quiet)
        rep = RunReport()
        run_scrapers(cfg, rep, {"errors": []}, per_scraper_timeout_s=5, phase_budget_s=10)
        res = rep.sources["quiet"]
        assert res.records == 0 and res.fetch_failures == 1
        assert "403" in res.error


class TestPipelineGuard:
    def test_failing_step_is_isolated_and_recorded(self):
        rep, summary = RunReport(), {"errors": []}
        g = PipelineGuard(rep, summary, soft_s=100)
        with g.step("a", error_key="legacy_a"):
            raise ValueError("kaput")
        with g.step("b") as st:
            st.set(rows_in=5, rows_out=4, foo="bar")
        assert summary["errors"] == ["legacy_a: kaput"]
        assert rep.step("a").status == "error" and "kaput" in rep.step("a").error
        b = rep.step("b")
        assert (b.status, b.rows_in, b.rows_out, b.extra["foo"]) == ("ok", 5, 4, "bar")

    def test_budget_exhausted_marks_step_skipped(self):
        rep, summary = RunReport(), {"errors": []}
        g = PipelineGuard(rep, summary, soft_s=1, t0=time.monotonic() - 10)
        with g.step("enrich"):
            assert g.budget_ok("enrich") is False
        assert rep.step("enrich").status == "skipped"
        assert g.budget_ok("standalone") is False
        assert rep.step("standalone").status == "skipped"
        assert summary["errors"] == []

    def test_budget_disabled_with_zero(self):
        g = PipelineGuard(RunReport(), {"errors": []}, soft_s=0)
        assert g.budget_ok("x") and g.deadline is None and g.hard_at is None

    def test_hard_budget_interrupts_a_stuck_step_and_run_continues(self):
        rep, summary = RunReport(), {"errors": []}
        g = PipelineGuard(rep, summary, soft_s=1, hard_s=1)
        t = time.monotonic()
        with g.step("stuck", error_key="stuck_key"):
            while True:
                time.sleep(0.05)
        assert time.monotonic() - t < 5
        assert rep.step("stuck").status == "timeout"
        assert summary["errors"] == ["stuck_key: hard time budget exceeded"]
        with g.step("after", optional=False):  # the run carries on (delivery would still happen)
            pass
        assert rep.step("after").status == "ok"

    def test_critical_steps_have_no_hard_timer(self):
        g = PipelineGuard(RunReport(), {"errors": []}, soft_s=1, hard_s=1, t0=time.monotonic() - 10)
        with g.step("merge", optional=False, hard=False) as st:
            time.sleep(0.2)
        assert g.report.step("merge").status == "ok" and st._timer is None


class TestDigest:
    def test_ok_has_no_alert_prefix(self):
        prefix, text, html = render_run_digest({"health": {"status": "OK"}, "tier_a": 2, "tier_b": 3})
        assert prefix == "" and "OK" in text and "2 Tier A" in text

    def test_fail_alert_and_html_escaping(self):
        from nadia_ai.models import LeadRow

        leads = [LeadRow(tier="A", fecha_deteccion="2026-12-22", causante="<b>PEREZ</b>", localidad="Zaragoza", fuentes="BOE")]
        summary = {
            "health": {
                "status": "FAIL",
                "sources": [{"source": "rememori", "status": "FAIL", "message": "403 blocked"}],
                "run_messages": ["critical step 'merge' error"],
            },
            "errors": ["merge: x"],
        }
        prefix, text, html = render_run_digest(summary, leads)
        assert "FALLO" in prefix
        assert "rememori" in text and "critical step" in text
        assert "&lt;b&gt;PEREZ" in html and "<b>PEREZ" not in html
