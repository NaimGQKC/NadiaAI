# Pilot playbook — RE/MAX agent, Zaragoza (12 weeks)

Purpose: replace the guesses in `docs/impact_model.xlsx` with counts. The platform has delivered **leads**; nobody has yet
shown that a lead leads to a **property owned**, an **heir reached**, a **mandate** or a **sale**. The pilot measures that
chain and decides, with thresholds fixed in advance, whether to continue.

Labels as in `PRODUCT.md`: **MEASURED**, **USER-STATED**, **ASSUMPTION**, **UNVERIFIED**, **IN DEVELOPMENT**.

## 0. Ground rules

1. **Write the thresholds in §6 into the pilot log before week 1.** Changing them afterwards needs a written reason.
2. **The pilot can't close a statistically meaningful local sample.** Measured volume in Aragón is ~6 leads per quarter with
   a street and 0 with a DNI (PRODUCT.md §4.3). With n=6, an observed 3/6 ownership rate has a 95% interval of roughly
   19–81%. §5 therefore splits the pilot into a **national calibration** (ownership rate) and a **local conversion**
   track (Zaragoza outreach). This is my design recommendation, not something already agreed.
3. **Nothing here is legal advice.** Registry access conditions, data-protection duties and outreach rules are not
   assessed; see `docs/LIA_legitimate_interest.md` and take advice. The platform's suppression list must be honoured
   (`opted_out` outcomes go there automatically via `record_outcome`).
4. **Don't expect a closed sale in 12 weeks.** Sales lag the notice by months. The model's P(≥1 closed sale in 12 weeks)
   is 1.5% / 21% / 87% for conservative / base / optimistic, all **ASSUMPTION**-driven. The pilot measures the front of
   the funnel and the speed of the back.

## 1. What exists vs what is being built

| Piece | State |
|---|---|
| Daily pipeline, dashboard, call-list xlsx, outreach pack, `outreach_log` + outcome buttons | In the committed tree. |
| `registry_sheet.py` (one row per lead with the fields a nota simple needs + "best route") | In the committed tree; a fill-in-and-import variant is **modified but uncommitted**. |
| `registry_checks.py` (log each lookup, ownership-rate metric), `dashboard/dossier.py` (per-lead page), `linking.py` (obit↔edict link) | **IN DEVELOPMENT** — uncommitted files in the working tree; not run or validated by me. |
| Run reports and source-health grading (`run_report.py`, `health.py`), Huesca/Navarra esquela scrapers | **IN DEVELOPMENT** — uncommitted files. Not in the snapshot; their effect on volume is unmeasured. |

Until `registry_checks` is deployed, keep the **pilot log** (§4) in a spreadsheet with exactly the columns below, so it
can be imported later. Its result vocabulary is the same as `registry_checks`: `owner_confirmed`, `owner_other`,
`no_property`, `not_found`.

## 2. Daily routine (target ≤30 minutes; the agent should time it)

| Step | What | Where |
|---|---|---|
| 1 | Open the morning list (email xlsx or dashboard). Filter to **Zaragoza-Aragón**, class **1 · LLAMAR**, plus any new row with a DNI or a street. | `exports/leads_accionables_<date>.xlsx` |
| 2 | **Verify the lead against the notice.** Open `source_urls`, read the notice, confirm name, street, DNI. Note any mismatch in the log. This is the only control on extraction accuracy. | `link_edicto` |
| 3 | Decide the registry route (§3). If the lead has neither street nor DNI, follow §7 instead of paying. | registry sheet column "Mejor vía registral" |
| 4 | File the request; log it: lead id, route, date, fee. | pilot log |
| 5 | When the result arrives, log it (result, titular, property type). | pilot log |
| 6 | For `owner_confirmed` leads: choose a contact route (§8), send, log the attempt in the dashboard (`outreach_log`) and the pilot log. | dashboard |
| 7 | Mark every outcome the day it is known (`no_answer`, `not_interested`, `interested`, `listed`, `opted_out`). | dashboard buttons / `tools.mark_outcome` |

