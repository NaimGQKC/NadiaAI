# NadiaAI — Product description

Written 2026-12-22 from the code in `src/nadia_ai`, the README, and a read-only recount on a 2,819-lead snapshot
(`scratch_v4.db`, built 2026-12-17). Not marketing. Every number carries a label.

| Label | Meaning |
|---|---|
| **MEASURED** | Counted from the pipeline output (run numbers supplied by the project, or my recount on the snapshot). |
| **USER-STATED** | Given by the agent/product owner; I did not verify it. |
| **ASSUMPTION** | A guess with no data behind it. |
| **UNVERIFIED** | A claim in the repo (README, manual, code comment) that nothing in the repo substantiates. |
| **IN DEVELOPMENT** | Code that is not committed, or does not exist yet. Not validated by me. |

## 1. What the platform does

It is a daily scraper-and-merger that turns official gazettes and obituary sites into a ranked worklist of
**people who have died or whose estate is being declared**, for a real-estate agent in Zaragoza. The bet is that
some of those estates contain a flat that the heirs will sell 3–18 months later (**UNVERIFIED** — this timing is
in the README and `MANUAL_NADIA.md`; no sale has been tracked back to a lead).

What it does today (all in the committed tree):

1. Scrape ~13 sources (gazettes, obituary sites, a business-transfer site) — see §4.
2. Normalise, de-duplicate across sources (match order: referencia catastral → normalised name → normalised
   address → source URL), and keep one row per lead in SQLite (`leads`).
3. Read the notice text for name, death date, street, DNI/NIE, handling notaría/court, procedure number
   (regex first, optional LLM for prose).
4. Classify each lead: tier A/B/C/X, urgency phase, "edict window".
5. Resolve a postal code for street addresses (CartoCiudad, Nominatim fallback) — `utils/postal.py`.
6. Deliver: dashboard, Google Sheet + email (if configured), `exports/*.xlsx` call list, outreach pack
   (Spanish letter/script templates), and a registry sheet (`registry_sheet.py`) laying out what a *nota simple*
   request needs.

What it does **not** do (**MEASURED** absences on the snapshot unless stated):

- It does not know whether the deceased **owned property**. `referencia_catastral`, `m2`, `use_class` are filled on
  **0 of 2,819** leads. The Catastro client reads public parcel data only and never returns an owner.
- It does not have heir phone numbers or emails. `contact_phone`/`contact_email` hold the **court's** details on 342/336
  BOE-TEJU leads; they are not the heirs'. Web search for heir contacts measured ~0% (`docs/contact_methods.md`)
  and is switched off.
- It has no conversion data. `outreach_log` has 0 rows in the snapshot; nobody has been contacted through it.
  No lead has been tracked to a listing or a sale.

In development (visible in the working tree as **uncommitted / untracked** files at the time of writing, written
by other agents this sprint; I read their headers but did not run or test them): `linking.py` (obituary ↔ edict
early-signal link, `lead_links` table, `expected_edict_window`), `registry_checks.py` (a log of registry lookups
and an ownership-rate metric), `dashboard/dossier.py` (per-lead dossier page and registry-check endpoints), and
modified `registry_sheet.py` (fill-in-and-import results sheet). Also uncommitted: per-run reports and source
health grading (`run_report.py`, `health.py`, `pipeline_guard.py`) and two more regional esquela scrapers
(`scrapers/altoaragon.py`, Huesca; `scrapers/dnavarra.py`, Navarra). None of these were part of the 2,819-lead
snapshot, so nothing in this document's numbers reflects them.

## 2. Lead types

### 2.1 Tiers (`merge.compute_tier`)

