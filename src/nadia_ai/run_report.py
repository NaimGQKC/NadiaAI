"""Per-run report: what each step did, how long it took, and whether sources are healthy.

Silent source breakage (a scraper that quietly returns 0 because the site now
answers 403) is the main production risk of a daily scraping pipeline. Every run
therefore records, in the ``run_reports`` / ``run_source_results`` tables and in a
JSON artifact (``logs/run_report_<stamp>.json`` + ``logs/run_report_latest.json``):

* per step: status, duration, rows in/out, error, extra stats
* per scraper: records, duration, status, fetch failures / warnings
* new leads by tier and by source, backfill coverage deltas
  (street / DNI / phone / heirs / postal), LLM call count + cost estimate,
  fetch failures and retries

``nadia_ai.health`` reads these tables to grade each source over the last N runs.

No personal data is written here (counts and error strings only) — the JSON is
uploaded as a CI artifact.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import threading
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("nadia_ai.run_report")

RUN_REPORTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS run_reports (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',   -- running | complete
    health TEXT DEFAULT '',                   -- OK | WARN | FAIL
    elapsed_s REAL,
    error_count INTEGER DEFAULT 0,
    new_leads INTEGER DEFAULT 0,
    report_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS run_source_results (
    run_id TEXT NOT NULL,
    source TEXT NOT NULL,
    records INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',        -- ok | error | timeout | skipped
    duration_s REAL DEFAULT 0,
    error TEXT DEFAULT '',
    fetch_failures INTEGER DEFAULT 0,
    warnings INTEGER DEFAULT 0,
    PRIMARY KEY (run_id, source)
);
CREATE INDEX IF NOT EXISTS idx_run_reports_started ON run_reports(started_at);
"""

# Steps whose failure means the worklist is wrong/missing (health FAIL).
CRITICAL_STEPS = ("merge", "delivery", "call_list", "worklist_email")


# ── LLM + fetch counters (thread-safe, process-wide) ──────────────────────────


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


