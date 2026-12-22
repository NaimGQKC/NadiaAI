"""Source/run health grading and the `python -m nadia_ai.health` CLI — synthetic history."""

import json
import sqlite3

from nadia_ai import health
from nadia_ai.health import (
    SourceRun,
    attach_health,
    evaluate,
    evaluate_run,
    evaluate_source,
)
from nadia_ai.run_report import RunReport, SourceResult, StepRecord


def ok(n):
    return SourceRun(records=n)


ZERO = SourceRun(records=0)
ERR = SourceRun(records=0, status="error", error="RuntimeError: down")


def grade(history, **kw):
    kw.setdefault("quiet", set())
    kw.setdefault("fail_after", 3)
    return evaluate_source("src", history, **kw)


class TestEvaluateSource:
    def test_healthy(self):
        r = grade([ok(100), ok(120), ok(110)])
        assert r.status == "OK" and r.baseline == 110

    def test_zero_from_productive_source_warns_then_fails(self):
        assert grade([ok(100), ok(90), ok(110), ZERO]).status == "WARN"
        assert grade([ok(100), ok(90), ok(110), ZERO, ZERO]).status == "WARN"
        r = grade([ok(100), ok(90), ZERO, ZERO, ZERO])
        assert r.status == "FAIL" and "normally productive" in r.message

    def test_error_warns_then_fails_after_consecutive(self):
        assert grade([ok(10), ok(10), ERR]).status == "WARN"
        assert grade([ok(10), ERR, ERR, ERR]).status == "FAIL"

    def test_timeout_and_skipped_are_bad(self):
        assert grade([ok(5), SourceRun(0, "timeout", "t")]).status == "WARN"
        r = grade([SourceRun(0, "skipped")] * 3)
        assert r.status == "FAIL" and "skipped" in r.message

    def test_never_productive_with_fetch_failures_fails_rememori_403(self):
        h = [SourceRun(0, "ok", "", 4)] * 3
        r = grade(h)
        assert r.status == "FAIL" and "blocked" in r.message

    def test_single_run_zero_with_403_warns(self):
        assert grade([SourceRun(0, "ok", "", 2)]).status == "WARN"

    def test_silent_never_productive_warns_after_enough_history(self):
        assert grade([ZERO, ZERO, ZERO]).status == "WARN"
        assert grade([ZERO]).status == "OK"  # not enough history to judge

    def test_quiet_source_may_be_zero(self):
        assert grade([ZERO, ZERO, ZERO], quiet={"src"}).status == "OK"

    def test_volume_drop_warns(self):
        r = grade([ok(100), ok(100), ok(100), ok(5)])
        assert r.status == "WARN" and "volume drop" in r.message

    def test_small_baseline_does_not_trigger_drop(self):
        assert grade([ok(4), ok(4), ok(1)]).status == "OK"

    def test_no_history(self):
        assert grade([]).status == "WARN"


class TestEvaluateRun:
    def _report(self, **kw):
        base = {"status": "complete", "steps": [], "sources": {"a": {"records": 5}}}
        base.update(kw)
        return base

    def test_clean(self):
        assert evaluate_run(self._report()) == ("OK", [])

    def test_critical_step_failure_is_fail(self):
        st, msgs = evaluate_run(self._report(steps=[{"name": "merge", "status": "error", "error": "x"}]))
        assert st == "FAIL" and "merge" in msgs[0]

    def test_noncritical_failure_and_skips_warn(self):
        st, msgs = evaluate_run(self._report(steps=[
            {"name": "postal_codes", "status": "error"}, {"name": "outreach", "status": "skipped"}]))
        assert st == "WARN" and len(msgs) == 2

    def test_all_scrapers_zero_is_fail(self):
        st, _ = evaluate_run(self._report(sources={"a": {"records": 0}, "b": {"records": 0}}))
        assert st == "FAIL"

    def test_stale_running_report_is_fail(self):
        st, msgs = evaluate_run(self._report(status="running", started_at="2020-01-01T00:00:00+00:00"))
        assert st == "FAIL" and "never completed" in msgs[0]

    def test_no_report(self):
        assert evaluate_run(None)[0] == "WARN"