| Tier | Rule as coded | Reality check on the snapshot |
|---|---|---|
| **A** | Has a person name **and** an address, unless the death date is >180 days old (then B). Subastas/concurso sources are X first; Traspasos/BORME-only leads are forced to B; ITE+address is B. | 87 leads, **all BOE-N**. 53 of the 87 have **no death date**, so they are A by default and the clock cannot run on them. |
| **B** | Name or address, but not both; or name+address with death >180 d ago; or business/ITE leads. | 2,461 leads. This is where 1,500 obituary leads and 836−87 notarial leads sit. |
| **C** | Neither name nor address (signal only). | 271 leads (110 BOE-N, 128 BOE-TEJU with no usable name, rest other). |
| **X** | Source is a subasta or concurso: context only, `outreach_allowed = 0`. | **0 leads.** Subastas was removed as a lead source by client decision; it survives only as the `subasta_activa` flag, which is empty (0 filled) in the snapshot. |

Two things about tiers that you should know:

- **A DNI does not count.** Tiering looks at name + `direccion` only. 67 BOE-N leads with a name and a DNI but no street
  are Tier B. For a registry search by person the DNI is the stronger key, so Tier A under-ranks them.
- **Tiers are computed at merge time** (`_update_lead_classification`). The backfill that adds streets/DNIs later in the
  run (`edict_parse.backfill_edict_contacts`) does not call it. In the snapshot the tiers happen to agree with the rule
  (all 33 BOE-N leads with name+street that are Tier B are >180 days past death), so I did not find a stale tier, but
  nothing in the code guarantees it. Treat tier as a rough sort, not a quality guarantee.

### 2.2 Action classes (what the call-list export tells the agent to do)

| Class | Sources | Instruction in the export |
|---|---|---|
| 1 · LLAMAR | BOE-N, Tablón, BOA-JD | Call the **notaría** (named on 100% of BOE-N leads) and offer services to the heirs. |
| 2 · INVESTIGAR | BOE-TEJU, BOE-V.B | Herencia yacente / State succession: heirs unknown, court + procedure number known. Watch only. |
| 3 · SEGUIMIENTO | Obituaries | Name + city + (sometimes) date. Wait and investigate. |

### 2.3 The Plusvalía clock (death-date clock) — `merge.compute_urgency_phase`

Days since death, recomputed at every pipeline start:

| Days since death | `urgency_phase` | Intended meaning |
|---|---|---|
| 0–90 | `monitoring` | Too early to approach. |
| 91–150 | `high_motivation` | Tax deadline approaching. |
| >150 | `urgent_distress` | Penalties starting. |

`tax_deadline` = death date + 180 days. The labels and the 180-day rule are the code's; this document does not
assess them. Caveats, **MEASURED** on the snapshot:

- It only runs where a death date exists: **1,841 of 2,819** leads. 0 of 377 BOE-TEJU, and only 328 of 836 BOE-N.
- For 1,348 *Defunciones* leads the "death date" is the **scrape date** (the site shows no date; the scraper sets
  `published_at = now` and merge copies it). Their clock reads 0 days by construction.
  Real death dates exist only for Esquelas (125), Heraldo (36) and iEsquelas (1): 162 obituary leads.
- Of the 328 dated BOE-N leads, 132 show a death before 2026 and 83 show one more than 5 years before publication (down
  to 1939). Some are probably parser errors (birth or other dates). **Not audited.** `days_since_death` reaches 32,101.

A second clock, the **edict window** (`edict_window_days`), counts a flat 30 days from edict publication for
three edict types. It is a ranking proxy, not the term printed in the notice. It was empty (0 filled) in the snapshot
because it is computed at pipeline start.

## 3. Source by source

"Fill" is the share of that source's leads with the field, from the snapshot. Volumes are for the window each
scraper actually covers, which is **not** 90 days for every source (§5).

