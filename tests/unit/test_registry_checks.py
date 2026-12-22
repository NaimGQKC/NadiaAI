"""Registry checks: recording, ownership-rate metrics, CSV import (synthetic data only)."""

import json
import sqlite3

import pytest

from nadia_ai import registry_checks as rc


def _lead(conn, lead_id, *, nif="", subsource="BOE-N", sources=None, causante=None):
    conn.execute(
        "INSERT INTO leads (id, causante, nif, subsource, sources) VALUES (?,?,?,?,?)",
        (
            lead_id,
            causante or f"Persona Ficticia {lead_id}",
            nif,
            subsource,
            json.dumps(sources or ["BOE Notarial"]),
        ),
    )
    conn.commit()


@pytest.fixture
def conn(db_conn):
    rc.init_registry_checks_schema(db_conn)
    return db_conn


def test_init_is_idempotent_and_creates_columns(conn):
    rc.init_registry_checks_schema(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(registry_checks)")}
    assert cols >= {
        "lead_id",
        "route",
        "checked_at",
        "cost_eur",
        "result",
        "owner_name",
        "share",
        "property_description",
        "referencia_catastral",
        "notes",
    }


def test_record_and_list_roundtrip(conn):
    _lead(conn, 1)
    cid = rc.record_check(
        conn,
        1,
        "persona",
        "owner_confirmed",
        cost_eur="9,02",
        owner_name="Ana Prueba",
        share="100%",
        property_description="Vivienda 2ºA",
        referencia_catastral="0000000XX0000X",
        notes="ok",
    )
    rows = rc.list_checks(conn, 1)
    assert len(rows) == 1 and rows[0]["id"] == cid
    assert rows[0]["cost_eur"] == 9.02
    assert rows[0]["owner_name"] == "Ana Prueba"
    assert rows[0]["checked_at"]


def test_record_accepts_spanish_labels(conn):
    _lead(conn, 1)
    rc.record_check(conn, 1, "Por finca", "Titular confirmado")
    row = rc.list_checks(conn, 1)[0]
    assert (row["route"], row["result"]) == ("finca", "owner_confirmed")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lead_id": 1, "route": "bogus", "result": "owner_confirmed"},
        {"lead_id": 1, "route": "persona", "result": "maybe"},
        {"lead_id": 999, "route": "persona", "result": "not_found"},
        {"lead_id": 1, "route": "persona", "result": "not_found", "cost_eur": "abc"},
        {"lead_id": 1, "route": "persona", "result": "not_found", "cost_eur": -3},
        {"lead_id": 1, "route": "persona", "result": "not_found", "checked_at": "ayer"},
    ],
)
def test_record_rejects_bad_input(conn, kwargs):
    _lead(conn, 1)
    with pytest.raises(ValueError):
        rc.record_check(conn, **kwargs)
    assert rc.list_checks(conn) == []


def test_metrics_empty_is_none_not_zero(conn):
    m = rc.metrics(conn)
    assert m["checks"] == 0
    assert m["ownership_rate"] is None
    assert m["cost_per_confirmed_eur"] is None
    assert m["by_route"] == {} and m["by_source"] == {}


def test_metrics_overall_route_source_and_cost(conn):
    _lead(conn, 1, subsource="BOE-N")
    _lead(conn, 2, subsource="BOE-N")
    _lead(conn, 3, subsource="BOE-TEJU", sources=["BOE (TEJU)"])
    _lead(conn, 4, subsource="", sources=["Heraldo"])
    rc.record_check(conn, 1, "persona", "owner_confirmed", cost_eur=9)
    rc.record_check(conn, 2, "persona", "no_property", cost_eur=9)
    rc.record_check(conn, 3, "finca", "owner_other", cost_eur=10)
    rc.record_check(conn, 4, "finca", "not_found", cost_eur=11)
    m = rc.metrics(conn)
    assert m["checks"] == 4 and m["leads_checked"] == 4
    assert m["owner_confirmed"] == 1
    assert m["ownership_rate"] == 0.25
    assert m["ownership_rate_conclusive"] == round(1 / 3, 4)  # not_found excluded
    assert m["total_cost_eur"] == 39.0
    assert m["avg_cost_eur"] == 9.75
    assert m["cost_per_confirmed_eur"] == 39.0  # misses are paid for by the hit
    assert m["by_route"]["persona"] == {
        "checks": 2,
        "owner_confirmed": 1,
        "ownership_rate": 0.5,
        "avg_cost_eur": 9.0,
    }
    assert m["by_route"]["finca"]["ownership_rate"] == 0.0
    assert m["by_source"]["BOE-N"]["leads"] == 2
    assert m["by_source"]["BOE-N"]["ownership_rate"] == 0.5
    assert m["by_source"]["Heraldo"]["leads"] == 1  # falls back to first of `sources`