Weekly (Friday, ~30 min): recount eligible leads, chase no-answers, update the funnel in §5, note anything the agent
would change.

## 3. Using the registry routes

Facts about the routes come from `registry_sheet.py` and `docs/contact_methods.md`. **Fees: USER-STATED ~€9–24 per
request, UNVERIFIED** (`contact_methods.md` says ~€9.02 per finca online and €10–25 for urgent variants without a
source). Confirm the current fee and the portal's required fields on the first request and write them in the log.

### 3.1 By address (nota simple "por finca")

Use when the lead has a street. Fields (all in the registry sheet; the CP is what the pipeline resolves):

| Field | Source column | Note |
|---|---|---|
| Street type + name | `Calle` | As parsed from the notice. |
| Number | `Número` | Required for an exact match. |
| Floor / door | `Piso/Puerta` | Parsed when present. |
| Postal code | `Código postal` + `Confianza CP` | `exacto` = portal found; `solo calle` = a street-level CP, may be wrong on a long street; `indicado en el edicto` = printed in the notice. **MEASURED:** 101 of 201 street leads had a CP after a capped run (79 exact, 22 street-only). |
| Municipality / province | `Municipio` / `Provincia` | For BOE-N, `Municipio` is the *notary's* city; check it against the notice. |
| Referencia catastral | `Ref. catastral` | Blank on 100% of snapshot leads (**MEASURED**). The public Catastro address search can give one; it does not give an owner. |

Returns the registered finca and its current titular(s). It answers "who owns **this** address", so it works only if the
domicile in the notice is a property and is the one that matters. A deceased person's last domicile may be rented, may be a
second home's neighbour, or may be one of several properties.

### 3.2 By person ("por titular", nota de localización then nota simple)

Use when the lead has a **DNI/NIE**. It is the unambiguous key and covers every property the person holds, nationwide.
Required: full name and DNI/NIE. **Do not run name-only person searches**: homonyms make the result unusable
(`contact_methods.md`). It is plausibly a two-step product (index search, then a nota simple per finca returned),
so the cost per lead may be above one fee (**UNVERIFIED**; log the real number). Snapshot supply: 87 BOE-N leads
nationwide have a full DNI; **0 are in Aragón**.

### 3.3 Log every request so the ownership rate can be computed

Pilot log columns (one row per request):

| Column | Values |
|---|---|
| `lead_id`, `source` (subsource), `cohort` (`aragon` / `national-calibration`) | |
| `route` | `persona` / `finca` / `catastral` / `otra` |
| `requested_at`, `result_at`, `fee_eur`, `receipt_ref` | |
| `result` | `owner_confirmed` = the deceased is shown as titular · `owner_other` = another titular (put "heirs registered" or "sold" in notes) · `no_property` = person search found nothing · `not_found` = inconclusive (bad data, finca not located) |
| `property_type` | residential / garage-storage / land / commercial |
| `share` | full / partial % |
| `notice_verified` | yes / mismatch (step 2 of the routine) |
| `notes` | free text |

### 3.4 Ownership rate — definitions (fixed now)

- **Per lead, not per request.** A lead checked by two routes counts once: `owner_confirmed` if any request confirmed it,
  otherwise the latest result (this is how `registry_checks.metrics` defines it).
- **Primary metric:** `owner_confirmed` **residential** leads ÷ leads with a **conclusive** result (all but `not_found`).
- **Also report:** the same over all checked leads, the `not_found` share, and fee spent per `owner_confirmed` lead
  (all fees ÷ confirmed leads).
- Report with a 95% interval. At n=30, 9 successes (30%) is 17–48%; n=60, 18 successes is 20–42%.

## 4. Funnel definitions (all per lead, timestamped)

