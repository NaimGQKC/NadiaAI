# Data dictionary — `leads` and related tables

Source of truth: `merge.LEADS_SCHEMA_SQL` + `merge._LEADS_MIGRATIONS` + `db.SCHEMA_SQL`, checked against a
read-only copy of a national run: `scratch_v4.db`, 2,819 leads, built 2026-12-17. **No names, DNIs or addresses
appear in this document** — only counts.

Fill rate = non-null and non-empty (for JSON list columns: not `[]`; for numeric columns: not NULL). Cohorts:
**BOE-N** 836 notarial leads · **TEJU** 377 judicial leads · **obits** 1,527 (Defunciones 1,348, Esquelas 125,
Heraldo 53, iEsquelas 1) · **other** 79 (Traspasos 58, BOA-JD 11, BOE-V.B 5, BORME-I 3, Tablón 2).
Fill rates describe *this snapshot*, with the window mismatch described in PRODUCT.md §5 (BOE-N 90 days; TEJU 10 days;
obituaries ~2 weeks).

## 1. `leads` — columns in the snapshot (50)

| Column | Type | Meaning | Filled: all / BOE-N / TEJU / obits / other | Source | Notes |
|---|---|---|---|---|---|
| `id` | INTEGER PK | Lead id. Stable within one DB; not stable across rebuilds. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge | Used as `lead_id` everywhere. |
| `causante_norm` | TEXT | Lower-case, accent-stripped, honorific-stripped name. Merge key for de-duplication. | 1913 (68%) / 92 (11%) / 249 (66%) / 1500 (98%) / 72 (91%) | merge.normalize_name | Derived. **Only set when the lead is created with a name.** The notarial backfill later fills `causante` on ~695 BOE-N leads without updating this column (92 of 696 named BOE-N leads have it), so name-based de-duplication cannot match those leads. |
| `ref_catastral` | TEXT | Referencia catastral, **merge-key copy**. | 0 / 0 / 0 / 0 / 0 | merge | Duplicate of `referencia_catastral`; both 0%. |
| `address_norm` | TEXT | Normalised street (type prefix removed). Merge key. | 201 (7%) / 142 (17%) / 0 / 0 / 59 (75%) | merge.normalize_address | Derived. |
| `causante` | TEXT | Name of the deceased (or, for Traspasos/BORME, the business/company). | 2541 (90%) / 696 (83%) / 273 (72%) / 1500 (98%) / 72 (91%) | Title regex (BOE-N), DESTINATARIOS block (TEJU), obituary page; junk dropped by `is_valid_person_name` | Not verified against the notice. Obituary sources: the person; edict sources: the estate. |
| `direccion` | TEXT | Street address of the deceased's last domicile / the property, as text ("Calle X 12, 3º B"). | 201 (7%) / 142 (17%) / 0 / 0 / 59 (75%) | `utils/edict_parse` from notice body; Traspasos listing; Catastro if an RC resolves | A **domicile is not proof of a property**. 100% of BOE-N hits here come from regex on the notice; recall unaudited. |
| `localidad` | TEXT | City/municipality. BOE-N: city of the notary; obituaries: municipality shown by the site. | 2810 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 70 (89%) | Scrapers | BOE-N value is the notary's city, which is normally but not always the deceased's domicile. |
| `fecha_fallecimiento` | TEXT | Death date as the scraper read it (ISO). | 706 (25%) / 328 (39%) / 0 / 375 (25%) / 3 (4%) | BOE-N body parse, Heraldo, a few others | Raw field; `date_of_death` is the resolved one. |
| `fecha_nacimiento` | TEXT | Birth date. | 3 (0%) / 0 / 0 / 0 / 3 (4%) | Rare (BOA) | Practically unused. |
| `lugar_nacimiento` | TEXT | Birth place. | 3 (0%) / 0 / 0 / 0 / 3 (4%) | Rare (BOA) | Practically unused. |
| `lugar_fallecimiento` | TEXT | Intended: place of death. | 380 (13%) / 0 / 377 (100%) / 1 (0%) / 2 (3%) | BOE-TEJU | **Misnamed in practice:** on all 377 TEJU leads it holds the **court's city** (e.g. Barcelona, Madrid), not where anybody died. |
| `referencia_catastral` | TEXT | Referencia catastral (20 chars) of the property. | 0 / 0 / 0 / 0 / 0 | Catastro lookup from an address | **0% filled.** The address→RC step resolved nothing on the snapshot. |
| `m2` | REAL | Built area (m²). | 0 / 0 / 0 / 0 / 0 | Catastro | 0%. |
| `year_built` | INTEGER | Year built. | 0 / 0 / 0 / 0 / 0 | Catastro | 0%. |
| `use_class` | TEXT | Catastro use class (Residencial, …). | 0 / 0 / 0 / 0 / 0 | Catastro | 0%. |
| `neighborhood` | TEXT | Barrio. | 0 / 0 / 0 / 0 / 0 | Catastro | 0%. |
| `tier` | TEXT | A/B/C/X. See PRODUCT.md §2.1. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge.compute_tier | Name+street only; DNI ignored. |
| `outreach_allowed` | INTEGER | 1 = outreach permitted by pipeline rule; 0 = Tier-X distress source. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge.compute_outreach | 1 on every lead in the snapshot; not a compliance determination. |
| `outreach_notes` | TEXT | Free-text reason, set for B2B leads only. | 61 (2%) / 0 / 0 / 0 / 61 (77%) | merge | 61 = 58 Traspasos + 3 BORME. |
| `date_of_death` | TEXT | **Resolved** date of death used by the clock: explicit death date, else `fecha_fallecimiento`, else (obituaries) publication date. | 1841 (65%) / 328 (39%) / 0 / 1510 (99%) / 3 (4%) | merge._resolve_date_of_death | For 1,348 Defunciones leads this is the **scrape date**, not a death date. BOE-N values include implausible years. |
| `days_since_death` | INTEGER | Days from `date_of_death` to the pipeline run. Recomputed every run. | 1841 (65%) / 328 (39%) / 0 / 1510 (99%) / 3 (4%) | merge | Max 32,101 in the snapshot (bad dates). |
| `urgency_phase` | TEXT | monitoring (≤90) / high_motivation (91–150) / urgent_distress (>150). | 1842 (65%) / 329 (39%) / 0 / 1510 (99%) / 3 (4%) | merge.compute_urgency_phase | Blank when no date. |
| `tax_deadline` | TEXT | `date_of_death` + 180 days (ISO). | 1842 (65%) / 329 (39%) / 0 / 1510 (99%) / 3 (4%) | merge.compute_tax_deadline | The 180-day rule is the code's. |
| `heir_names_json` | TEXT (JSON list) | Names of heirs/parties. `[]` when none. | 55 (2%) / 2 (0%) / 41 (11%) / 12 (1%) / 0 | Heraldo "apenados" parser, TEJU DESTINATARIOS, optional LLM extraction | Counted as filled when not `[]`. 55 leads. |
| `heir_name` | TEXT | First heir (principal). | 55 (2%) / 2 (0%) / 41 (11%) / 12 (1%) / 0 | Same | Mirror of `heir_names_json[0]`. |
| `social_profile_url` | TEXT | Social profile of an heir. | 0 / 0 / 0 / 0 / 0 | Phantombuster path | 0%; unused. |
| `contact_phone` | TEXT | Phone of the handling **office** (court for TEJU; notaría for BOE-N if resolved). | 342 (12%) / 0 / 342 (91%) / 0 / 0 | `edict_parse`, `enrich_contact.resolve_office_phones` | **Not an heir's phone.** 342 = TEJU courts. BOE-N notaría phones: 0 (not run). |
| `contact_email` | TEXT | Email of the handling office. | 336 (12%) / 0 / 336 (89%) / 0 / 0 | `edict_parse` | Same caveat. 336 TEJU. |
| `contact_profile_url` | TEXT | Public profile URL of a contact. | 0 / 0 / 0 / 0 / 0 | `enrich_contact` | 0%; heir web search is off (measured ~0%). |
| `contact_source_url` | TEXT | Citation for the contact. | 1214 (43%) / 836 (100%) / 377 (100%) / 0 / 1 (1%) | `enrich_contact` | Populated on 1,214 leads (office path). |
| `contact_confidence` | TEXT | high/medium/low. | 1214 (43%) / 836 (100%) / 377 (100%) / 0 / 1 (1%) | enrich_contact | In the snapshot the only non-empty value is `oficina`, i.e. the field is reused as a source tag. |
| `contact_source` | TEXT | Where the contact came from: `notaria` / `juzgado`. | 1218 (43%) / 836 (100%) / 377 (100%) / 0 / 5 (6%) | edict_parse | Office, not person. 836 `notaria` + 382 `juzgado`. |
| `contact_enriched_at` | TEXT | When contact discovery ran. | 0 / 0 / 0 / 0 / 0 | enrich_contact | 0%. |
| `sources` | TEXT (JSON list) | Labels of every source that contributed (e.g. `["Defunciones","Esquelas"]`). | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge | 221 leads have ≥2 sources. |
| `source_urls` | TEXT (JSON list) | URLs of the originating notices. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge | 100%. Needed to audit any extracted field. |
| `first_seen_at` | TEXT | Row creation time (UTC). | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | SQLite default | All rows share one timestamp in the snapshot (bulk load); useless as a freshness signal there. |
| `last_updated_at` | TEXT | Last merge/update time. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge | Same caveat. |
| `subasta_activa` | TEXT | Property appears in an active BOE auction. | 0 / 0 / 0 / 0 / 0 | enrichment (needs RC or address match) | 0%. |
| `obras_recientes` | TEXT | Recent building permit at the address. | 0 / 0 / 0 / 0 / 0 | enrichment (Zaragoza open data) | 0%. |
| `nif` | TEXT | DNI/NIE of the **deceased**. | 87 (3%) / 87 (10%) / 0 / 0 / 0 | `edict_parse` (name must match the deceased, to avoid the requester's) | 87 BOE-N leads; all 87 are full 8-digit+letter DNIs. TEJU partial NIFs are not stored. **Sensitive; do not export beyond the agent.** |
| `valor_tasacion` | REAL | Appraised auction value. | 0 / 0 / 0 / 0 / 0 | enrichment_subastas | 0%. |
| `procedimiento` | TEXT | Court/notarial procedure number ("123/2025"). | 401 (14%) / 24 (3%) / 377 (100%) / 0 / 0 | `edict_parse` | 401: 377 TEJU + 24 BOE-N. |
| `subsource` | TEXT | Source code: BOE-N, BOE-TEJU, BOE-V.B, BOA-JD, Tablón, BORME-I, Defunciones, Esquelas, Heraldo, iEsquelas, Traspasos. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | merge.SUBSOURCE_CODES | Set at creation from the first source; merged leads keep the first. |
| `juzgado` | TEXT | Handling office: **notaría** (BOE-N), **court** (TEJU). | 1215 (43%) / 836 (100%) / 377 (100%) / 0 / 2 (3%) | Notice header | Despite the name, it is a notary for 836 leads. |
| `kanban_status` | TEXT | Dashboard column: new_to_call, tax_followup, urgent, signed. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | Dashboard | All `new_to_call` — nobody has used the board in the snapshot. |
| `estado` | TEXT | Agent status (Nuevo, En seguimiento, Firmado…). | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | Dashboard / sheet | All `Nuevo`. |
| `notas` | TEXT | Agent free text. | 0 / 0 / 0 / 0 / 0 | Dashboard | 0%. |
| `region` | TEXT | Province (rolled up from municipality via INE data). | 2810 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 70 (89%) | merge.region_for_record, `utils/geo` | 9 blank. Aragón = Zaragoza, Huesca, Teruel. |
| `ai_extraction_done` | INTEGER | 1 once the LLM heir-extraction pass ran on the lead. | 2819 (100%) / 836 (100%) / 377 (100%) / 1527 (100%) / 79 (100%) | `utils/extraction` | 0 on every lead: the LLM step was not run for the snapshot. |
| `edict_window_days` | INTEGER | Days left in a 30-day window from edict publication (≤0 = closed). | 0 / 0 / 0 / 0 / 0 | merge.recompute_edict_windows | Empty in the snapshot; computed at pipeline start. |

### Overlapping / confusing columns

| Pair | What actually differs |
|---|---|
| `ref_catastral` vs `referencia_catastral` | Same value twice: merge key vs display. Both 0%. |
| `fecha_fallecimiento` vs `date_of_death` | Raw vs resolved. For obituaries the resolved one falls back to the publication date, so 1,510 `date_of_death` vs 706 `fecha_fallecimiento`. Use `date_of_death` only with the Defunciones caveat. |
| `heir_name` vs `heir_names_json` | Same data, first element vs list. |
| `estado` vs `kanban_status` vs `outreach_log.outcome` | Three separate "status" notions (agent label, board column, outreach funnel). None is populated in the snapshot. |
| `contact_*` vs `juzgado` | `juzgado` is the office's name; `contact_phone/email` are the office's phone/email. None is an heir's contact. |
| `localidad` vs `region` | City/municipality vs province. For BOE-N, `localidad` is the *notary's* city. |

## 2. Columns added by later migrations (not in `scratch_v4.db`)

| Column | Meaning | Fill, where I could measure |
|---|---|---|
| `edict_parse_v` | Version of the notarial parser that last read the lead (re-read once per version). | 0 on every row of `v4_cp_copy.db`. |
| `edict_parse_attempts` | Failed document fetches; parked after 3. | Not measurable on the copies. |
| `codigo_postal` | Postal code for the street address (CartoCiudad/Nominatim, or written in the notice). | `v4_cp_copy.db`: **101 of 201** street leads after a capped backfill. |
| `cp_confidence` | `exact_number` (portal found), `street_only` (a street-level CP; long streets span several), `source_text` (CP printed in the notice). | 79 `exact_number`, 22 `street_only` of those 101. A separate 6-case Aragón test returned `exact_number` 6/6 (n=6; not a rate). |
| `address_check` | Does the street address exist in the Catastro, and is it precise enough for a nota simple? `verified`, `single`, `ambiguous`, `needs_unit`, `unit_not_found`, `number_not_found`, `street_not_found`, `not_covered` (Navarra, País Vasco) or `unresolved`; empty = not checked yet. See `utils/address_check.py`. | New column; see the module for definitions. |
| `address_check_detail` | What was found: the matching flat(s), number of homes, or nearest real numbers. | New column. |
| `address_refs` | JSON list of 20-character cadastral references of the matching flat(s). | New column. |
| `address_checked_for` | Address the verdict applies to; a changed address is checked again. | New column (internal). |
| `obit_confirmed` | **IN DEVELOPMENT** (uncommitted `linking.py`): edict lead confirmed by a matching obituary. | – |
| `expected_edict_window` | **IN DEVELOPMENT:** "start/end" ISO window in which an obituary lead's edict is expected. | – |

## 3. Other tables

| Table | Rows in snapshot | Purpose and caveats |
|---|---|---|
| `edicts` | 3,155 | One row per scraped notice: `source`, `source_id` (unique together), `edict_type`, `published_at`, `source_url`, `address`, `referencia_catastral`, `ingested_at`. `published_at` is the **BOE issue date** for BOE-N and the **scrape time** for Defunciones. Edict types: declaracion_herederos_abintestato 839, defuncion_esquela 1,746, inheritance_lead 397, esquela_prensa 53, traspaso_negocio 78, disolucion_borme 31, sucesion_legal_boa 11. |
| `lead_edicts` | 3,155 | Lead ↔ edict link (many edicts can merge into one lead; 221 leads have ≥2 sources). |
| `edict_persons` | 2,279 (2,277 causante, 2 petitioner) | Names with `expires_at` = now + 24 months (`PERSON_TTL_DAYS=730`). `purge_expired_persons` runs at pipeline start. **I found no code that purges `leads.causante`, `leads.nif` or `heir_names_json`; the TTL applies to this table only.** |
| `parcels` | 0 | Catastro cache keyed by RC. Empty because no RC resolved. |
| `outreach_log` | 0 | One row per outreach attempt: `lead_id`, `channel` (call/whatsapp/letter), `tipo`, `legal_basis`, `notes`, `created_at`, `outcome` (pending, no_answer, not_interested, interested, listed, opted_out), `outcome_at`. No ownership or registry field. |
| `suppression_list` | not in snapshot | Normalised names/phones/emails never to contact; written automatically on `opted_out`. |
| `tenants` | not in snapshot | Agent territories (`territory_json`), for multi-agent filtering. |
| `enrichment_subastas`, `enrichment_obras` | not in snapshot | Auction and building-permit context used to set `subasta_activa` / `obras_recientes`. |
| `postal_cache` | separate file `postal_cache.sqlite` | Cache of postal-code lookups, negatives included (30-day TTL; hits 365 days). |
| `lead_links` | **IN DEVELOPMENT** (uncommitted `linking.py`) | `lead_id` (obituary), `linked_lead_id` (edict), `score`, `tier` (exact/probable/weak), `reason`. |
| `registry_checks` | **IN DEVELOPMENT** (uncommitted `registry_checks.py`) | One row per registry lookup: `lead_id`, `route` (persona/finca/catastral/otra), `checked_at`, `cost_eur`, `result` (owner_confirmed/owner_other/no_property/not_found), `owner_name`, `share`, `property_description`, `referencia_catastral`, `notes`. |

## 4. Sensitive fields

`causante`, `heir_names_json`, `nif` (full DNIs on 87 leads), `direccion`, `contact_*` identify or locate people.
`nif` is the highest-risk column: keep it out of exports shared beyond the agent, out of screenshots and out of
issue trackers. This is a data-handling note, not a legal assessment.
