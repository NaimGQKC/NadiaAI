# Architecture

Derived from `src/nadia_ai/run.py` (step order), `merge.py`, `db.py` and the scrapers, as of 2026-12-22.
Dashed boxes are **IN DEVELOPMENT**: files that exist uncommitted in the working tree (written by other agents this
sprint). Also uncommitted and not drawn: `pipeline_guard.py` (per-scraper timeouts and step budgets) and the `altoaragon`
(Huesca) and `dnavarra` (Navarra) esquela scrapers. I did not run or test them.

## Pipeline

```mermaid
flowchart TD
    subgraph SRC["Sources (scrapers/, run concurrently, 5 workers)"]
        GZ["Gazettes: BOE-N, BOE-TEJU, BOE-V.B, BOA, Tablón, BOP, BORME"]
        OB["Obituaries: Defunciones, Memora/Esquelas, Heraldo, iEsquelas, Rememori"]
        BZ["Business/context: Traspasos, CEE, ITE (no-op), Subastas, Obras"]
    end
    GZ --> REC["EdictRecord list"]
    OB --> REC
    BZ --> REC
    REC --> CAT["catastro.py: persist edicts, parcels, edict_persons (24-month TTL)"]
    CAT --> MRG["merge.py: dedup (RC, name, address, URL), tier A/B/C/X, Plusvalía clock, outreach flag"]
    MRG --> LEADS[("leads + lead_edicts")]
    LEADS --> LLM["utils/extraction.py: optional LLM heir extraction"]
    LEADS --> EP["utils/edict_parse.py: regex backfill of street, DNI, notaría/court, phone, procedure"]
    LEADS --> RC["catastro.py: address to referencia catastral"]
    LEADS --> PC["utils/postal.py: postal code (CartoCiudad, Nominatim; cached)"]
    LEADS --> HB["scrapers/heraldo.py: heir backfill"]
    LEADS -.-> LK["linking.py: obituary to edict early-signal link (lead_links)"]
    LEADS --> ENR["enrichment.py: subastas and obras flags"]
    LLM --> LEADS
    EP --> LEADS
    RC --> LEADS
    PC --> LEADS
    HB --> LEADS
    LK -.-> LEADS
    ENR --> LEADS
    LEADS --> DEL["delivery.py: Google Sheet and email"]
    LEADS --> XL["tools/export_call_list.py: exports/*.xlsx"]
    LEADS --> OUT["tools/generate_outreach.py: letters and scripts"]
    LEADS --> RS["registry_sheet.py: nota-simple request sheet"]
    LEADS --> DASH["dashboard/app.py: kanban, outcome buttons"]
    DASH -.-> DOS["dashboard/dossier.py: per-lead dossier"]
    DASH --> OL[("outreach_log, suppression_list")]
    RS -.-> RCK[("registry_checks: ownership-rate log")]
    DOS -.-> RCK
    RUN["logs/run_summary_*.json, logs/metrics_history.csv, docs/METRICS.md"]
    MRG --> RUN
    HEALTH["run_report.py + health.py: per-run reports, source health grades"]
    RUN -.-> HEALTH
    classDef dev stroke-dasharray: 5 5
    class LK,DOS,RCK,HEALTH dev
```

Order of steps in `run_pipeline` (all non-critical steps are wrapped so one failure does not stop delivery): TTL purge →
recompute clocks → scrape in parallel → Catastro persist → merge → LLM heir extraction → address→RC → BOE edict backfill
(street, DNI, office, procedure) → postal-code backfill → Heraldo heirs → (linking, in development) → notaría phone
resolution → contact discovery (off) → subastas/obras enrichment → Phantombuster export → delivery → call-list xlsx and
email → FSBO feed → outreach pack → run summary → metrics snapshot. A soft 18-minute budget (`PIPELINE_SOFT_BUDGET_SECONDS`)
skips optional enrichment so delivery is not starved.

Schedule: `daily-selfhosted.yml` (`0 7 * * *` UTC), `weekly-ine.yml` (Mondays 04:00 UTC, INE calibration);
`daily.yml` has its schedule commented out. Storage is a single SQLite file (`NADIA_DB_PATH`, default `nadia_ai.db`),
plus `postal_cache.sqlite` beside it.

## Tables

| Table | Created by | Purpose |
|---|---|---|
| `leads` | `merge.py` | One row per lead; the product. 50 columns in the snapshot; see `DATA_DICTIONARY.md`. |
| `lead_edicts` | `merge.py` | Lead ↔ edict (many-to-many). |
| `edicts` | `db.py` | One row per scraped notice, unique on (`source`, `source_id`). |
| `edict_persons` | `db.py` | Names with a 24-month `expires_at`; purged at pipeline start. |
| `parcels` | `db.py` | Catastro cache keyed by referencia catastral. |
| `outreach_log` | `db.py`, extended by `outreach_log.py` | Outreach attempts and outcomes (the conversion funnel). |
| `suppression_list` | `suppression.py` | Do-not-contact ledger. |
| `tenants` | `tenancy.py` | Agent territories. |
| `enrichment_subastas`, `enrichment_obras` | `enrichment.py` | Auction and building-permit context. |
| `postal_cache` (separate file) | `utils/postal.py` | Geocoder results incl. negatives. |
| `lead_links` | `linking.py` — **IN DEVELOPMENT** | Obituary ↔ edict pairs with tier exact/probable/weak. |
| `registry_checks` | `registry_checks.py` — **IN DEVELOPMENT** | One row per registry lookup; basis of the ownership rate. |

## Design properties worth knowing

- **Regex before LLM.** Notice fields are read deterministically (`edict_parse.py`, Heraldo family parser); the LLM is an
  optional fallback. In the snapshot `ai_extraction_done = 0` on every lead, so none of the 2,819 leads went through the LLM.
- **Merge is by COALESCE.** A later source fills blanks; it never overwrites. Matching order RC → name → address → URL, with
  `causante_norm` set only at creation (see the BOE-N caveat in `DATA_DICTIONARY.md`).
- **Classification is computed at merge time**, and the clock at every run. The backfills later in the run do not call the
  classifier.
- **External dependencies:** boe.es (blocks many datacenter IPs; a breaker and an optional `BOE_PROXY_URL` exist),
  memora.es, defunciones.es, heraldo.es, CartoCiudad, Nominatim, Catastro, an OpenAI-compatible extraction endpoint
  (default DeepSeek), and optionally Perplexity (off). Rememori returned 403 in the run log.
- **Tests:** unit tests under `tests/unit` (integration and e2e directories are empty). I did not run them for this document.
- **The dashboard has no authentication** and has write endpoints; `dashboard/app.py` says so in a comment. The (uncommitted)
  working-tree version binds to `127.0.0.1` by default (`DASHBOARD_HOST`). Do not expose it without adding auth.