def test_ownership_rate_counts_leads_not_lookups(conn):
    """A lead re-checked by a second route counts once; any confirmation wins."""
    _lead(conn, 1)
    _lead(conn, 2)
    rc.record_check(conn, 1, "persona", "not_found", cost_eur=9, checked_at="2026-01-01")
    rc.record_check(conn, 1, "finca", "owner_confirmed", cost_eur=9, checked_at="2026-01-02")
    rc.record_check(conn, 1, "catastral", "no_property", cost_eur=9, checked_at="2026-01-03")
    rc.record_check(conn, 2, "persona", "no_property", cost_eur=9)
    m = rc.metrics(conn)
    assert m["checks"] == 4 and m["leads_checked"] == 2
    assert m["ownership_rate"] == 0.5
    assert m["cost_per_confirmed_eur"] == 36.0
    assert rc.latest_results(conn, [1, 2]) == {1: "owner_confirmed", 2: "no_property"}


def test_latest_result_without_confirmation_is_the_newest(conn):
    _lead(conn, 1)
    rc.record_check(conn, 1, "persona", "not_found", checked_at="2026-01-01")
    rc.record_check(conn, 1, "finca", "no_property", checked_at="2026-02-01")
    assert rc.latest_results(conn, [1]) == {1: "no_property"}
    assert rc.latest_results(conn, []) == {}


def test_unknown_cost_does_not_count_as_free(conn):
    _lead(conn, 1)
    rc.record_check(conn, 1, "persona", "owner_confirmed")  # no cost
    m = rc.metrics(conn)
    assert m["avg_cost_eur"] is None and m["cost_per_confirmed_eur"] is None
    assert m["checks_with_cost"] == 0


def test_delete_check(conn):
    _lead(conn, 1)
    cid = rc.record_check(conn, 1, "persona", "owner_confirmed")
    assert rc.delete_check(conn, cid) is True
    assert rc.delete_check(conn, cid) is False
    assert rc.metrics(conn)["ownership_rate"] is None


# ── CSV import ──────────────────────────────────────────────────────────────


def test_import_semicolon_csv_with_spanish_headers_and_bom(conn):
    _lead(conn, 10, nif="00000000T")
    _lead(conn, 11)
    csv_text = (
        "\ufeffLead ID;Resultado;Mejor vía registral;Titular;Cuota;Coste (€);Fecha consulta;Notas\n"
        "10;Titular confirmado;Por persona (titular 00000000T);Ana Prueba;100%;9,02;15/03/2026;ok\n"
        "11;Sin propiedad;;;;9,02;2026-03-16;\n"
    )
    res = rc.import_results_csv(conn, csv_text.encode("utf-8"))
    assert res == {"imported": 2, "skipped": 0, "errors": []}
    a = rc.list_checks(conn, 10)[0]
    assert (a["route"], a["result"], a["owner_name"], a["cost_eur"]) == (
        "persona",
        "owner_confirmed",
        "Ana Prueba",
        9.02,
    )
    assert a["checked_at"].startswith("2026-03-15")
    b = rc.list_checks(conn, 11)[0]
    assert b["route"] == "finca"  # no nif → by address default
    assert b["result"] == "no_property"


def test_import_comma_csv_and_english_codes(conn):
    _lead(conn, 1)
    res = rc.import_results_csv(conn, "lead_id,result,route,cost_eur\n1,not_found,finca,9.5\n")
    assert res["imported"] == 1
    assert rc.list_checks(conn, 1)[0]["cost_eur"] == 9.5


def test_import_reports_bad_rows_and_keeps_good_ones(conn):
    _lead(conn, 1)
    text = (
        "Lead ID;Resultado\n"
        "1;titular confirmado\n"
        "abc;titular confirmado\n"
        "1;quizás\n"
        "777;sin propiedad\n"
        ";\n"
        "1;\n"  # not checked yet → skipped silently
    )
    res = rc.import_results_csv(conn, text)
    assert res["imported"] == 1
    assert res["skipped"] == 1
    assert {e["row"] for e in res["errors"]} == {3, 4, 5}
    assert len(rc.list_checks(conn)) == 1


def test_import_is_idempotent_when_dated(conn):
    _lead(conn, 1)
    text = "Lead ID;Resultado;Fecha consulta\n1;No encontrado;01/02/2026\n"
    assert rc.import_results_csv(conn, text)["imported"] == 1
    again = rc.import_results_csv(conn, text)
    assert again["imported"] == 0 and again["skipped"] == 1
    assert len(rc.list_checks(conn)) == 1


def test_import_missing_columns_and_empty(conn):
    res = rc.import_results_csv(conn, "Nombre;Notas\nx;y\n")
    assert res["imported"] == 0 and "obligatorias" in res["errors"][0]["error"]
    assert rc.import_results_csv(conn, "   ")["errors"][0]["error"] == "archivo vacío"


def test_schema_survives_existing_table_with_data(conn):
    """Re-running init on a populated DB must not drop rows."""
    _lead(conn, 1)
    rc.record_check(conn, 1, "persona", "owner_confirmed")
    rc.init_registry_checks_schema(conn)
    assert len(rc.list_checks(conn)) == 1
    assert isinstance(conn, sqlite3.Connection)
