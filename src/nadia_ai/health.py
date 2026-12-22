"""Source / run health grading: ``python -m nadia_ai.health``.

Reads the ``run_source_results`` / ``run_reports`` tables written by every pipeline
run and prints OK / WARN / FAIL per source over the last N runs, plus a run-level
verdict. Exit code: 0 = OK/WARN, 1 = FAIL (``--strict``: WARN also exits 2).

Rules per source (history oldest → newest, latest run is the one graded):

* latest run raised / timed out ........ WARN; FAIL after HEALTH_FAIL_CONSECUTIVE bad runs
* latest run returned 0 records:
    - source normally productive ....... WARN; FAIL after HEALTH_FAIL_CONSECUTIVE zero runs
    - never productive in the window ... WARN ("silent"), FAIL if it also logs HTTP/fetch
      failures for HEALTH_FAIL_CONSECUTIVE runs (e.g. Rememori 403)
* latest run < 20% of the usual volume . WARN (partial breakage)

A source listed in HEALTH_QUIET_SOURCES may legitimately return 0 (no WARN for zeros).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

from nadia_ai.run_report import CRITICAL_STEPS

_RANK = {"OK": 0, "WARN": 1, "FAIL": 2}


def worst(*statuses: str) -> str:
    return max(statuses or ("OK",), key=lambda s: _RANK.get(s, 0))


@dataclass
class SourceRun:
    records: int = 0
    status: str = "ok"  # ok | error | timeout | skipped
    error: str = ""
    fetch_failures: int = 0


@dataclass
class SourceHealth:
    source: str
    status: str
    message: str
    latest: int = 0
    baseline: float = 0.0
    runs: int = 0


@dataclass
class HealthResult:
    status: str = "OK"
    sources: list[SourceHealth] = field(default_factory=list)
    run_messages: list[str] = field(default_factory=list)
    run_status: str = "OK"
    runs_considered: int = 0
    latest_run_id: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["summary"] = self.summary()
        return d

    def summary(self) -> str:
        bad = [s for s in self.sources if s.status != "OK"]
        parts = [f"{s.status} {s.source}: {s.message}" for s in bad]
        parts += [f"RUN: {m}" for m in self.run_messages]
        return "; ".join(parts) if parts else "all sources healthy"


def _quiet_sources() -> set[str]:
    return {s.strip().lower() for s in os.getenv("HEALTH_QUIET_SOURCES", "").split(",") if s.strip()}


def _fail_consecutive() -> int:
    try:
        return max(1, int(os.getenv("HEALTH_FAIL_CONSECUTIVE", "3")))
    except ValueError:
        return 3


def _bad(r: SourceRun) -> bool:
    return r.status in ("error", "timeout", "skipped") or r.records == 0


def _trailing(history: list[SourceRun], pred) -> int:
    n = 0
    for r in reversed(history):
        if not pred(r):
            break
        n += 1
    return n


def evaluate_source(
    source: str,
    history: list[SourceRun],
    quiet: set[str] | None = None,
    fail_after: int | None = None,
    min_history: int = 3,
) -> SourceHealth:
    """Grade one source from its run history (oldest → newest)."""
    quiet = _quiet_sources() if quiet is None else quiet
    fail_after = _fail_consecutive() if fail_after is None else fail_after
    if not history:
        return SourceHealth(source, "WARN", "no data in the window", runs=0)
    latest, prior = history[-1], history[:-1]
    productive_prior = [r.records for r in prior if r.status == "ok" and r.records > 0]
    productive = bool(prior) and len(productive_prior) / len(prior) >= 0.5
    baseline = float(statistics.median(productive_prior)) if productive_prior else 0.0
    n = len(history)

    def sh(status: str, msg: str) -> SourceHealth:
        return SourceHealth(source, status, msg, latest.records, baseline, n)

    if latest.status in ("error", "timeout", "skipped"):
        streak = _trailing(history, lambda r: r.status in ("error", "timeout", "skipped"))
        what = {"error": "raised", "timeout": "timed out", "skipped": "was skipped (budget)"}[latest.status]
        msg = f"{what}: {latest.error or 'no detail'} ({streak} run{'s' if streak != 1 else ''} in a row)"
        return sh("FAIL" if streak >= fail_after else "WARN", msg)

    if latest.records == 0:
        if source.lower() in quiet:
            return sh("OK", "0 records (listed as quiet source)")
        streak = _trailing(history, lambda r: r.records == 0)
        if productive:
            msg = f"0 results from a normally productive source (usually ~{baseline:.0f}); {streak} zero run(s) in a row"
            return sh("FAIL" if streak >= fail_after else "WARN", msg)
        fetch_streak = _trailing(history, lambda r: r.records == 0 and r.fetch_failures > 0)
        if fetch_streak >= fail_after:
            return sh("FAIL", f"never produced records and logs fetch failures (HTTP/timeouts) for {fetch_streak} runs — blocked?")
        if latest.fetch_failures > 0:
            return sh("WARN", f"0 records with {latest.fetch_failures} fetch failure(s) logged — possibly blocked (403/timeouts)")
        if n >= min_history and not productive_prior:
            return sh("WARN", f"silent: no records in the last {n} runs — verify the source still works")
        return sh("OK", f"0 records (insufficient history: {n} run{'s' if n != 1 else ''})")

    if baseline >= 10 and latest.records < 0.2 * baseline:
        return sh("WARN", f"volume drop: {latest.records} vs usual ~{baseline:.0f}")
    return sh("OK", f"{latest.records} records" + (f" (usual ~{baseline:.0f})" if baseline else ""))


def evaluate_run(report: dict | None, stale_hours: int = 6) -> tuple[str, list[str]]:
    """Run-level checks on the latest report dict."""
    if not report:
        return "WARN", ["no run reports found"]
    status, msgs = "OK", []
    steps = report.get("steps", [])
    for s in steps:
        if s.get("name") in CRITICAL_STEPS and s.get("status") in ("error", "timeout"):
            status = worst(status, "FAIL")
            msgs.append(f"critical step '{s['name']}' {s['status']}: {s.get('error', '')}")
    other = [s["name"] for s in steps if s.get("status") in ("error", "timeout")
             and s.get("name") not in CRITICAL_STEPS]
    if other:
        status = worst(status, "WARN")
        msgs.append("non-critical steps failed: " + ", ".join(other))
    skipped = [s["name"] for s in steps if s.get("status") == "skipped"]
    if skipped:
        status = worst(status, "WARN")
        msgs.append("steps skipped (time budget): " + ", ".join(skipped))
    sources = report.get("sources", {})
    if sources and all(v.get("records", 0) == 0 for v in sources.values()):
        status = worst(status, "FAIL")
        msgs.append("every scraper returned 0 records")
    if report.get("status") == "running":
        try:
            started = datetime.fromisoformat(report["started_at"])
            if datetime.now(UTC) - started > timedelta(hours=stale_hours):
                status = worst(status, "FAIL")
                msgs.append("latest run never completed (killed / timed out?)")
        except (KeyError, ValueError):
            pass
    return status, msgs


def load_history(conn: sqlite3.Connection, runs: int = 7) -> tuple[dict[str, list[SourceRun]], dict | None, list[str]]:
    """Return ({source: [SourceRun oldest→newest]}, latest report dict, run_ids oldest→newest)."""
    try:
        run_rows = conn.execute(
            "SELECT run_id, report_json FROM run_reports ORDER BY started_at DESC LIMIT ?", (runs,)
        ).fetchall()
    except sqlite3.Error:
        return {}, None, []
    run_ids = [r[0] for r in run_rows][::-1]
    latest = None
    if run_rows:
        try:
            latest = json.loads(run_rows[0][1] or "{}") or None
        except ValueError:
            latest = None
    history: dict[str, list[SourceRun]] = {}
    for rid in run_ids:
        for row in conn.execute(
            "SELECT source, records, status, error, fetch_failures FROM run_source_results WHERE run_id = ?",
            (rid,),
        ):
            history.setdefault(row[0], []).append(SourceRun(row[1], row[2], row[3] or "", row[4] or 0))
    return history, latest, run_ids


def evaluate(conn: sqlite3.Connection, runs: int = 7) -> HealthResult:
    history, latest, run_ids = load_history(conn, runs)
    res = HealthResult(runs_considered=len(run_ids), latest_run_id=run_ids[-1] if run_ids else "")
    quiet, fail_after = _quiet_sources(), _fail_consecutive()
    for source in sorted(history):
        res.sources.append(evaluate_source(source, history[source], quiet, fail_after))
    res.run_status, res.run_messages = evaluate_run(latest)
    res.status = worst(res.run_status, *(s.status for s in res.sources))
    return res


def attach_health(conn, report, summary: dict, runs: int = 7) -> dict:
    """Persist the (provisional) report, grade it against history, and attach the verdict
    to ``report.health`` and ``summary['health']`` (consumed by the digest email).
    Never raises; no-ops on a non-SQLite connection."""
    if not isinstance(conn, sqlite3.Connection):
        return {}
    try:
        report.persist(conn)
        verdict = evaluate(conn, runs).to_dict()
        report.health = verdict
        summary["health"] = verdict
        report.persist(conn)
        return verdict
    except Exception as e:  # health must never break the run
        import logging

        logging.getLogger("nadia_ai.health").error("Health evaluation failed: %s", e)
        return {}


# ── CLI ───────────────────────────────────────────────────────────────────────

_COLORS = {"OK": "\033[32m", "WARN": "\033[33m", "FAIL": "\033[31m"}


def render(res: HealthResult, color: bool = False) -> str:
    def tag(s: str) -> str:
        t = f"{s:<4}"
        return f"{_COLORS[s]}{t}\033[0m" if color else t

    lines = [f"NadiaAI health — last {res.runs_considered} run(s); latest: {res.latest_run_id or 'n/a'}", ""]
    width = max([len(s.source) for s in res.sources] + [8])
    for s in res.sources:
        lines.append(f"  {tag(s.status)}  {s.source:<{width}}  {s.message}")
    if not res.sources:
        lines.append("  (no per-source history yet — run the pipeline first)")
    lines.append("")
    lines.append(f"  {tag(res.run_status)}  {'run':<{width}}  " + ("; ".join(res.run_messages) or "latest run clean"))
    lines.append("")
    lines.append(f"OVERALL: {tag(res.status).strip()}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m nadia_ai.health", description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=int(os.getenv("HEALTH_RUNS", "7")), help="runs to look back (default 7)")
    ap.add_argument("--db", default=None, help="SQLite path (default: NADIA_DB_PATH)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--strict", action="store_true", help="exit 2 on WARN (1 on FAIL)")
    args = ap.parse_args(argv)

    from pathlib import Path

    from nadia_ai.config import DB_PATH

    path = Path(args.db) if args.db else DB_PATH
    if not path.exists():
        print(f"FAIL: database {path} not found", file=sys.stderr)
        return 1
    conn = sqlite3.connect(str(path))
    try:
        res = evaluate(conn, args.runs)
    finally:
        conn.close()
    print(json.dumps(res.to_dict(), indent=2, ensure_ascii=False) if args.json else render(res, sys.stdout.isatty()))
    if res.status == "FAIL":
        return 1
    if res.status == "WARN" and args.strict:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
