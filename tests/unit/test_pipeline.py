"""Tests for the pipeline orchestrator."""

import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from nadia_ai.run import run_pipeline


def _scraper_targets() -> list[str]:
    """Every ``scrape_*`` function of every scraper module (new scrapers are picked up)."""
    import importlib
    import pkgutil

    import nadia_ai.scrapers as pkg

    targets = []
    for mod in pkgutil.iter_modules(pkg.__path__):
        m = importlib.import_module(f"nadia_ai.scrapers.{mod.name}")
        targets += [
            f"nadia_ai.scrapers.{mod.name}.{n}"
            for n in dir(m)
            if n.startswith("scrape_") and getattr(getattr(m, n), "__module__", "") == m.__name__
        ]
    return targets


@pytest.fixture(autouse=True)
def _no_network_scrapers():
    """Keep these tests hermetic: every scraper returns [] unless a test overrides it."""
    patches = [patch(t, return_value=[]) for t in _scraper_targets()]
    for p in patches:
        p.start()
    yield
    for p in patches:
        p.stop()


class TestRunPipeline:
    @patch("nadia_ai.run.get_connection")
    @patch("nadia_ai.run.init_db")
    @patch("nadia_ai.run.purge_expired_persons", return_value=0)
    def test_pipeline_runs_with_all_scrapers_failing(self, mock_purge, mock_init, mock_conn):
        """Pipeline should complete even if all scrapers fail."""
        mock_conn.return_value = MagicMock()

        with (
            patch(
                "nadia_ai.scrapers.tablon.scrape_tablon",
                side_effect=Exception("Tablón down"),
            ),
            patch(
                "nadia_ai.scrapers.boa.scrape_boa",
                side_effect=Exception("BOA down"),
            ),
            patch(
                "nadia_ai.scrapers.bop.scrape_bop",
                side_effect=Exception("BOP down"),
            ),
            patch(
                "nadia_ai.scrapers.boe.scrape_boe",
                side_effect=Exception("BOE down"),
            ),
            patch(
                "nadia_ai.scrapers.borme.scrape_borme",
                side_effect=Exception("BORME down"),
            ),
            patch("nadia_ai.delivery.compute_todays_leads", return_value=[]),
            patch("nadia_ai.delivery.deliver"),
        ):
            summary = run_pipeline()

        assert summary["tablon_new"] == 0
        assert summary["boa_new"] == 0
        assert summary["bop_new"] == 0
        assert summary["boe_new"] == 0
        assert summary["borme_new"] == 0
        assert len(summary["errors"]) >= 5
        assert "elapsed_seconds" in summary

    @patch("nadia_ai.run.get_connection")
    @patch("nadia_ai.run.init_db")
    @patch("nadia_ai.run.purge_expired_persons", return_value=3)
    def test_pipeline_runs_with_no_leads(self, mock_purge, mock_init, mock_conn):
        """Pipeline runs normally with zero leads."""
        mock_conn.return_value = MagicMock()

        patches = [
            patch("nadia_ai.scrapers.tablon.scrape_tablon", return_value=[]),
            patch("nadia_ai.scrapers.boa.scrape_boa", return_value=[]),
            patch("nadia_ai.scrapers.bop.scrape_bop", return_value=[]),
            patch("nadia_ai.scrapers.boe.scrape_boe", return_value=[]),
            patch("nadia_ai.scrapers.borme.scrape_borme", return_value=[]),
            patch("nadia_ai.scrapers.esquelas.scrape_esquelas", return_value=[]),
            patch("nadia_ai.scrapers.defunciones.scrape_defunciones", return_value=[]),
            patch("nadia_ai.scrapers.iesquelas.scrape_iesquelas", return_value=[]),
            patch("nadia_ai.scrapers.cee.scrape_cee", return_value=[]),
            patch("nadia_ai.scrapers.traspasos.scrape_traspasos", return_value=[]),
            patch("nadia_ai.scrapers.ite.scrape_ite", return_value=[]),
            patch("nadia_ai.scrapers.subastas.scrape_subastas_leads", return_value=[]),
            patch("nadia_ai.merge.recompute_all_deadlines", return_value=0),
            patch("nadia_ai.catastro.enrich_and_persist", return_value=0),
            patch("nadia_ai.merge.merge_leads", return_value={"created": 0, "merged": 0, "skipped": 0}),
            patch("nadia_ai.utils.extraction.run_heir_extraction", return_value=0),
            patch("nadia_ai.enrichment.init_enrichment_schema"),
            patch("nadia_ai.enrichment.fetch_subastas"),
            patch("nadia_ai.enrichment.fetch_obras"),
            patch("nadia_ai.enrichment.enrich_leads_from_subastas", return_value=0),
            patch("nadia_ai.enrichment.enrich_leads_from_obras", return_value=0),
            patch("nadia_ai.delivery.compute_todays_leads", return_value=[]),
            patch("nadia_ai.delivery.deliver"),
        ]

        for p in patches:
            p.start()
        try:
            summary = run_pipeline()
        finally:
            for p in patches:
                p.stop()

        assert summary["purged_persons"] == 3
        assert summary["leads_today"] == 0
        assert summary["errors"] == []


