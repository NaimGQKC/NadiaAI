# NadiaAI — grant application notes (one page)

Status 2026-12-22. Every number is from the project's own pipeline output; anything not measured is labelled. No revenue,
customers or closed sales exist.

## Problem

When a person dies in Spain, the estate is declared in notices spread over several public gazettes and obituary sites, with
no common format, no property information, and a long delay. A local real-estate agent who wants to reach heirs early has no
practical way to monitor all of them, read them, and tell which ones involve a sellable home. Whether the problem is large
enough to pay for is **UNVERIFIED**; the product is a pilot for one agent in Zaragoza.

## Solution

NadiaAI is a daily pipeline that scrapes official gazettes (BOE notarial and judicial notices, BOA, Zaragoza's edict board)
and obituary sources, extracts names, death dates, street addresses, DNIs and the handling notaría or court (rules first,
optional LLM for prose), merges duplicates across sources, ranks leads by tier and a death-date clock, and delivers a
worklist. It also prepares what a property-registry request needs (street, number, postal code, municipality, or DNI), and
logs outreach and outcomes. Uncommitted work this sprint adds an obituary-to-notice link, a registry-result log that will
measure how often a deceased person actually owns property, per-lead dossiers and run-health reports.

## Traction (measured only)

| Fact | Evidence |
|---|---|
| A national 90-day run produced **2,819 leads** from 11 sources | pipeline run; recounted on a DB snapshot |
| Notarial notices: **836** found → **696** named → **~139** with name and street → **118** with name and DNI | project run (snapshot recount: 120 and 87) |
| **~1,527** obituary leads with a city; none has a street or DNI | project run |
| Notice → postal code resolved for **101 of 201** street leads (79 at portal level) after a capped run | snapshot copy |
| The notaría or court that handles the case is identified on **100%** of notarial and judicial leads; court phone on 91% of judicial leads | snapshot |
| Public-data only; tests exist for most modules (`tests/unit`) | repo; I did not run them for this note |

That is the whole of it. **There are no users beyond one pilot agent, no outreach logged, no listing and no sale.**

## What the data shows about limits

- In Aragón only **~6 leads per quarter** have name + street, and **0 have a DNI**; the national average is ~2.7 per province.
- Notices appear **months** after death (median ~4–6 months on my recount; the project's figure is ~21 of 277 dated notices
  within 90 days; the two definitions are not yet reconciled).
- Heir phone numbers are not obtainable from public data (~0% measured); the realistic routes are the notaría and a letter.

## Risks

1. **Value unproven.** Nobody has measured how many leads involve property the deceased owned, whether heirs can be reached,
   or whether they want to sell. The impact model (`impact_model.xlsx`) shows the agent loses money in the conservative case
   and earns a few hundred euros a quarter in the base case at Zaragoza volume; it is dominated by unmeasured rates.
2. **Volume.** Six actionable leads per quarter is too few for a single-city business; the product depends on widening
   sources or territory, which is not yet demonstrated.
3. **Data quality.** Extraction has not been audited against the notices; some death dates are implausible (83 of 328 dated
   notarial leads are more than 5 years before publication).
4. **Source fragility.** Scrapers depend on third-party sites that block or change; one source (Rememori) returned 403 in the
   run, another timed out. Health reporting is in development.
5. **Personal data.** The system stores names, DNIs and addresses of deceased people and their relatives. A legitimate-interest
   assessment draft exists in `docs/`; it has not been independently reviewed. Legal review is needed before scale. This note
   makes no legal assessment.
6. **Concentration.** One developer, one pilot customer, one local market.

## What a grant would fund (suggested; not a commitment)

A 12-week pilot as in `docs/PILOT_PLAYBOOK.md`: ownership calibration on ~30 registry checks (≈€270–720 at the agent's stated
€9–24 fee, **unverified**), a parser accuracy audit, and a go/no-go decision against thresholds fixed in advance.
The pilot's first deliverable is a measured ownership rate with an interval; the product's case stands or falls on it.