| Source (subsource) | What it publishes | Name | Death date | Street | DNI | Heirs | Phone / contact | Lag after death | Snapshot volume |
|---|---|---|---|---|---|---|---|---|---|
| **BOE-N** — notarial notices, BOE "Anuncios notariales" | Declaración de herederos ab intestato; title gives notary + city | 83% (696/836; from title) | 39% (328; from body text, partly unreliable) | 17% (142) | 10% (87, full DNIs) | 0.2% (2) | Notaría **named** on 100%; its phone 0% (step needs a search key, not run) | **MEASURED** ≥30 d; median ~4–6 months (§5) | 836 leads, 90-day window |
| **BOE-TEJU** — judicial edicts (herencia yacente) | Court, procedure number, DESTINATARIOS block | 72% (273) | 0% | 0% | 0% stored | 11% (41) | Court phone 91% (342), email 89% (336), procedure 100% | Unknown (no death date) | 377 leads, **10-day window** |
| **BOE-V.B / secv** — State succession | Rare | 3/5 | 0 | 0 | 0 | 0 | – | – | 5 leads |
| **BOA-JD** — Aragón Junta Distribuidora | Sucesión legal a favor de Aragón, ~1–2/yr | 6/11 | 3 | 0 | 0 | 0 | – | – | 11 leads, published 2022–2025 (not new) |
| **Tablón** — Zaragoza municipal board | Herederos abintestato records; expire ~30 d | 2/2 | – | 0 | 0 | 0 | – | – | **2 leads in the whole run** |
| **BOP Zaragoza** — provincial gazette | Scraper exists | – | – | – | – | – | – | – | **0 rows**; `merge.py` comment says the host is "firewalled" |
| **Defunciones** — defunciones.es | Name + municipality, no dates | 98% | scrape date only | 0 | 0 | 0 | – | days (rolling ~10–14 d window per scraper docstring) | 1,348 leads |
| **Esquelas** — Memora | Obituary: name, date, tanatorio | 97% | real | 0 | 0 | 0 | – | days | 125 leads (345 edicts, many merged into Defunciones leads) |
| **Heraldo** — Heraldo de Aragón esquelas | Name, date, and **family list** ("sus apenados") | 100% | 68% (36/53) | 0 | 0 | 23% (12/53) | – | days | 53 leads, ~2 weeks |
| **iEsquelas** | Obituary | 1/1 | 1 | 0 | 0 | 0 | – | days | 1 lead (35 edicts, merged away) |
| **Rememori** | Obituary | – | – | – | – | – | – | – | **0 records: HTTP 403 in the run log** |
| **BORME-I** | Company dissolutions / administrator deaths | company | – | – | – | – | – | – | 3 leads, B2B context, `outreach_notes` set |
| **Traspasos Aragón** | Business-for-transfer listings | business | – | 100% (58) | – | – | – | – | 58 leads; **not inheritance**, forced Tier B |
| **CEE, ITE** | Energy certificates / building inspections | – | – | – | – | – | – | – | CEE has no address in its list view; ITE has no public dataset (documented no-op) |
| **Subastas BOE, Obras Zaragoza** | Auction and building-permit context | – | – | – | – | – | – | – | Context flags only; 0 filled on the snapshot |
| **FSBO (pisos.com)** | For-sale-by-owner flats | – | – | – | – | – | owner phone ~60% per scraper docstring (**UNVERIFIED** here) | – | Separate feed, not in `leads`; not measured here |
| **Catastro (by address→RC)** | Public parcel data | – | – | – | – | – | – | – | `referencia_catastral` filled on 0 leads |

Reading the table honestly: **no source gives name + street + DNI + heirs + phone at once.** BOE-N gives the best
mix (a named notaría, sometimes a street, sometimes a DNI) and is where the whole actionable funnel comes from.

## 4. The data-completeness funnel

### 4.1 Notarial (BOE-N), nationwide, 90 days — **MEASURED**

| Stage | Count | % of previous | Note |
|---|---|---|---|
| Notices | **836** | – | Snapshot recount: 836. |
| … with a person name | **696** | 83% | Recount: 696. |
| … name **+ street** | **~139** | ~20% | Project run. Snapshot recount: **120** (142 with any street). |
| … name **+ DNI/NIE** | **118** | ~17% | Project run. Snapshot recount: **87**. |
| … name + street **and** DNI | – | – | Overlap in the snapshot: **20**. Do not add the two rows. |
| … name + (street **or** DNI) | – | – | Snapshot: **187** (22% of notices). |

