# Configuration & production operations

Every knob is an environment variable (a local `.env`, or GitHub Actions `env:` / Secrets).
Unset, blank or malformed integer values fall back to the default (a warning is logged);
none of them can crash the run.

## 1. Time budgets and failure isolation

The pipeline must always reach the worklist email. Three layers enforce it:

| Layer | Behaviour |
|---|---|
| **Scrapers** (`nadia_ai.pipeline_guard.run_scrapers`) | Each scraper runs in its own daemon thread. One raising, hanging or failing to import is recorded (`status=error/timeout`) and the others carry on. Scrapers not started when the scrape-phase budget is spent are `skipped`. |
| **Optional steps** (catastro enrich, heir extraction, RC resolution, all backfills, linking, enrichment, Phantombuster, FSBO, outreach) | Not *started* after the soft budget (and given it as `deadline=` where supported); *interrupted* at the hard budget. Each is wrapped in `PipelineGuard.step`, so an exception is isolated and recorded. |
| **Critical steps** (deadlines, merge, delivery, call-list, worklist email) | Never skipped and never time-limited, but failures are isolated and recorded; a critical failure makes the health verdict **FAIL**. |

The hard budget uses `_thread.interrupt_main()`: the step is interrupted as soon as the main thread
runs Python again. A call blocked inside a socket read only stops when its own timeout fires (all
pipeline HTTP calls carry timeouts), so the effective cutoff is "hard budget + the longest in-flight
request".

| Variable | Default | Meaning |
|---|---|---|
| `PIPELINE_SOFT_BUDGET_SECONDS` | `1080` (18 min) | Optional steps are not started once this much wall-clock has elapsed. `0` disables all budget guards. |
| `PIPELINE_HARD_BUDGET_SECONDS` | soft + 240 | Optional steps still running at this point are interrupted. `0` disables the hard stop. Keep soft < hard < (job timeout − time for merge/export/email, ≈ 5 min). |
| `SCRAPE_PHASE_BUDGET_SECONDS` | `720` | Whole scraping phase (capped by the soft budget). Scrapers still running are abandoned; unstarted ones are skipped. |
| `SCRAPER_TIMEOUT_SECONDS` | `480` | Per-scraper limit. |
| `SCRAPER_MAX_WORKERS` | `5` | Concurrent scrapers. |

Recommended: hosted runner (30-min job) = defaults. Self-hosted national run (60-min job) = soft `2700`,
hard `3000`, scrape phase `1200`, per-scraper `900` (already set in `daily-selfhosted.yml`).

## 2. Per-run caps (national-run defaults)

Caps bound *network work per run*; the remainder stays pending and is picked up next run, so a
backlog drains over a few days instead of blowing the budget.

| Variable | Default | Step | Cost driver |
|---|---|---|---|
| `LLM_EXTRACTION_MAX_PER_RUN` | `400` | LLM heir/address extraction (`run_heir_extraction`) | One LLM call (+1 retry) and one document fetch per lead; ≈ US$0.0003/lead on deepseek-chat. |
| `BOE_BACKFILL_MAX_PER_RUN` | `400` | Edict office-contact backfill (street, DNI, death date, office phone/e-mail, heirs) | One BOE PDF fetch (+ OCR for Tablón scans) per lead. |
| `POSTAL_BACKFILL_MAX_PER_RUN` | `300` | Postal-code backfill (CartoCiudad → Nominatim). `0` disables the step. | Network lookups only; cache hits are free. |
| `ADDRESS_CHECK_MAX_PER_RUN` | `60` | Address existence check against the Catastro (street → number → flat). `0` disables the step. | About 5 s per lead; stops after 4 minutes and resumes next run. |
| `CATASTRO_RC_MAX_PER_RUN` | `200` | Address → referencia catastral | One Catastro callejero call per lead. |
| `OFFICE_PHONE_MAX_PER_RUN` | `400` | Notaría phone resolution | One lookup per BOE-N lead without phone. |
| `HERALDO_BACKFILL_MAX_PER_RUN` | `200` | Heraldo heir backfill | One page fetch per lead. |
| `CONTACT_ENRICH_MAX_PER_RUN` | `0` (off) | Perplexity contact search | One paid search per lead; ~0 % yield for citizen heirs. |

The previous defaults were `150` (BOE), `100` (postal), `200` (LLM); they are raised because the budgets above
now guarantee delivery regardless.

## 3. Run report, health and alerts

Every run writes:

* table **`run_reports`** (one row per run: status `running|complete`, health, elapsed, new leads, full `report_json`)
  and **`run_source_results`** (per scraper: records, status, duration, error, fetch failures, warnings);
* JSON artifact **`logs/run_report_<stamp>.json`** + **`logs/run_report_latest.json`** (CI uploads it). Counts only —
  no names or other personal data.

The report contains, per step: status (`ok|error|skipped|timeout`), duration, rows in/out, error, extra stats; per
scraper: records/duration/status/fetch failures; **new leads by tier and by source**; **backfill deltas**
(leads gaining street / DNI / phone / heirs / postal code during the run); **LLM calls and cost estimate**; document
**fetch failures and retries**. A provisional row is saved right after scraping and before the email, so a run
killed mid-way is visible as `status=running` (health: *FAIL — never completed*).

```
python -m nadia_ai.health [--runs 7] [--db PATH] [--json] [--strict]
```
Prints `OK / WARN / FAIL` per source plus a run-level verdict. Exit code `1` on FAIL (used by CI to fail the job);
`--strict` also exits `2` on WARN.