class TestDeliver:
    @patch("nadia_ai.delivery.GOOGLE_SERVICE_ACCOUNT_JSON", "")
    @patch("nadia_ai.delivery.LEADS_SHEET_ID", "")
    @patch("nadia_ai.delivery.MAMA_EMAIL", "")
    @patch("nadia_ai.delivery.SMTP_USER", "")
    @patch("nadia_ai.delivery.SMTP_PASSWORD", "")
    def test_deliver_with_no_config(self):
        """Deliver should not crash when nothing is configured."""
        from nadia_ai.delivery import deliver

        summary = {"errors": []}
        deliver([], summary)
        # No crash, just warnings in logs

    def test_deliver_writes_csv_snapshot_no_external_services(self):
        """Delivery is now the self-hosted dashboard. deliver() must only write a
        local CSV snapshot and never touch Sheets/email or record their errors."""
        from nadia_ai.delivery import deliver
        from nadia_ai.models import LeadRow

        leads = [
            LeadRow(
                fecha_deteccion="2026-04-28",
                fuentes="Tablón",
                referencia_catastral="RC001",
            )
        ]
        summary = {"errors": []}

        with (
            patch("nadia_ai.delivery.write_csv_fallback") as mock_csv,
            patch("nadia_ai.delivery.write_to_sheets") as mock_sheets,
            patch("nadia_ai.delivery.send_email") as mock_email,
        ):
            mock_csv.return_value = "leads_2026-04-28.csv"
            deliver(leads, summary)

        mock_csv.assert_called_once()
        mock_sheets.assert_not_called()
        mock_email.assert_not_called()
        assert summary["errors"] == []


