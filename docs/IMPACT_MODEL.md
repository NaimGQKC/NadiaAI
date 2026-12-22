# Impact model

Companion to `docs/impact_model.xlsx` (sheets: **Inputs**, **Model**, **Sensitivity**, **Unmeasured**; 229 live formulas,
recalculated in LibreOffice and checked against an independent Python calculation — all 3 scenarios match to the cent).
Change only the yellow cells on **Inputs**.

This is a bounding exercise, not a forecast. **Exactly one input is measured** (the conservative lead count). Every rate
between "lead" and "sale" is an assumption. Treat the outputs as "what the pilot has to show", nothing more.

## 1. What is modelled

One quarter. Unit = an **eligible lead**: a deceased person with a name **and** a street or a DNI/NIE, in Aragón — the only
leads that can go through a registry (nota simple) check today. Obituary-only and name-only leads are excluded because there
is no verified route from them to a property (≈1,500 obituary leads per snapshot, 0 with a street or DNI).

Chain: eligible leads → registry checks (cost) → owner confirmed → heir reached → sell intent → mandate with this agent →
closed sale → commission. Agent pays registry fees and a per-lead platform price; the platform pays its own cost per lead.

## 2. Inputs

Status: **M** measured · **U** user-stated, unverified · **A** assumption.