| Condition | Verdict |
|---|---|
| Source raised / timed out / skipped in the latest run | WARN; FAIL after `HEALTH_FAIL_CONSECUTIVE` runs in a row |
| 0 records from a source that is normally productive (≥ 50 % of earlier runs non-zero) | WARN; FAIL after `HEALTH_FAIL_CONSECUTIVE` zero runs |
| Never productive **and** its logger reports HTTP/timeouts (e.g. Rememori 403) for `HEALTH_FAIL_CONSECUTIVE` runs | FAIL (WARN on the first sighting) |
| Never productive, no errors, ≥ 3 runs of history | WARN ("silent") |
| Latest volume < 20 % of the usual median (baseline ≥ 10) | WARN |
| Critical step (`merge`, `delivery`, `call_list`, `worklist_email`) failed | FAIL |
| Every scraper returned 0 | FAIL |
| Optional steps failed / were skipped for budget | WARN |
| Latest run still `running` after 6 h | FAIL |

Scrapers swallow HTTP errors and return `[]`, so the runner also counts WARNING+ log lines per
`nadia_ai.scrapers.<source>` logger and treats 403/429/5xx/timeout wording as *fetch failures*.

| Variable | Default | Meaning |
|---|---|---|
| `HEALTH_RUNS` | `7` | Look-back window for the CLI. |
| `HEALTH_FAIL_CONSECUTIVE` | `3` | Consecutive bad runs that escalate WARN → FAIL. |
| `HEALTH_QUIET_SOURCES` | – | Comma list of sources that may legitimately return 0 (e.g. `ite,cee`). |
| `RUN_REPORT_DIR` | `logs` | Where the JSON artifacts are written. |
| `LLM_COST_PER_MTOK_IN` / `_OUT` | `0.27` / `1.10` | US$ per million input/output tokens (extraction model) for the cost estimate. |
| `LLM_COST_PER_SEARCH` | `0.005` | US$ per Perplexity search call. |

### Daily e-mail

The worklist e-mail now carries a *run health* block (status, incidents, counts) and the top 5 new A/B leads. On
WARN/FAIL the subject is prefixed `⚠️ [AVISO]` / `🚨 [FALLO]`. If the worklist could not be built or sent but the
run is WARN/FAIL, a digest-only alert e-mail is sent so a problem is never silent.

| Variable | Default | Meaning |
|---|---|---|
| `EMAIL_DRY_RUN` | – | `1` = never send; write `email_<stamp>.html/.txt` to `EMAIL_PREVIEW_DIR`. Also `python -m nadia_ai --dry-run-email`. Works without SMTP credentials. |
| `EMAIL_PREVIEW_DIR` | `logs/email_preview` | Preview output directory. |
| `SMTP_USER`, `SMTP_PASSWORD`, `MAMA_EMAIL` | – | Gmail app-password SMTP + recipient; all three required to send. |
| `DEV_ALERT_EMAIL` | – | Developer address for `send_dev_alert`. |

## 4. CI

* `ci.yml` (PRs / main): workflow YAML validation, ruff correctness rules (blocking), full ruff (informational), unit tests.
* `daily.yml` (hosted, manual fallback) and `daily-selfhosted.yml` (scheduled): install `.[ocr]`, run the pipeline, run
  `python -m nadia_ai.health` (job fails on FAIL, report in the step summary), upload `run-report-<run id>`.
  The hosted runner starts from an empty DB, so only single-run signals can fire there; trend detection needs the
  persistent self-hosted DB.
* pip downloads are cached; the OCR models (`rapidocr-onnxruntime`) ship inside the wheel, so there is no separate model download.

## 5. Other variables

| Variable | Default | Meaning |
|---|---|---|
| `NADIA_DB_PATH` | `nadia_ai.db` | SQLite file (keep it outside the checkout on self-hosted runners). |
| `NADIA_PROVINCES` | `all` | Territory: `all` or comma list (`zaragoza,huesca`). |
| `EXTRACTION_API_KEY` / `_URL` / `_MODEL` | – / deepseek / `deepseek-chat` | Extraction LLM (OpenAI-compatible). Unset = regex extraction. |
| `PERPLEXITY_API_KEY` (`_URL`, `_MODEL`) | – | Contact search (see `CONTACT_ENRICH_MAX_PER_RUN`). |
| `OUTREACH_API_KEY` / `_URL` / `_MODEL` | extraction values | Outreach copy polishing. |
| `BOE_PROXY_URL` | – | Spanish proxy for boe.es from datacenter IPs. |
| `PERSON_TTL_DAYS` | `730` | Retention of person records. |
| `CATASTRO_CACHE_DAYS` | `30` | Catastro cache freshness. |
| `FSBO_LOCALIDADES` | `zaragoza_capital` | pisos.com localities for the FSBO feed. |
| `NADIA_POSTAL_DISABLE`, `NADIA_POSTAL_CACHE`, `NADIA_POSTAL_USER_AGENT` | – | Postal-code resolver switches. |
| `NADIA_AGENT_NAME` / `_AGENCY` / `_PHONE` | placeholders | Agent identity injected into outreach copy. |
| `EINFORMA_API_KEY`, `REGISTRO_INDICES_API_KEY`, `CONTACT_SKIPTRACE_API_KEY`, `PHANTOMBUSTER_API_KEY` | – | Stubs, not active. |
| `GOOGLE_SERVICE_ACCOUNT_JSON`, `LEADS_SHEET_ID` | – | INE calibration cron only. |
| `DASHBOARD_PORT`, `DASHBOARD_HOST`, `DASHBOARD_DEBUG` | `5000`, `127.0.0.1`, – | Dashboard. |
