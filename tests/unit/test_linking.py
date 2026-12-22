"""Tests for the early-signal linker (obituary <-> BOE-N/Tablón edict). Synthetic data only."""

import json
import random
import sqlite3
from datetime import date

import pytest

from nadia_ai.linking import (
    TIER_EXACT,
    TIER_PROBABLE,
    TIER_WEAK,
    classify_tier,
    date_check,
    format_edict_window,
    geo_match,
    lag_percentiles,
    name_match,
    name_tokens,
    pick_lag_window,
    run_linking,
)
from nadia_ai.merge import init_leads_schema

TODAY = date(2027, 1, 20)


# ── name normalisation ─────────────────────────────────────────────


class TestNameTokens:
    def test_accents_case_honorific(self):
        assert name_tokens("Doña ÁNGELA Zuñiga Pérez") == ("angela", "zuniga", "perez")

    def test_surname_comma_form_is_reordered(self):
        assert name_tokens("Zuñiga Pérez, Ángela") == ("angela", "zuniga", "perez")

    @pytest.mark.parametrize("raw", ["Mª Carmen Ibarra Soto", "M.ª Carmen Ibarra Soto",
                                      "Ma. Carmen Ibarra Soto", "María Carmen Ibarra Soto"])
    def test_maria_abbreviations(self, raw):
        assert name_tokens(raw) == ("maria", "carmen", "ibarra", "soto")

    def test_particles_and_compound_surnames(self):
        assert name_tokens("José de la Fuente-Ibarra") == ("jose", "fuente", "ibarra")

    def test_nickname(self):
        assert name_tokens("Paco Ibarra Soto") == name_tokens("Francisco Ibarra Soto")

    def test_empty(self):
        assert name_tokens(None) == () and name_tokens("") == ()


class TestNameMatch:
    def test_exact(self):
        t = name_tokens("Ángela Zuñiga Pérez")
        assert name_match(t, name_tokens("angela zuniga perez")) == (1.0, "exact")

    def test_surname_order_variant(self):
        r = name_match(name_tokens("Ángela Zuñiga Pérez"), name_tokens("Zuñiga Pérez Ángela"))
        assert r == (0.92, "surname_order")

    def test_dropped_second_given_name(self):
        r = name_match(name_tokens("Mª Carmen Ibarra Soto"), name_tokens("Carmen Ibarra Soto"))
        assert r == (0.88, "given_name_dropped")

    def test_subset_missing_second_surname_is_weaker(self):
        r = name_match(name_tokens("Luis Ibarra Soto"), name_tokens("Luis Ibarra"))
        assert r is not None and r[0] <= 0.5  # given+1 surname only: partial

    def test_subset_three_tokens(self):
        r = name_match(name_tokens("Juan Ibarra Soto"), name_tokens("Juan Manuel Ibarra Soto"))
        assert r == (0.80, "subset")

    def test_typo(self):
        r = name_match(name_tokens("Ángela Zuniga Perez"), name_tokens("Ángela Zunigaa Perez"))
        assert r == (0.78, "typo")

    def test_different_people(self):
        a, b = name_tokens("Ángela Zuñiga Pérez"), name_tokens("Rosa Zuñiga Pérez")
        assert name_match(a, b) is None

    def test_repeated_surname_not_collapsed(self):
        # "Gómez Gómez" must not behave like a single-surname subset of "Gómez Ibarra"
        a, b = name_tokens("Pablo Gomez Gomez"), name_tokens("Pablo Gomez Ibarra")
        assert name_match(a, b) is None


# ── geo / date / tier rules ────────────────────────────────────────