| Input | Conservative | Base | Optimistic | Status |
|---|---|---|---|---|
| Eligible leads per quarter, Aragón | 6 | 12 | 30 | Conservative **M** (6 BOE-N leads with name+street in a 90-day window: 4 Zaragoza prov., 2 Huesca, 0 Teruel). Base ×2, Optimistic ×5 are **A**: they require the in-development linking/address work to pay off, which is not demonstrated. |
| Registry checks per eligible lead | 1.5 | 1 | 1 | A |
| Cost per registry check | €24 | €16.50 | €9 | **U**, unverified (agent's €9–24) |
| Ownership rate (checked lead → residential property in the deceased's/heirs' name) | 30% | 50% | 65% | **A — unmeasured** |
| Contact rate (owner-confirmed → heir or representative reached) | 40% | 55% | 70% | **A — unmeasured** |
| Sell intent among those reached | 20% | 35% | 50% | **A — unmeasured** |
| Mandate rate among sell-intent heirs | 15% | 25% | 35% | **A — unmeasured** |
| Mandate → closed sale | 70% | 80% | 85% | A |
| Commission to the agent per sale (net of split) | €3,000 | €4,500 | €6,000 | A — agent to replace |
| Price per lead charged to the agent | €15 | €25 | €40 | A — no pricing validated |
| Platform cost per lead | €2 | €1 | €0.50 | A — unmeasured, excludes developer time |

## 3. Results per quarter (recalculated values)

| | Conservative | Base | Optimistic |
|---|---|---|---|
| Registry checks / spend | 9 / €216 | 12 / €198 | 30 / €270 |
| Owner-confirmed leads | 1.8 | 6.0 | 19.5 |
| Heirs reached | 0.72 | 3.3 | 13.7 |
| Heirs with sell intent | 0.14 | 1.16 | 6.8 |
| Mandates signed | 0.02 | 0.29 | 2.4 |
| **Closed sales / quarter** | **0.015** | **0.23** | **2.03** |
| Closed sales / year | 0.06 | 0.92 | 8.1 |
| P(≥1 closed sale in a 12-week pilot)* | 1.5% | 21% | 87% |
| Gross commission | €45 | €1,040 | €12,183 |
| Platform fees paid by agent | €90 | €300 | €1,200 |
| **Agent net value / quarter** | **−€261** | **+€542** | **+€10,713** |
| Agent net value per eligible lead | −€43 | +€45 | +€357 |
| Platform margin / quarter (excl. developer time) | €78 | €288 | €1,185 |
| Break-even commission per sale | €20,238 | €2,156 | €724 |
| Break-even mandate rate | >100% (never) | 12% | 4.2% |

\*Poisson, 1 − e^(−sales per quarter). Ignores sale lag: sales follow the notice by months, so a 12-week pilot mostly
measures the front of the funnel.

What this says, bluntly:

- At the **measured** lead volume (6 per quarter) the agent loses money in the conservative case and the best case with
  base rates earns a few hundred euros a quarter. A Zaragoza-only service is not a business on these numbers.
- The result is dominated by **lead volume and the four unmeasured rates**, not by registry fees (the whole registry bill
  is €200–270 a quarter).
- The platform's own margin is tens to low thousands of euros per quarter before any developer time.
- For comparison (**M**): nationwide there are ~139 name+street leads per 90 days; across 52 provinces that is ≈2.7 per
  province per quarter. Zaragoza's 6 is above average, so the same product sold to other provinces looks no better.

## 4. Sensitivity (Base scenario; all live in the spreadsheet)

**Table 1 — agent net value / quarter, ownership rate × mandate rate** (excerpt):

| Ownership \ mandate | 10% | 15% | 25% | 35% | 50% |
|---|---|---|---|---|---|
| 20% | −€332 | −€249 | −€82 | +€84 | +€334 |
| 30% | −€249 | −€124 | +€126 | +€375 | +€749 |
| 50% | −€82 | +€126 | **+€542** | +€957 | +€1,581 |
| 65% | +€43 | +€313 | +€853 | +€1,394 | +€2,205 |

**Table 5 — one-at-a-time swing**: Base with a single input moved to its conservative or optimistic value
(agent net / quarter; base = €542):

| Input | @ conservative | @ optimistic | Swing |
|---|---|---|---|
| Eligible leads | €271 | €1,354 | €1,083 |
| Sell-intent rate | €96 | €987 | €891 |
| Mandate rate | €126 | €957 | €832 |
| Ownership rate | €126 | €853 | €728 |
| Commission per sale | €195 | €888 | €693 |
| Contact rate | €258 | €825 | €567 |
| Sale completion | €412 | €607 | €195 |
| Cost per registry check | €452 | €632 | €180 |
| Checks per lead | €443 | €542 | €99 |
| Price per lead (negative: higher price is a cost to the agent) | €662 | €362 | −€300 |

Reading it: **sell intent, mandate rate and ownership rate each move the result more than the registry fee does.**
Spending on registry checks is cheap relative to what an owner-confirmed lead is worth *if* the downstream rates hold;
it is wasted if ownership is low. That is why the pilot measures ownership first (PILOT_PLAYBOOK §5–6).
Tables 2–4 in the sheet cover leads × commission, sales/year by leads × ownership, and platform margin by price × volume.

## 5. **WHAT IS UNMEASURED**

**Everything below is a guess in the model today.** The pilot exists to replace each with a count.

| # | Unmeasured | Why it matters |
|---|---|---|
| 1 | **Ownership rate** — share of eligible leads where a registry check finds a residential property in the deceased's or heirs' name | Multiplies everything. A last domicile can be rented, sold, already in the heirs' names, or non-residential. |
| 2 | **Contact rate** — whether heirs can be reached (letter delivered, notaría forwards, phone) | Heir phone coverage measured ~0%; postal and notarial routes are untested. |
| 3 | **Sell-intent rate** and timing | Many inherited homes are kept, rented or disputed. "3–18 months to market" (README) is unverified. |
| 4 | **Mandate rate** vs other agents | No competitive data. |
| 5 | **Completion rate and lag** | Sales trail the notice by months. |
| 6 | **Registry fees and turnaround** | €9–24 is user-stated; a by-person search may cost more than one fee per lead. |
| 7 | **Eligible-lead volume over time** — one 90-day snapshot; seasonality, parser changes and source outages unknown | The strongest driver in Table 5. |
| 8 | **Parser recall/precision** — how many street/DNI details in notices the parser misses or gets wrong | Changes the lead count in either direction. Not audited. |
| 9 | **Death-date accuracy** — in the snapshot 83 of 328 dated BOE-N leads show a death more than 5 years before publication | Affects the clock, not the model rates; some are probably parse errors. |
| 10 | **Obituary-lead economics** — excluded because no route to ownership is verified | Could be the largest pool (≈1,500 per snapshot) or worth nothing. |
| 11 | **Platform cost per lead** — excludes developer time | Platform margin figures are upper bounds. |
| 12 | **Willingness to pay** — no customer has paid | Price is a placeholder. |
| 13 | **Counterfactual** — leads the agent would have found anyway | Attribution. |

Also unreconciled: the project's national funnel figures (~139 name+street, 118 name+DNI) vs my recount on the snapshot
(120 and 87); and the project's "21 of 277 dated notices within 90 days" vs my 86 of 328 / 29 of 328 depending on definition
(PRODUCT.md §4). These do not change the Aragón figure (6) but they should be reconciled before external use.

## 6. How to update

1. After week 0 of the pilot, replace commission, completion and price with the agent's real numbers.
2. After the ownership calibration (week 6), replace the ownership row with the measured rate and interval; keep the
   other rows as assumptions.
3. At week 12, replace contact, sell-intent and mandate with measured ratios (note the tiny n and report intervals); re-read
   the break-even rows. If break-even commission exceeds the agent's real commission, the workflow does not pay at that volume.