| Stage | Definition | Denominator for its rate |
|---|---|---|
| F0 Delivered | Lead appears in the agent's territory list. | – |
| F1 Eligible | Valid name **and** (street or DNI), confirmed against the notice. | F0 |
| F2 Checked | At least one registry request filed. | F1 |
| F3 Owner-confirmed | Result `owner_confirmed`, residential. | F2 conclusive |
| F4 Attempted | A contact attempt logged (letter sent, notaría called). | F3 |
| F5 Reached | A two-way exchange with an heir or their representative (the dashboard's "responded" = any outcome other than `pending`/`no_answer`; **use it only for two-way contact**). | F4 |
| F6 Sell-intent | Heir says they intend to sell within ~18 months (`interested`). Log the timeframe. | F5 |
| F7 Valuation / visit | Agent visited or valued the property. | F6 |
| F8 Mandate | Signed listing agreement (`listed`). | F6 |
| F9 Sale | Escritura signed. Log edict date → mandate date → sale date. | F8 |

Two attribution flags on every lead, asked at first contact: **already known to the agent?** and **already listed with
another agency?** A sale from a lead the agent already knew is not an effect of the platform.

## 5. Week-by-week plan

| Week | Do | Output |
|---|---|---|
| **0** (before start) | Agent opens the registry account, runs one request to confirm the fee, fields and turnaround. Set up the pilot log. Pull the current Aragón eligible list (expect ~6 with a street, 0 with DNI). Write down the §6 thresholds. Agent states their real commission and mandate history; replace the placeholder inputs in the model. | Baseline; signed-off thresholds |
| **1** | **Parser audit:** read 20 random BOE-N notices (≥10 outside Aragón) and compare to the DB: name, street, DNI, death date. Count misses (info in the notice the parser did not capture) and errors. File all Aragón street leads by address. Start **national calibration**: 10 by-person requests on leads with a DNI, chosen at random from the national list. | Parser recall/precision; first results |
| **2** | Continue calibration to n=15. Check CP quality on filed addresses. **Gate 1 (§6).** | Go/fix decision on data quality |
| **3–4** | Calibration to n=30 (≈ €270–720 at €9–24 per request, 30 requests, **USER-STATED** fees). Start outreach on every `owner_confirmed` **Zaragoza** lead (§8). **Obituary experiment:** take 20 Zaragoza obituary leads (Heraldo/Defunciones) and try to obtain a street by whatever the agent would actually do (call the funeral home, ask the notaría, local knowledge); log time and success. | Calibration n=30; first contact data; obit hit rate |
| **5–6** | Follow up (second letter / second call). Begin outreach on any new eligible leads from the daily run. **Gate 2 (§6): ownership.** | Ownership rate with interval |
| **7–10** | Daily routine only. Visits and valuations for sell-intent heirs. Monthly recount of eligible leads per week and per source. If the linking feature is deployed, count how many obituary leads got a matching edict and how many days earlier the obituary was. | Funnel F4–F7; volume trend |
| **11** | Close open requests. Compute every F-stage rate with intervals. Re-run the model with measured values. Ask the agent what they would pay. | Funnel report; updated model |
| **12** | **Gate 3 decision meeting.** Outcome: GO / EXTEND / NO-GO (§6). Keep following open mandates to sale regardless of the decision. | Written decision |

Budget (**ASSUMPTION** on fees): registry ≈ 30 calibration + ~10 Aragón requests × €9–24 ≈ **€360–960**; letters and
postage extra; agent time ≈ 25 min/day (to be timed, not assumed).

## 6. Go / no-go thresholds (proposed — set before week 1)

Why these numbers: the model's base scenario assumes ownership 50%; conservative 30%. At base downstream rates the model
breaks even on ownership of **~24%** (agent spend of ~€41 per lead against ~€173 of expected commission per owner-confirmed
lead). At conservative downstream rates it never breaks even at any ownership rate. The thresholds below are therefore
**ASSUMPTION-based**, and the downstream gates matter more than the ownership gate.

| Gate | When | Condition | Decision |
|---|---|---|---|
| **1 · Data quality** | Week 2 | Parser audit: ≥85% of audited notices have the DB name correct; of requests filed, ≥70% are **conclusive** (not `not_found`) | Pass → continue. Fail → stop paying for requests; fix extraction/CP first. |
| **2 · Ownership** | Week 6, n≥30 conclusive | `owner_confirmed` residential rate **≥30%** | GO on registry-first workflow |
| | | **10–30%** | EXTEND: raise to n=60 before deciding |
| | | **<10%** (≤3 of 30; interval upper bound ~26%) | NO-GO on paying for checks per lead; lead only as a watch signal |
| **3a · Reach** | Week 12, ≥8 attempts | ≥30% of attempted owner-confirmed leads reached | Pass. **0 of ≥8 reached** → that channel is dead (interval upper bound ~32%); change channel or stop. |
| **3b · Intent** | Week 12, ≥10 reached | ≥1 heir with stated sell intent | Pass. **0 of ≥10** → the "3–18 months to market" premise is not supported; NO-GO. |
| **3c · Volume** | Week 12 | Eligible Zaragoza/Aragón leads ≥6 per 12 weeks **and** not falling | Pass. If still ≤8 per quarter after the in-development features land: a Zaragoza-only product is not viable at any plausible price; widen territory or change the data source. |
| **3d · Effort** | Week 12 | Median agent time ≤30 min per eligible lead from notice to first contact attempt | Pass. Otherwise cost is mis-modelled. |

**Overall:** GO = Gate 2 pass **and** 3a, 3b, 3c pass. NO-GO = any of: ownership <10%, 0 sell-intent among ≥10 reached,
volume ≤8/quarter after the new features. Anything else = EXTEND for a defined number of weeks with the missing sample size
stated. A signed mandate is a strong positive but not required (too few leads to expect one).

## 7. When a lead lacks a street or a DNI

Most do: 836 notices → 187 with a name and a street or DNI nationwide (22%); in Aragón 6 of 23 and 0 DNIs.

| Lead | What to do | Pay for a registry request? |
|---|---|---|
| BOE-N, name only | Re-read the notice (the parser misses things; the week-1 audit measures how often). If a domicile or DNI is there, use it. If not, the notice names the **notaría**: call and ask whether it can pass a letter to the declared heirs. Log the answer. **UNVERIFIED** whether notaries will do this; the pilot finds out. | No |
| BOE-N, DNI but no street | Registry **by person** (§3.2). | Yes |
| BOE-N, street but incomplete (no number, no CP) | Fix from the notice; `solo calle` CP → try the public Catastro/CartoCiudad lookup before paying. | Only once the finca is identifiable |
| BOE-TEJU (judicial) | Court + procedure number only, heirs unknown, no date. Watch list. Possible later auction/succession event. | No |
| Obituary (Heraldo/Defunciones/Esquelas), name + city | No registry route exists. Do the obit experiment (week 3–4) on 20 and record what works. Heraldo family names (23% of Heraldo leads) help a letter or a funeral-home enquiry, not a registry search. | No |
| Obituary linked to a later edict (`linking.py`) | **IN DEVELOPMENT.** Once deployed, check the link tier: only `exact`/`probable` are safe to act on; `weak` is a hint. Count how often the link supplies a street the obituary lacked. | If the edict gave a street/DNI |
| Business-transfer / BORME leads | Not inheritance. Out of scope for this pilot. | No |

## 8. Contact routes for `owner_confirmed` leads

Ranked by what the repo can support, none proven (`docs/contact_methods.md`):

1. **Letter** to the last-known domicile in the notice (deterministic; `tools/generate_outreach.py` produces Spanish
   copy). Log date sent and whether it returned undelivered.
2. **Notaría** that handled the declaration (named on 100% of BOE-N leads): ask it to forward contact.
3. **Phone** only if an heir's number is obtained through a legitimate route; heir web search measured ~0% and is off.

Log per attempt: channel, date, outcome, and whether any reply cites the letter. Follow up once; stop after the second
no-answer unless the heir replies.

## 9. What the pilot will not tell you

- Whether the platform scales beyond Aragón; the national calibration measures ownership only, not conversion.
- Revenue per lead or willingness to pay beyond one agent's stated view.
- Whether leads would have been found anyway (§4 attribution flags give a partial answer).
- Any figure for obituary leads beyond the 20-lead experiment.