class TestGeoAndDate:
    def test_geo(self):
        a = frozenset({"zaragoza"})
        assert geo_match("Zaragoza", a, "Zaragoza", a) == "same_municipality"
        assert geo_match("Zaragoza", a, "Zaragoza", frozenset({"calatayud"})) == "same_province"
        assert geo_match("Zaragoza", a, "Huesca", a) == "mismatch"
        assert geo_match(None, a, "Zaragoza", a) == "same_municipality_unverified"
        assert geo_match(None, a, None, frozenset({"x" * 4})) == "unknown"

    def test_date_check(self):
        d = date(2026, 6, 1)
        assert date_check(d, date(2026, 6, 3), None)[0] == "match"
        assert date_check(d, date(2026, 6, 9), None)[0] == "near"
        assert date_check(d, date(2026, 6, 25), None)[0] == "far"
        assert date_check(d, date(2026, 8, 1), None)[0] == "reject"
        assert date_check(d, None, date(2026, 10, 1))[0] == "plausible"
        assert date_check(d, None, date(2026, 5, 1))[0] == "reject"  # edict before death
        assert date_check(d, None, date(2031, 1, 1))[0] == "implausible"
        assert date_check(None, None, date(2026, 10, 1))[0] == "unknown"

    def test_tier_rules(self):
        assert classify_tier(1.0, "same_municipality", "match", 2) == TIER_EXACT
        assert classify_tier(0.92, "same_municipality", "match", 1) == TIER_EXACT
        # very common name (distinct=0) can never be exact
        assert classify_tier(1.0, "same_municipality", "match", 0) == TIER_PROBABLE
        assert classify_tier(1.0, "same_province", "match", 0) == TIER_WEAK
        assert classify_tier(0.8, "same_municipality", "match", 1) == TIER_PROBABLE
        assert classify_tier(0.8, "same_province", "near", 1) == TIER_PROBABLE
        assert classify_tier(1.0, "same_municipality", "plausible", 2) == TIER_PROBABLE
        assert classify_tier(1.0, "same_municipality", "plausible", 1) == TIER_WEAK
        assert classify_tier(1.0, "same_municipality", "far", 2) == TIER_WEAK
        assert classify_tier(1.0, "same_municipality", "unknown", 2) == TIER_WEAK
        # gates
        assert classify_tier(1.0, "mismatch", "match", 2) is None
        assert classify_tier(1.0, "same_municipality", "reject", 2) is None
        assert classify_tier(0.5, "same_province", "match", 2) is None


# ── DB integration ─────────────────────────────────────────────────


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE edicts (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, source_id TEXT,"
        " published_at TEXT)"
    )
    init_leads_schema(c)
    return c


def _lead(c, name, loc, region, dod, sources, heirs=None, first_seen="2027-01-10 08:00:00"):
    cur = c.execute(
        "INSERT INTO leads (causante, localidad, region, date_of_death, sources, first_seen_at,"
        " heir_names_json, heir_name) VALUES (?,?,?,?,?,?,?,?)",
        (name, loc, region, dod, json.dumps(sources), first_seen,
         json.dumps(heirs or []), (heirs or [""])[0]),
    )
    return cur.lastrowid


def _edict_for(c, lead_id, published, source="boe_n"):
    cur = c.execute(
        "INSERT INTO edicts (source, source_id, published_at) VALUES (?,?,?)",
        (source, f"S{lead_id}", f"{published}T10:00:00+00:00"),
    )
    c.execute("INSERT INTO lead_edicts (lead_id, edict_id) VALUES (?,?)", (lead_id, cur.lastrowid))


OBIT = ["Heraldo"]
EDICT = ["BOE Notarial"]


def _links(c):
    return {(r["lead_id"], r["linked_lead_id"]): r for r in c.execute("SELECT * FROM lead_links")}


