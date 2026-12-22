"""Time-budget and failure-isolation primitives for the daily pipeline.

Goals (see docs/CONFIG.md):

* one scraper hanging / raising must never abort the run or stop the others
  (``run_scrapers`` — daemon threads, per-scraper timeout, phase budget);
* every *optional* step honours a soft budget (not started once spent) and a hard
  budget (interrupted if still running) so enrichment can never starve the
  worklist email (``PipelineGuard.step``);
* *critical* steps (merge, delivery, call-list, email) always run, but their
  failures are isolated and recorded instead of aborting the run.

The hard budget uses ``_thread.interrupt_main()``: the main thread gets a
``KeyboardInterrupt`` as soon as it next executes Python bytecode (a socket read
with no timeout delays it until the call returns — all pipeline HTTP calls carry
timeouts). The guard translates that into a recorded ``timeout`` and moves on.
"""

from __future__ import annotations

import logging
import os
import queue
import sqlite3
import threading
import time
from collections import deque
from datetime import UTC, datetime

from nadia_ai.run_report import (
    RunReport,
    ScraperLogCounter,
    SourceResult,
    StepRecord,
)

logger = logging.getLogger("nadia_ai.pipeline_guard")


def env_int(name: str, default: int) -> int:
    """Integer env var; blank / malformed values fall back to ``default``."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        logger.warning("Ignoring non-integer %s=%r (using %d)", name, raw, default)
        return default


# ── Scrapers: isolated, time-boxed ────────────────────────────────────────────


def run_scrapers(
    configs: dict[str, tuple[str, str, dict]],
    report: RunReport,
    summary: dict,
    max_workers: int = 5,
    per_scraper_timeout_s: float = 480,
    phase_budget_s: float = 720,
) -> list:
    """Run every scraper concurrently; return all records from the ones that finished.

    ``configs``: key -> (module path, function name, kwargs). Failures, timeouts
    and import errors are isolated per source and recorded in ``report`` /
    ``summary['errors']`` using the legacy ``"<key>: <error>"`` format.
    """
    counter = ScraperLogCounter().attach()
    t_phase = time.monotonic()
    done_q: queue.Queue = queue.Queue()
    pending: deque = deque()
    all_records: list = []

    for key, (mod_path, func_name, kwargs) in configs.items():
        try:
            module = __import__(mod_path, fromlist=[func_name])
            pending.append((key, getattr(module, func_name), kwargs))
        except Exception as e:
            logger.error("Failed to submit scraper %s: %s", key, e)
            summary["errors"].append(f"submit_{key}: {e}")
            report.add_source(SourceResult(key, 0, "error", 0.0, f"import: {e}"[:300]))
            summary[f"{key}_new"] = 0

    def _work(key: str, func, kwargs: dict) -> None:
        t = time.monotonic()
        try:
            recs = func(**kwargs)
            done_q.put((key, "ok", list(recs or []), time.monotonic() - t, "", ""))
        except BaseException as e:  # noqa: BLE001 - a scraper must never kill the run
            done_q.put((key, "error", [], time.monotonic() - t, f"{type(e).__name__}: {e}", str(e)))

    running: dict[str, float] = {}  # key -> start (monotonic)
    abandoned: set[str] = set()

    def _finish(key: str, status: str, recs: list, dur: float, err: str, msg: str | None = None) -> None:
        if status == "ok":
            all_records.extend(recs)
            summary[f"{key}_new"] = len(recs)
            logger.info("%s: %d new records", key.capitalize(), len(recs))
        else:
            summary[f"{key}_new"] = 0
            summary["errors"].append(f"{key}: {err if msg is None else msg}")  # legacy format
            logger.error("%s scraper %s: %s", key.capitalize(), status, err)
        report.add_source(SourceResult(key, len(recs), status, round(dur, 2), err[:300]))

    try:
        while pending or running:
            now = time.monotonic()
            phase_over = now - t_phase > phase_budget_s
            if phase_over and pending:
                while pending:
                    key = pending.popleft()[0]
                    _finish(key, "skipped", [], 0.0, "scrape phase budget spent before start")
            while pending and len(running) < max_workers:
                key, func, kwargs = pending.popleft()
                running[key] = time.monotonic()
                threading.Thread(
                    target=_work, args=(key, func, kwargs), name=f"scraper-{key}", daemon=True
                ).start()
            try:
                key, status, recs, dur, err, msg = done_q.get(timeout=0.2)
            except queue.Empty:
                pass
            else:
                if key in abandoned:
                    logger.info("%s finished after being abandoned; result discarded", key)
                elif key in running:
                    running.pop(key)
                    _finish(key, status, recs, dur, err, msg)
            now = time.monotonic()
            for key, started in list(running.items()):
                over_scraper = now - started > per_scraper_timeout_s
                over_phase = now - t_phase > phase_budget_s
                if over_scraper or over_phase:
                    running.pop(key)
                    abandoned.add(key)
                    why = (
                        f"timed out after {per_scraper_timeout_s:.0f}s"
                        if over_scraper
                        else f"scrape phase budget {phase_budget_s:.0f}s spent"
                    )
                    _finish(key, "timeout", [], now - started, why)
    finally:
        counter.detach()
        for key, res in report.sources.items():
            res.fetch_failures = counter.fetch_failures.get(key, 0)
            res.warnings = counter.warnings.get(key, 0)
            if res.status == "ok" and res.records == 0 and counter.first_message.get(key):
                res.error = res.error or f"0 records; first warning: {counter.first_message[key]}"
    return all_records


# ── Steps ─────────────────────────────────────────────────────────────────────


class _StepTimeout(Exception):
    """Internal marker (never raised into user code)."""


class _Step:
    """Context manager returned by ``PipelineGuard.step``. Swallows + records failures."""

    def __init__(self, guard: PipelineGuard, name: str, error_key: str, optional: bool, hard: bool):
        self.guard = guard
        self.name = name
        self.error_key = error_key or name
        self.optional = optional
        self.hard = hard and optional
        self.rec = StepRecord(name)
        self.skipped = False
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._active = False
        self._fired = False
        self._t = 0.0
        self._expired_at_start = False
        self._prev: _Step | None = None

    # -- API for step bodies ---------------------------------------------
    def set(self, rows_in: int | None = None, rows_out: int | None = None, **extra) -> None:
        if rows_in is not None:
            self.rec.rows_in = rows_in
        if rows_out is not None:
            self.rec.rows_out = rows_out
        self.rec.extra.update(extra)

    def skip(self, reason: str = "") -> None:
        self.skipped = True
        if reason:
            self.rec.extra["skip_reason"] = reason

    # -- context manager -------------------------------------------------
    def __enter__(self) -> _Step:
        g = self.guard
        self._t = time.monotonic()
        self._prev = g._current
        g._current = self
        self._active = True
        self._expired_at_start = self.optional and g.soft_expired()
        if self.hard and g.hard_at is not None and threading.current_thread() is threading.main_thread():
            delay = max(0.01, g.hard_at - time.monotonic())
            self._timer = threading.Timer(delay, self._fire)
            self._timer.daemon = True
            self._timer.start()
        return self

    def _fire(self) -> None:
        import _thread

        with self._lock:
            if self._active:
                self._fired = True
                _thread.interrupt_main()

    def __exit__(self, exc_type, exc, tb) -> bool:
        g = self.guard
        with self._lock:
            self._active = False
        if self._timer is not None:
            self._timer.cancel()
        self.rec.duration_s = round(time.monotonic() - self._t, 2)
        g._current = self._prev
        swallow = True
        if exc_type is None:
            self.rec.status = "skipped" if self.skipped else "ok"
        elif issubclass(exc_type, KeyboardInterrupt) and self._fired:
            self.rec.status = "skipped" if self._expired_at_start else "timeout"
            self.rec.error = "hard time budget exceeded — step interrupted"
            if not self._expired_at_start:
                logger.error("Step %s exceeded the hard time budget — interrupted", self.name)
                g.summary["errors"].append(f"{self.error_key}: hard time budget exceeded")
            self._rollback()
        elif issubclass(exc_type, Exception):
            self.rec.status = "error"
            self.rec.error = f"{exc_type.__name__}: {exc}"[:300]
            logger.error("%s failed: %s", self.name, exc, exc_info=False)
            g.summary["errors"].append(f"{self.error_key}: {exc}")
            self._rollback()
        else:
            swallow = False  # real Ctrl-C / SystemExit: let it propagate
        g.report.add_step(self.rec)
        return swallow

    def _rollback(self) -> None:
        conn = self.guard.conn
        try:
            if isinstance(conn, sqlite3.Connection) and conn.in_transaction:
                conn.rollback()
        except sqlite3.Error:
            pass


class PipelineGuard:
    """Holds the budgets for one run and builds isolated, recorded steps."""

    def __init__(self, report: RunReport, summary: dict, conn=None,
                 soft_s: int = 1080, hard_s: int | None = None, t0: float | None = None):
        self.report = report
        self.summary = summary
        self.conn = conn
        self.t0 = time.monotonic() if t0 is None else t0
        self.soft_s = soft_s
        if hard_s is None:
            hard_s = soft_s + 240 if soft_s > 0 else 0
        self.hard_s = hard_s
        self.soft_at = (self.t0 + soft_s) if soft_s > 0 else None
        self.hard_at = (self.t0 + hard_s) if hard_s > 0 else None
        self._current: _Step | None = None

    # monotonic cutoffs to pass into functions that accept ``deadline=``
    @property
    def deadline(self) -> float | None:
        return self.soft_at

    def soft_expired(self) -> bool:
        return self.soft_at is not None and time.monotonic() >= self.soft_at

    def remaining(self) -> float | None:
        return None if self.soft_at is None else max(0.0, self.soft_at - time.monotonic())

    def budget_ok(self, step: str) -> bool:
        """True while the soft budget is not spent; marks the active step skipped otherwise."""
        if not self.soft_expired():
            return True
        logger.warning(
            "Time budget (%ds) spent — skipping %s to guarantee delivery", self.soft_s, step
        )
        if self._current is not None:
            self._current.skip(f"budget: {step}")
        else:
            self.report.add_step(StepRecord(step, status="skipped", extra={"skip_reason": "budget"}))
        return False

    def step(self, name: str, error_key: str | None = None, optional: bool = True,
             hard: bool = True) -> _Step:
        """``with guard.step("x", error_key="legacy_key") as st:`` — isolated + timed + recorded."""
        return _Step(self, name, error_key or name, optional, hard)

    def config_snapshot(self) -> dict:
        return {"soft_budget_s": self.soft_s, "hard_budget_s": self.hard_s,
                "started": datetime.now(UTC).isoformat()}