class TestRunReportIntegration:
    """Full run against a real SQLite file: report + health + isolation, no network."""

    def _patches(self, tmp_path, scrapers=None):
        from nadia_ai.db import get_connection as real_get_connection

        db = tmp_path / "t.db"
        xlsx = tmp_path / "worklist.xlsx"
        xlsx.write_bytes(b"x")
        pats = [
            patch("nadia_ai.run.get_connection", side_effect=lambda: real_get_connection(db)),
            patch("nadia_ai.enrichment.fetch_subastas"),
            patch("nadia_ai.enrichment.fetch_obras"),
            patch("nadia_ai.export_for_enrichment.run_export"),
            patch("nadia_ai.delivery.deliver"),
            patch("tools.export_call_list.build", return_value=str(xlsx)),
            patch("nadia_ai.scrapers.fsbo.scrape_fsbo", return_value=[]),
            patch("tools.fsbo_export.build", return_value="fsbo.xlsx"),
            patch("tools.generate_outreach.build", return_value="outreach.xlsx"),
            patch("tools.metrics_snapshot.append_snapshot"),
            patch("tools.metrics_snapshot.render_doc"),
            patch("nadia_ai.catastro.resolve_lead_addresses", return_value=0),
            patch("nadia_ai.utils.extraction.run_heir_extraction", return_value=0),
            patch("nadia_ai.enrich_contact.resolve_office_phones", return_value=0),
        ]
        for k, v in (scrapers or {}).items():
            pats.append(patch(f"nadia_ai.scrapers.{k}.scrape_{k}", **v))
        return db, pats

    def test_report_health_and_isolation(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("EMAIL_DRY_RUN", "1")
        monkeypatch.setenv("EMAIL_PREVIEW_DIR", str(tmp_path / "preview"))
        monkeypatch.setenv("RUN_REPORT_DIR", str(tmp_path / "logs"))
        monkeypatch.setattr("nadia_ai.delivery.SMTP_USER", "u")
        monkeypatch.setattr("nadia_ai.delivery.SMTP_PASSWORD", "p")
        monkeypatch.setattr("nadia_ai.delivery.MAMA_EMAIL", "n@example.com")
        db, pats = self._patches(
            tmp_path,
            {"esquelas": {"return_value": []}, "boe": {"side_effect": RuntimeError("BOE down")}},
        )
        for p in pats:
            p.start()
        try:
            summary = run_pipeline()
        finally:
            for p in pats:
                p.stop()

        assert "boe: BOE down" in summary["errors"]  # one scraper down does not abort the run
        assert summary["leads_today"] == 0 and summary["worklist_emailed"] is True
        assert summary["health"]["status"] == "FAIL"  # every scraper returned 0 / boe raised
        report = json.loads((tmp_path / "logs" / "run_report_latest.json").read_text(encoding="utf-8"))
        assert report["status"] == "complete"
        assert report["sources"]["boe"]["status"] == "error"
        assert report["sources"]["tablon"]["status"] == "ok"
        assert {s["name"] for s in report["steps"]} >= {"merge", "delivery", "call_list", "worklist_email"}
        assert summary["health"]["status"] == report["health"]["status"]
        # the email went to the dry-run preview, with the run-health block
        previews = list((tmp_path / "preview").glob("*.html"))
        assert previews and "Estado del sistema" in previews[0].read_text(encoding="utf-8")
        conn = sqlite3.connect(str(db))
        assert conn.execute("SELECT COUNT(*) FROM run_reports").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM run_source_results").fetchone()[0] == len(report["sources"]) >= 13
        conn.close()

    def test_budget_spent_still_delivers_email(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("EMAIL_DRY_RUN", "1")
        monkeypatch.setenv("EMAIL_PREVIEW_DIR", str(tmp_path / "preview"))
        monkeypatch.setenv("RUN_REPORT_DIR", str(tmp_path / "logs"))
        monkeypatch.setenv("PIPELINE_SOFT_BUDGET_SECONDS", "1")
        monkeypatch.setenv("PIPELINE_HARD_BUDGET_SECONDS", "1")
        monkeypatch.setenv("SCRAPE_PHASE_BUDGET_SECONDS", "1")
        monkeypatch.setattr("nadia_ai.delivery.SMTP_USER", "u")
        monkeypatch.setattr("nadia_ai.delivery.SMTP_PASSWORD", "p")
        monkeypatch.setattr("nadia_ai.delivery.MAMA_EMAIL", "n@example.com")
        import time

        db, pats = self._patches(tmp_path, {"boa": {"side_effect": lambda **k: time.sleep(30)}})
        for p in pats:
            p.start()
        try:
            t = time.monotonic()
            summary = run_pipeline()
        finally:
            for p in pats:
                p.stop()
        assert time.monotonic() - t < 25
        assert summary["worklist_emailed"] is True
        assert any(e.startswith("boa: ") for e in summary["errors"])
        report = json.loads((tmp_path / "logs" / "run_report_latest.json").read_text(encoding="utf-8"))
        assert report["sources"]["boa"]["status"] == "timeout"
        assert summary["health"]["status"] in ("WARN", "FAIL")