class _Counters:
    """Process-wide counters fed by the LLM / fetch call sites."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.llm: dict[str, dict] = {}
            self.fetch_failures: Counter = Counter()
            self.fetch_retries: Counter = Counter()

    def llm_call(self, provider: str, ok: bool, prompt_tokens: int, completion_tokens: int) -> None:
        with self._lock:
            d = self.llm.setdefault(
                provider, {"calls": 0, "failed": 0, "prompt_tokens": 0, "completion_tokens": 0}
            )
            d["calls"] += 1
            d["failed"] += 0 if ok else 1
            d["prompt_tokens"] += max(0, int(prompt_tokens or 0))
            d["completion_tokens"] += max(0, int(completion_tokens or 0))

    def snapshot(self) -> dict:
        with self._lock:
            llm = {k: dict(v) for k, v in self.llm.items()}
            ff, fr = dict(self.fetch_failures), dict(self.fetch_retries)
        in_rate = _env_float("LLM_COST_PER_MTOK_IN", 0.27)  # USD / 1M input tokens
        out_rate = _env_float("LLM_COST_PER_MTOK_OUT", 1.10)  # USD / 1M output tokens
        per_search = _env_float("LLM_COST_PER_SEARCH", 0.005)  # USD / search call
        cost = 0.0
        for provider, d in llm.items():
            if provider == "perplexity":
                d["cost_usd"] = round(d["calls"] * per_search, 4)
            else:
                d["cost_usd"] = round(
                    d["prompt_tokens"] / 1e6 * in_rate + d["completion_tokens"] / 1e6 * out_rate, 4
                )
            cost += d["cost_usd"]
        return {
            "llm_calls": sum(d["calls"] for d in llm.values()),
            "llm_failed": sum(d["failed"] for d in llm.values()),
            "llm_cost_usd_estimate": round(cost, 4),
            "llm_by_provider": llm,
            "fetch_failures": ff,
            "fetch_retries": fr,
        }


COUNTERS = _Counters()


def record_llm_call(
    provider: str, ok: bool = True, prompt_tokens: int = 0, completion_tokens: int = 0
) -> None:
    """Called by every LLM call site. Never raises."""
    with contextlib.suppress(Exception):  # telemetry must never break a run
        COUNTERS.llm_call(provider, ok, prompt_tokens, completion_tokens)


def record_fetch(source: str, failed: bool = False, retried: bool = False) -> None:
    """Record a document-fetch failure and/or retry against a source label."""
    with contextlib.suppress(Exception), COUNTERS._lock:
        if failed:
            COUNTERS.fetch_failures[source] += 1
        if retried:
            COUNTERS.fetch_retries[source] += 1


# ── Scraper log capture (detects 403/timeouts even when the scraper returns []) ──


class ScraperLogCounter(logging.Handler):
    """Counts WARNING+ log lines emitted by ``nadia_ai.scrapers.<key>`` loggers.

    Scrapers swallow HTTP errors and return ``[]``; the only trace of a 403 is a
    log line. Counting them per source turns that into a health signal. Messages
    matching HTTP/timeout patterns count as *fetch failures*.
    """

    _FETCH_MARKERS = ("403", "401", "429", "500", "502", "503", "504", "timed out", "timeout",
                      "connection", "max retries", "ssl", "forbidden", "blocked")

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._lock = threading.Lock()
        self.warnings: Counter = Counter()
        self.fetch_failures: Counter = Counter()
        self.first_message: dict[str, str] = {}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            name = record.name
            prefix = "nadia_ai.scrapers."
            if not name.startswith(prefix):
                return
            key = name[len(prefix):].split(".")[0]
            msg = record.getMessage()
            with self._lock:
                self.warnings[key] += 1
                self.first_message.setdefault(key, msg[:200])
                low = msg.lower()
                if any(m in low for m in self._FETCH_MARKERS):
                    self.fetch_failures[key] += 1
        except Exception:  # pragma: no cover
            pass

    def attach(self) -> ScraperLogCounter:
        logging.getLogger("nadia_ai.scrapers").addHandler(self)
        return self

    def detach(self) -> None:
        logging.getLogger("nadia_ai.scrapers").removeHandler(self)


# ── Report model ──────────────────────────────────────────────────────────────


@dataclass
class StepRecord:
    name: str
    status: str = "ok"  # ok | error | skipped | timeout
    duration_s: float = 0.0
    rows_in: int | None = None
    rows_out: int | None = None
    error: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class SourceResult:
    source: str
    records: int = 0
    status: str = "ok"  # ok | error | timeout | skipped
    duration_s: float = 0.0
    error: str = ""
    fetch_failures: int = 0
    warnings: int = 0


def coverage_snapshot(conn) -> dict:
    """Counts of leads that have each backfilled attribute (before/after = backfill delta)."""
    exprs = {
        "street": ("direccion", "COALESCE(direccion,'') GLOB '*[0-9]*'"),
        "dni": ("nif", "COALESCE(nif,'') != ''"),
        "phone": ("contact_phone", "COALESCE(contact_phone,'') != ''"),
        "heirs": ("heir_names_json", "COALESCE(heir_names_json,'[]') NOT IN ('', '[]')"),
        "postal": ("codigo_postal", "COALESCE(codigo_postal,'') != ''"),
    }
    out = {"leads_total": 0, **{k: 0 for k in exprs}}
    if not isinstance(conn, sqlite3.Connection):
        return out
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(leads)")}
        if not cols:  # fresh DB: leads table not created yet
            return out
        out["leads_total"] = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        for key, (col, where) in exprs.items():
            if col in cols:
                out[key] = conn.execute(f"SELECT COUNT(*) FROM leads WHERE {where}").fetchone()[0]
    except sqlite3.Error as e:
        logger.warning("coverage snapshot failed: %s", e)
    return out


def new_leads_since(conn, since: datetime) -> dict:
    """New leads created since ``since`` (UTC), by tier and by source label."""
    res = {"total": 0, "by_tier": {}, "by_source": {}}
    if not isinstance(conn, sqlite3.Connection):
        return res
    stamp = since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")  # matches datetime('now')
    try:
        rows = conn.execute(
            "SELECT tier, sources FROM leads WHERE first_seen_at >= ?", (stamp,)
        ).fetchall()
    except sqlite3.Error as e:
        logger.warning("new-leads query failed: %s", e)
        return res
    tiers: Counter = Counter()
    srcs: Counter = Counter()
    for row in rows:
        tiers[row[0] or "?"] += 1
        try:
            labels = json.loads(row[1] or "[]")
        except (TypeError, ValueError):
            labels = []
        for label in labels or ["?"]:
            srcs[label] += 1
    res.update(total=len(rows), by_tier=dict(sorted(tiers.items())), by_source=dict(srcs.most_common()))
    return res


class RunReport:
    """Collects everything about one pipeline run. All methods are exception-safe."""

    def __init__(self, run_id: str | None = None, started_at: datetime | None = None) -> None:
        self.started_at = started_at or datetime.now(UTC)
        self.run_id = run_id or f"{self.started_at.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
        self.steps: list[StepRecord] = []
        self.sources: dict[str, SourceResult] = {}
        self.coverage_before: dict = {}
        self.coverage_after: dict = {}
        self.new_leads: dict = {"total": 0, "by_tier": {}, "by_source": {}}
        self.health: dict = {}
        self.config: dict = {}
        self.finished_at: datetime | None = None
        self.elapsed_s: float = 0.0
        self.error_count: int = 0
        self.status = "running"

    # -- recording -------------------------------------------------------
    def add_step(self, rec: StepRecord) -> StepRecord:
        self.steps.append(rec)
        return rec

    def add_source(self, res: SourceResult) -> None:
        self.sources[res.source] = res

    def step(self, name: str) -> StepRecord | None:
        for s in reversed(self.steps):
            if s.name == name:
                return s
        return None

    def failed_steps(self) -> list[StepRecord]:
        return [s for s in self.steps if s.status in ("error", "timeout")]

    def skipped_steps(self) -> list[StepRecord]:
        return [s for s in self.steps if s.status == "skipped"]

    # -- snapshots -------------------------------------------------------
    def snapshot_before(self, conn) -> None:
        self.coverage_before = coverage_snapshot(conn)

    def backfill_stats(self) -> dict:
        b, a = self.coverage_before, self.coverage_after
        keys = ("street", "dni", "phone", "heirs", "postal")
        return {k: max(0, int(a.get(k, 0)) - int(b.get(k, 0))) for k in keys} if a and b else {}

    def finalize(self, conn, summary: dict | None = None, elapsed_s: float | None = None) -> None:
        self.finished_at = datetime.now(UTC)
        self.elapsed_s = round(
            elapsed_s if elapsed_s is not None else (self.finished_at - self.started_at).total_seconds(), 2
        )
        self.coverage_after = coverage_snapshot(conn)
        self.new_leads = new_leads_since(conn, self.started_at)
        self.error_count = len((summary or {}).get("errors", [])) or len(self.failed_steps())
        self.status = "complete"

    # -- serialisation ---------------------------------------------------
    def to_dict(self) -> dict:
        snap = COUNTERS.snapshot()
        return {
            "run_id": self.run_id,
            "status": self.status,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "elapsed_s": self.elapsed_s,
            "error_count": self.error_count,
            "health": self.health,
            "config": self.config,
            "steps": [asdict(s) for s in self.steps],
            "sources": {k: asdict(v) for k, v in self.sources.items()},
            "new_leads": self.new_leads,
            "backfill": self.backfill_stats(),
            "coverage_before": self.coverage_before,
            "coverage_after": self.coverage_after,
            "llm": {
                "calls": snap["llm_calls"],
                "failed": snap["llm_failed"],
                "cost_usd_estimate": snap["llm_cost_usd_estimate"],
                "by_provider": snap["llm_by_provider"],
            },
            "fetch": {"failures": snap["fetch_failures"], "retries": snap["fetch_retries"]},
        }

    def persist(self, conn) -> bool:
        """Upsert this run into run_reports / run_source_results. Never raises."""
        if not isinstance(conn, sqlite3.Connection):
            return False
        try:
            conn.executescript(RUN_REPORTS_SCHEMA_SQL)
            d = self.to_dict()
            conn.execute(
                """INSERT OR REPLACE INTO run_reports
                   (run_id, started_at, finished_at, status, health, elapsed_s, error_count,
                    new_leads, report_json) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    self.run_id,
                    d["started_at"],
                    d["finished_at"],
                    self.status,
                    (self.health or {}).get("status", ""),
                    self.elapsed_s,
                    self.error_count,
                    self.new_leads.get("total", 0),
                    json.dumps(d, ensure_ascii=False, default=str),
                ),
            )
            for s in self.sources.values():
                conn.execute(
                    """INSERT OR REPLACE INTO run_source_results
                       (run_id, source, records, status, duration_s, error, fetch_failures, warnings)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (self.run_id, s.source, s.records, s.status, s.duration_s, s.error[:300],
                     s.fetch_failures, s.warnings),
                )
            conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error("Could not persist run report: %s", e)
            return False

    def write_json(self, directory: str | Path | None = None) -> Path | None:
        """Write logs/run_report_<stamp>.json and logs/run_report_latest.json."""
        try:
            out = Path(directory or os.getenv("RUN_REPORT_DIR", "logs"))
            out.mkdir(parents=True, exist_ok=True)
            text = json.dumps(self.to_dict(), indent=2, ensure_ascii=False, default=str)
            stamped = out / f"run_report_{self.started_at.strftime('%Y-%m-%d_%H%M%S')}.json"
            stamped.write_text(text, encoding="utf-8")
            (out / "run_report_latest.json").write_text(text, encoding="utf-8")
            return stamped
        except OSError as e:
            logger.error("Could not write run report JSON: %s", e)
            return None