class TestRunLinking:
    def test_exact_link_applies_dod_heirs_and_confirms(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT,
                  heirs=["Rosa Quiroga", "Pablo Quiroga"])
        e = _lead(conn, "Zuñiga Pérez Angela", "Zaragoza", "Zaragoza", "2026-09-11", EDICT)
        conn.execute("UPDATE leads SET date_of_death = '' WHERE id = ?", (e,))  # edict lacks DoD
        _edict_for(conn, e, "2027-01-05")
        # DoD missing on the edict -> plausible-lag path; full distinctive name + municipality
        stats = run_linking(conn, today=TODAY)
        link = _links(conn)[(o, e)]
        assert link["tier"] == TIER_PROBABLE  # no edict DoD -> cannot be 'exact'
        assert "surname_order" in link["reason"]
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (e,)).fetchone()
        assert row["date_of_death"] == "2026-09-10"
        assert row["obit_confirmed"] == 1
        assert json.loads(row["heir_names_json"]) == ["Rosa Quiroga", "Pablo Quiroga"]
        assert row["heir_name"] == "Rosa Quiroga"
        assert row["tax_deadline"] == "2027-03-09"
        assert stats["links"] == {"exact": 0, "probable": 1, "weak": 0}
        assert stats["applied"]["dod_copied"] == 1 and stats["applied"]["heirs_copied"] == 1

    def test_exact_tier_with_both_dates(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-11", EDICT)
        _edict_for(conn, e, "2027-01-05")
        run_linking(conn, today=TODAY)
        assert _links(conn)[(o, e)]["tier"] == TIER_EXACT

    def test_existing_edict_values_never_overwritten(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT,
                  heirs=["Rosa Quiroga"])
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-12", EDICT,
                  heirs=["Otro Heredero"])
        _edict_for(conn, e, "2027-01-05")
        run_linking(conn, today=TODAY)
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (e,)).fetchone()
        assert row["date_of_death"] == "2026-09-12"
        assert json.loads(row["heir_names_json"]) == ["Otro Heredero"]
        assert row["obit_confirmed"] == 1
        assert _links(conn)[(o, e)]["tier"] == TIER_EXACT

    def test_weak_link_stored_but_never_applied(self, conn):
        # same name, same province but different municipality, dates 8 days apart + common-ish
        o = _lead(conn, "Ángela Zuñiga Pérez", "Calatayud", "Zaragoza", "2026-09-10", OBIT,
                  heirs=["Rosa Quiroga"])
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-25", EDICT)
        _edict_for(conn, e, "2027-01-05")
        conn.execute("UPDATE leads SET date_of_death = '' WHERE id = ?", (e,))
        run_linking(conn, today=TODAY)
        assert _links(conn)[(o, e)]["tier"] == TIER_WEAK
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (e,)).fetchone()
        assert row["obit_confirmed"] == 0
        assert row["date_of_death"] == ""
        assert json.loads(row["heir_names_json"]) == []
        # a weak link does not stop the obit from showing an expected window
        w = conn.execute("SELECT expected_edict_window FROM leads WHERE id = ?", (o,)).fetchone()
        assert w[0] != ""

    def test_different_province_no_link(self, conn):
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        _lead(conn, "Angela Zuniga Perez", "Gijón", "Asturias", "2026-09-10", EDICT)
        assert run_linking(conn, today=TODAY)["links"] == {"exact": 0, "probable": 0, "weak": 0}

    def test_death_date_conflict_no_link(self, conn):
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-03-10", EDICT)
        assert sum(run_linking(conn, today=TODAY)["links"].values()) == 0

    def test_ambiguity_two_edicts_no_link(self, conn):
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-10", EDICT)
        _lead(conn, "Ángela Zuñiga Pérez Ibarra", "Zaragoza", "Zaragoza", "2026-09-11", EDICT)
        stats = run_linking(conn, today=TODAY)
        assert sum(stats["links"].values()) == 0 and stats["ambiguous"] == 1
        assert conn.execute("SELECT COUNT(*) FROM lead_links").fetchone()[0] == 0

    def test_ambiguity_two_obits_one_edict_no_link(self, conn):
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-11", ["Esquelas"])
        _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-10", EDICT)
        assert sum(run_linking(conn, today=TODAY)["links"].values()) == 0

    def test_very_common_name_never_exact(self, conn):
        o = _lead(conn, "José García López", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        e = _lead(conn, "Jose Garcia Lopez", "Zaragoza", "Zaragoza", "2026-09-10", EDICT)
        run_linking(conn, today=TODAY)
        assert _links(conn)[(o, e)]["tier"] == TIER_PROBABLE

    def test_obit_without_death_date_is_weak(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "", OBIT)
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-10", EDICT)
        run_linking(conn, today=TODAY)
        assert _links(conn)[(o, e)]["tier"] == TIER_WEAK

    def test_idempotent_and_link_withdrawn_on_new_ambiguity(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-09-10", EDICT)
        run_linking(conn, today=TODAY)
        created = _links(conn)[(o, e)]["created_at"]
        run_linking(conn, today=TODAY)
        assert len(_links(conn)) == 1 and _links(conn)[(o, e)]["created_at"] == created
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-11", ["Esquelas"])
        stats = run_linking(conn, today=TODAY)
        assert len(_links(conn)) == 0 and stats["links_removed"] == 1

    def test_non_person_and_other_kinds_ignored(self, conn):
        _lead(conn, "Se traspasa panadería en Caspe", "Zaragoza", "Zaragoza", "",
              ["Traspasos Aragón"])
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", ["BOE (TEJU)"])
        _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-09-10", OBIT)
        stats = run_linking(conn, today=TODAY)
        assert stats["edict_leads"] == 0 and stats["obit_leads"] == 1


class TestExpectedWindow:
    def test_window_set_for_unlinked_obit_and_cleared_when_linked(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2026-12-15", OBIT)
        run_linking(conn, today=date(2026, 12, 22))
        w = conn.execute("SELECT expected_edict_window FROM leads WHERE id = ?", (o,)).fetchone()[0]
        assert w == "2027-02-25/2027-06-24"  # +72d .. +191d (default lag P25-P75)
        assert format_edict_window(w) == "feb–jun 2027"
        # the edict shows up -> window cleared
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-12-15", EDICT)
        _edict_for(conn, e, "2027-03-20")
        run_linking(conn, today=date(2027, 3, 21))
        w = conn.execute("SELECT expected_edict_window FROM leads WHERE id = ?", (o,)).fetchone()[0]
        assert w == ""

    def test_old_death_gets_no_window(self, conn):
        o = _lead(conn, "Ángela Zuñiga Pérez", "Zaragoza", "Zaragoza", "2024-01-15", OBIT)
        run_linking(conn, today=date(2026, 12, 22))
        assert conn.execute(
            "SELECT expected_edict_window FROM leads WHERE id = ?", (o,)
        ).fetchone()[0] == ""

    def test_edict_leads_never_get_a_window(self, conn):
        e = _lead(conn, "Angela Zuniga Perez", "Zaragoza", "Zaragoza", "2026-12-15", EDICT)
        run_linking(conn, today=date(2026, 12, 22))
        assert conn.execute(
            "SELECT expected_edict_window FROM leads WHERE id = ?", (e,)
        ).fetchone()[0] == ""

    def test_format_window(self):
        assert format_edict_window("2027-03-01/2027-06-24") == "mar–jun 2027"
        assert format_edict_window("2026-11-20/2027-02-03") == "nov 2026–feb 2027"
        assert format_edict_window("2027-03-01/2027-03-20") == "mar 2027"
        assert format_edict_window("") == "" and format_edict_window("garbage") == ""


class TestLagMeasurement:
    def test_percentiles(self):
        p = lag_percentiles(list(range(0, 101)))
        assert p["n"] == 101 and p["p50"] == 50 and p["p25"] == 25 and p["p90"] == 90

    def test_pick_prefers_linked_then_proxy_then_default(self):
        big = list(range(60, 60 + 40))
        assert pick_lag_window({"linked": big, "edict_only": [1] * 50})[2] == "linked"
        assert pick_lag_window({"linked": [1] * 5, "edict_only": big})[2] == "edict_only"
        assert pick_lag_window({"linked": [], "edict_only": []}) == (72, 191, "default")

    def test_measured_from_linked_pairs_when_enough(self, conn):
        # 31 synthetic pairs, each with a 100-day lag -> window collapses onto 100 days
        rng = random.Random(7)
        for _ in range(31):
            s1, s2 = (
                "".join(rng.choice("bcdfgklmnprstvz") + rng.choice("aeiou") for _ in range(4))
                for _ in range(2)
            )
            name_o = f"Ángela {s1.title()} {s2.title()}"
            _lead(conn, name_o, "Zaragoza", "Zaragoza", "2026-06-01", OBIT)
            e = _lead(conn, name_o.replace("á", "a"), "Zaragoza", "Zaragoza", "2026-06-01", EDICT)
            _edict_for(conn, e, "2026-09-09")
        stats = run_linking(conn, today=date(2026, 12, 22))
        assert stats["lag_basis"] == "linked" and stats["lag_p25_p75"] == (100, 100)


def test_defunciones_scrape_date_is_not_a_death_date(conn):
    """Defunciones stores the scrape date in date_of_death; only fecha_fallecimiento counts."""
    c = conn
    oid = _lead(c, "Ana Beltran Soler", "Telde", "Las Palmas", "2027-01-10", ["Defunciones"])
    eid = _lead(c, "Ana Beltran Soler", "Telde", "Las Palmas", "2027-01-10", ["BOE-N"])
    _edict_for(c, eid, "2027-02-20")
    from nadia_ai.linking import load_people

    obits, _ = load_people(c)
    assert [p.dod for p in obits if p.lead_id == oid] == [None]