def _store_run(conn, n, sources, steps=()):
    rep = RunReport(run_id=f"run{n:03d}")
    rep.started_at = rep.started_at.replace(microsecond=0)
    from datetime import timedelta

    rep.started_at = rep.started_at - timedelta(days=100 - n)
    for name, (records, status, ff) in sources.items():
        rep.add_source(SourceResult(name, records, status, 1.0, "", ff))
    for s in steps:
        rep.add_step(s)
    rep.finalize(conn, {"errors": []})
    assert rep.persist(conn)
    return rep


class TestEndToEnd:
    def test_evaluate_from_db_flags_only_the_broken_source(self, db_conn):
        for n in range(1, 6):
            _store_run(db_conn, n, {"esquelas": (300, "ok", 0), "rememori": (0, "ok", 5)})
        res = evaluate(db_conn, runs=7)
        by = {s.source: s for s in res.sources}
        assert by["esquelas"].status == "OK"
        assert by["rememori"].status == "FAIL"
        assert res.status == "FAIL" and res.runs_considered == 5
        assert "rememori" in res.summary()

    def test_window_limits_runs(self, db_conn):
        for n in range(1, 11):
            _store_run(db_conn, n, {"x": (10, "ok", 0)})
        assert evaluate(db_conn, runs=4).runs_considered == 4

    def test_attach_health_sets_summary_and_persists(self, db_conn):
        _store_run(db_conn, 1, {"x": (10, "ok", 0), "y": (5, "ok", 0)})
        rep = _store_run(db_conn, 2, {"x": (0, "ok", 0), "y": (5, "ok", 0)})
        summary = {"errors": []}
        verdict = attach_health(db_conn, rep, summary)
        assert verdict["status"] == summary["health"]["status"] == "WARN"
        stored = db_conn.execute("SELECT health FROM run_reports WHERE run_id=?", (rep.run_id,)).fetchone()[0]
        assert stored == "WARN"

    def test_attach_health_noop_on_mock_connection(self):
        assert attach_health(object(), RunReport(), {}) == {}

    def test_critical_step_in_stored_report(self, db_conn):
        _store_run(db_conn, 1, {"x": (10, "ok", 0)}, steps=[StepRecord("merge", status="error", error="boom")])
        res = evaluate(db_conn)
        assert res.run_status == "FAIL" and res.status == "FAIL"

    def test_empty_db(self, db_conn):
        res = evaluate(db_conn)
        assert res.run_status == "WARN" and res.sources == []


class TestCli:
    def _db(self, tmp_path, rows):
        path = tmp_path / "h.db"
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        from nadia_ai.db import init_db
        from nadia_ai.merge import init_leads_schema

        init_db(conn)
        init_leads_schema(conn)
        for n, srcs in enumerate(rows, 1):
            _store_run(conn, n, srcs)
        conn.close()
        return path

    def test_exit_codes_and_output(self, tmp_path, capsys):
        good = self._db(tmp_path, [{"a": (5, "ok", 0)}] * 3)
        assert health.main(["--db", str(good)]) == 0
        out = capsys.readouterr().out
        assert "OVERALL: OK" in out and "a" in out

    def test_fail_exit_code_and_json(self, tmp_path, capsys):
        bad = self._db(tmp_path, [{"a": (5, "ok", 0), "b": (0, "ok", 3)}] * 3)
        assert health.main(["--db", str(bad), "--json"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["status"] == "FAIL"
        assert {s["source"]: s["status"] for s in data["sources"]}["b"] == "FAIL"

    def test_strict_makes_warn_exit_2(self, tmp_path):
        warn = self._db(tmp_path, [{"a": (50, "ok", 0), "b": (5, "ok", 0)}] * 2 + [{"a": (0, "ok", 0), "b": (5, "ok", 0)}])
        assert health.main(["--db", str(warn)]) == 0
        assert health.main(["--db", str(warn), "--strict"]) == 2

    def test_missing_db_fails(self, tmp_path):
        assert health.main(["--db", str(tmp_path / "nope.db")]) == 1