I could not reproduce 139/118 on any DB copy I could read (120/87 everywhere). The difference is likely a later parser
version (the snapshot's `edict_parse_v` is 0 on every row), but I have not confirmed that. **Reconcile before quoting
either set externally.**

### 4.2 Obituaries — **MEASURED**

About **1,527** obituary leads (Defunciones 1,348 + Esquelas 125 + Heraldo 53 + iEsquelas 1) with a city, nationwide.
On recount: 1,500 have a valid person name, 1,510 have a `date_of_death`, but see §2.3 — only **162** of those dates are
real death dates. **None** has a street address or a DNI. Heirs are named on 12 (Heraldo only).
These are a death signal and nothing else. They cannot be put through a registry search (no street, no DNI).

### 4.3 Aragón — **MEASURED**

Of 836 BOE-N notices, **23** are in Aragón (14 Zaragoza province, 5 Huesca, 4 Teruel). Only **~6 have a street**
(4 Zaragoza, 2 Huesca, 0 Teruel) and **0 have a DNI**. That is the **~6 street leads per quarter** figure.
Compare the national average: ~139 name+street leads ÷ 52 provinces ≈ 2.7 per province per quarter. Zaragoza is not
unlucky; this is what the sources provide.

Other Aragón leads in the snapshot (none checkable by registry): 50 Heraldo and 27 Defunciones obituaries in Zaragoza
(name + locality only), 11 TEJU court cases, and 58 business-transfer listings.

### 4.4 Timing — **MEASURED**, definitions unreconciled

Edicts appear long after death. Project figure: only **~21 of 277** dated notices were within 90 days.
My recount on the snapshot, BOE-N with a parsed death date:

| Measure | Result |
|---|---|
| Publication ≤30 days after death | 1 of 328 |
| Publication ≤90 days after death | 86 of 328 (26%); 86 of 229 (38%) if dates >2 years before publication are dropped |
| Median death→publication lag | 175 days (121 days after the drop) |
| Death within 90 days **before the snapshot date** | 29 of 328 (9%) |

The project's 21/277 (8%) is close to the last row, so it probably used that definition; I could not reproduce
the exact 277 base. The conclusion survives either definition: **by the time a notarial notice is public, a typical
estate is already 4–6 months past death**, which is most of the 180-day window the clock is built around. The
obituary→edict link in development is aimed exactly at this lag.

## 5. Caveats that change how to read the numbers

- **Unequal windows.** "90-day run" is true for BOE-N only. BOE-TEJU was scanned for 10 days (`days: 10` in `run.py`),
  Heraldo/Esquelas ~2 weeks, iEsquelas 4 days, Defunciones a rolling ~10–14 days. Obituary and TEJU counts are
  **not** quarterly volumes. Per-quarter obituary volume is higher than 1,527 for the same sources.
- **`first_seen_at` is the load time** (one batch on 2026-12-17). Freshness of a lead cannot be read from it.
- **Stale or failed scrapers are quiet.** Rememori returned 403; Memora timed out on one city. `run_summary_*.json`
  records per-scraper counts, but there is no alerting beyond the log.
- **`MANUAL_NADIA.md` says "no other agent in Zaragoza monitors these sources".** **UNVERIFIED.**
- **No ground truth.** No lead has been verified by phone, registry or sale. Extraction accuracy (names, DNIs, streets,
  dates) has not been audited against the notices; the pilot's week-1 audit is the first such check.

## 6. Delivery surfaces

Dashboard (Flask, kanban + outcome buttons), Google Sheet and email (needs service account and SMTP), actionable
`xlsx` call list, outreach pack, registry sheet. Daily schedule: README says 08:00 Madrid;
`daily-selfhosted.yml` runs `0 7 * * *` UTC, and the schedule in `daily.yml` is commented out.
Multi-tenant territory filtering (`tenancy.py`), a suppression list, and an `outreach_log` funnel exist
(`docs/MULTI_TENANT.md`, `docs/CONVERSION_TRACKING.md`).

This document does not cover data-protection or consumer-law questions; see `docs/LIA_legitimate_interest.md` and
`docs/LLM_AND_DATA_LEGALITY.md`, and take advice from a qualified person.
