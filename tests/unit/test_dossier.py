"""Dossier page, registry-check endpoints, sheet export (Flask test client, synthetic data)."""

import io
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from nadia_ai.dashboard import app as dash
from nadia_ai.dashboard.dossier import build_dossier, split_spanish_name, split_via
from nadia_ai.db import init_db
from nadia_ai.merge import init_leads_schema


def _days_ago(n: int) -> str:
    return (datetime.now(UTC) - timedelta(days=n)).strftime("%Y-%m-%d")


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "dash.db"

    def _conn(db_path=None):
        c = sqlite3.connect(str(path))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(dash, "get_connection", _conn)
    c = _conn()
    init_db(c)
    init_leads_schema(c)
    # 1: complete notarial lead with DNI and an address
    c.execute(
        """INSERT INTO leads (id, tier, causante, nif, direccion, localidad, region,
               codigo_postal, cp_confidence, date_of_death, juzgado, contact_phone,
               contact_email, contact_source, heir_names_json, source_urls, sources,
               subsource, referencia_catastral, notas)
           VALUES (1,'A','María del Carmen Pérez López','00000000T','Calle Ejemplo 12, 3ºB',
               'Zaragoza','Zaragoza','50001','exact_number',?,
               'Notaría De Juan Ficticio De Zaragoza','976 000 000','notaria@example.org',
               'notaria',?, ?, '["BOE Notarial"]','BOE-N','','')""",
        (
            _days_ago(100),
            json.dumps(["Luis Pérez Gómez", "Ana Pérez Gómez"]),
            json.dumps(["https://www.boe.es/boe_n/dias/2026/01/01/not.php?id=BOE-N-0"]),
        ),
    )
    # 2: address only, no CP → incomplete finca route
    c.execute(
        """INSERT INTO leads (id, tier, causante, direccion, localidad, region, date_of_death,
               subsource, sources)
           VALUES (2,'B','Pedro Sánchez Ruiz','Calle Falsa 5','Huesca','Huesca',?, 'Defunciones',
               '["Defunciones"]')""",
        (_days_ago(200),),
    )
    # 3: nothing at all, hostile name
    c.execute(
        "INSERT INTO leads (id, tier, causante, sources, subsource) "
        "VALUES (3,'B','<script>alert(1)</script> Mal','[\"Esquelas\"]','Esquelas')"
    )
    c.execute(
        "INSERT INTO edicts (id, source, source_id, edict_type, published_at, source_url) "
        "VALUES (1,'boe_n','x1','declaracion_herederos_abintestato','2026-01-05T00:00:00+00:00',"
        "'https://www.boe.es/x1')"
    )
    c.execute("INSERT INTO lead_edicts (lead_id, edict_id) VALUES (1,1)")
    c.commit()
    c.close()
    dash.app.config["TESTING"] = True
    return dash.app.test_client()


# ── pure helpers ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "full,expected",
    [
        ("Jesús García Hernández", ("Jesús", "García", "Hernández")),
        ("María del Carmen Pérez López", ("María del Carmen", "Pérez", "López")),
        ("José Luis de la Cruz Martín", ("José Luis", "de la Cruz", "Martín")),
        ("Ana López", ("Ana", "López", "")),
        ("Madonna", ("Madonna", "", "")),
        ("", ("", "", "")),
    ],
)
def test_split_spanish_name(full, expected):
    assert split_spanish_name(full) == expected


def test_split_via():
    assert split_via("Calle Pablo y Juan Hurus") == ("Calle", "Pablo y Juan Hurus")
    assert split_via("Avda. de Madrid") == ("Avenida", "de Madrid")
    assert split_via("Servicios") == ("", "Servicios")


# ── dossier page ───────────────────────────────────────────────────────────


def test_dossier_page_renders_all_sections(client):
    r = client.get("/lead/1")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "María del Carmen Pérez López" in html
    assert "hace 100 días" in html
    assert "00000000T" in html
    assert "976 000 000" in html and "notaria@example.org" in html
    assert "Luis Pérez Gómez" in html
    assert "https://www.boe.es/boe_n/dias/2026/01/01/not.php?id=BOE-N-0" in html
    assert "Nota simple por persona" in html
    assert 'data-copy="00000000T"' in html
    assert 'data-copy="Pérez"' in html and 'data-copy="López"' in html
    assert "Publicado en BOE · Notarial" in html  # source timeline
    assert 'id="reg-form"' in html and 'data-outcome="listed"' in html


def test_dossier_unknown_lead_is_404_page_and_api_json(client):
    r = client.get("/lead/9999")
    assert r.status_code == 404
    assert "no existe" in r.get_data(as_text=True)
    r = client.get("/api/leads/9999/dossier")
    assert r.status_code == 404 and "error" in r.get_json()


def test_dossier_escapes_hostile_values(client):
    html = client.get("/lead/3").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "<script>alert(1)" not in client.get("/lead/3/ficha").get_data(as_text=True)


def test_dossier_clock_is_live_not_stored(client):
    d = client.get("/api/leads/1/dossier").get_json()["death"]
    assert d["days_since"] == 100
    assert d["phase"] == "high_motivation"
    assert d["days_to_deadline"] == 80
    assert d["deadline_state"] == "ok"
    d2 = client.get("/api/leads/2/dossier").get_json()["death"]
    assert d2["days_since"] == 200 and d2["phase"] == "urgent_distress"
    assert d2["days_to_deadline"] == -20 and d2["deadline_state"] == "bad"
    d3 = client.get("/api/leads/3/dossier").get_json()["death"]
    assert d3["days_since"] is None and d3["tax_deadline"] == ""


def test_route_selection_and_fields(client):
    r1 = client.get("/api/leads/1/dossier").get_json()["route"]
    assert r1["code"] == "persona" and r1["complete"]
    assert r1["alternative"]["code"] == "finca"  # complete address → both routes offered
    fin = {f["key"]: f["value"] for f in r1["alternative"]["fields"]}
    assert fin["tipo_via"] == "Calle" and fin["nombre_via"] == "Ejemplo"
    assert fin["numero"] == "12" and fin["cp"] == "50001" and fin["piso_puerta"] == "3ºB"
    r2 = client.get("/api/leads/2/dossier").get_json()["route"]
    assert r2["code"] == "incompleta" and not r2["complete"]
    assert "Código postal" in r2["missing"]
    r3 = client.get("/api/leads/3/dossier").get_json()["route"]
    assert r3["code"] == "sin_datos"


def test_completeness_checklist(client):
    c1 = client.get("/api/leads/1/dossier").get_json()["completeness"]
    assert c1["missing"] == []
    c3 = client.get("/api/leads/3/dossier").get_json()["completeness"]
    assert c3["ok"] < c1["ok"]
    assert "DNI / NIE del causante" in c3["missing"]
    by_key = {i["key"]: i for i in c3["rows"]}
    assert by_key["nif"]["hint"] and not by_key["nif"]["ok"]
    assert by_key["unit"]["required"] is False  # floor/door is optional


def test_missing_values_disable_copy_buttons(client):
    html = client.get("/lead/3").get_data(as_text=True)
    assert "— falta —" in html
    assert "disabled" in html


def test_next_step_follows_registry_result(client):
    assert "nota simple" in client.get("/api/leads/1/dossier").get_json()["next_step"]["text"]
    assert "Faltan datos" in client.get("/api/leads/2/dossier").get_json()["next_step"]["text"]
    client.post("/api/leads/1/registry-checks", json={"result": "owner_confirmed"})
    assert "captación" in client.get("/api/leads/1/dossier").get_json()["next_step"]["text"]


# ── registry-check endpoints ───────────────────────────────────────────────


def test_registry_check_post_get_delete_and_header_kpi(client):
    r = client.post(
        "/api/leads/1/registry-checks",
        json={
            "result": "owner_confirmed",
            "route": "persona",
            "cost_eur": "9,02",
            "owner_name": "María Pérez",
            "share": "100%",
        },
    )
    assert r.status_code == 201
    body = r.get_json()
    assert body["metrics"]["ownership_rate"] == 1.0
    cid = body["id"]

    checks = client.get("/api/leads/1/registry-checks").get_json()["checks"]
    assert len(checks) == 1 and checks[0]["owner_name"] == "María Pérez"

    stats = client.get("/api/stats").get_json()["registry"]
    assert stats["owner_confirmed"] == 1 and stats["cost_per_confirmed_eur"] == 9.02

    assert client.delete(f"/api/registry-checks/{cid}").status_code == 200
    assert client.delete(f"/api/registry-checks/{cid}").status_code == 404
    assert client.get("/api/stats").get_json()["registry"]["ownership_rate"] is None


def test_registry_check_accepts_form_posts_and_defaults_route(client):
    r = client.post("/api/leads/1/registry-checks", data={"result": "not_found"})
    assert r.status_code == 201
    assert client.get("/api/leads/1/registry-checks").get_json()["checks"][0]["route"] == "persona"
    client.post("/api/leads/2/registry-checks", data={"result": "not_found"})
    assert client.get("/api/leads/2/registry-checks").get_json()["checks"][0]["route"] == "finca"


@pytest.mark.parametrize(
    "lead,payload,status",
    [
        (1, {"result": "perhaps"}, 400),
        (1, {}, 400),
        (1, {"result": "not_found", "route": "carrier-pigeon"}, 400),
        (1, {"result": "not_found", "cost_eur": "gratis"}, 400),
        (999, {"result": "not_found"}, 404),
    ],
)
def test_registry_check_validation(client, lead, payload, status):
    r = client.post(f"/api/leads/{lead}/registry-checks", json=payload)
    assert r.status_code == status and "error" in r.get_json()
    assert client.get("/api/registry/metrics").get_json()["checks"] == 0


def test_dossier_shows_registry_history_after_logging(client):
    client.post(
        "/api/leads/1/registry-checks",
        json={"result": "owner_other", "owner_name": "Otra Persona Ficticia"},
    )
    html = client.get("/lead/1").get_data(as_text=True)
    assert "Otro titular" in html and "Otra Persona Ficticia" in html


def test_metrics_endpoint_per_route_and_source(client):
    client.post("/api/leads/1/registry-checks", json={"result": "owner_confirmed", "cost_eur": 9})
    client.post("/api/leads/2/registry-checks", json={"result": "no_property", "cost_eur": 9})
    m = client.get("/api/registry/metrics").get_json()
    assert m["ownership_rate"] == 0.5 and m["cost_per_confirmed_eur"] == 18.0
    assert m["by_source"]["BOE-N"]["ownership_rate"] == 1.0
    assert m["by_source"]["Defunciones"]["ownership_rate"] == 0.0


def test_import_endpoint_multipart_and_errors(client):
    csv_text = "Lead ID;Resultado;Coste (€)\n1;Titular confirmado;9,02\n2;nunca;9\n"
    r = client.post(
        "/api/registry/import",
        data={"file": (io.BytesIO(csv_text.encode("utf-8")), "r.csv")},
        content_type="multipart/form-data",
    )
    body = r.get_json()
    assert r.status_code == 200 and body["imported"] == 1
    assert body["errors"][0]["row"] == 3
    assert body["metrics"]["owner_confirmed"] == 1
    bad = client.post("/api/registry/import", data=b"foo;bar\n1;2\n")
    assert bad.status_code == 422
    assert client.post("/api/registry/import", data=b"").status_code == 400


# ── export ─────────────────────────────────────────────────────────────────


def test_hoja_csv_for_selected_ids_with_result_columns(client):
    r = client.post("/registro/hoja", data={"ids": "1,3", "fmt": "csv", "todos": "1"})
    assert r.status_code == 200
    assert r.headers["X-Row-Count"] == "2"
    assert "attachment" in r.headers["Content-Disposition"]
    text = r.get_data(as_text=True).lstrip("\ufeff")
    header = text.splitlines()[0].split(";")
    assert header[0] == "Lead ID" and "Resultado" in header and "Titular" in header
    assert "00000000T" in text
    assert "María del Carmen Pérez López" in text


def test_hoja_default_skips_leads_without_data_and_422_when_empty(client):
    r = client.get("/registro/hoja?ids=1,2,3&fmt=csv")
    assert r.headers["X-Row-Count"] == "2"  # lead 3 has neither DNI nor street
    empty = client.get("/registro/hoja?ids=3&fmt=csv")
    assert empty.status_code == 422 and "error" in empty.get_json()


def test_hoja_xlsx_is_a_workbook_and_round_trips_through_import(client):
    r = client.get("/registro/hoja?ids=1,2&fmt=xlsx")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    from openpyxl import load_workbook

    ws = load_workbook(io.BytesIO(r.data)).active
    header = [c.value for c in ws[1]]
    assert header[-7:][0] == "Resultado"
    # Fill the result column of the CSV version and re-import it.
    import csv

    csv_resp = client.get("/registro/hoja?ids=1,2&fmt=csv").get_data(as_text=True).lstrip("\ufeff")
    rows = list(csv.reader(io.StringIO(csv_resp), delimiter=";"))
    ri = rows[0].index("Resultado")
    for row, result in zip(rows[1:], ["Titular confirmado", "No encontrado"], strict=True):
        row[ri] = result
    out = io.StringIO()
    csv.writer(out, delimiter=";").writerows(rows)
    res = client.post("/api/registry/import", data=out.getvalue().encode("utf-8")).get_json()
    assert res["imported"] == 2 and not res["errors"]


def test_hoja_without_template_has_original_columns_only(client):
    text = client.get("/registro/hoja?ids=1&fmt=csv&plantilla=0").get_data(as_text=True)
    assert "Resultado" not in text.splitlines()[0]


# ── printable ficha ────────────────────────────────────────────────────────


def test_ficha_is_printable_one_pager(client):
    r = client.get("/lead/1/ficha")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "@page" in html and "@media print" in html and "A4" in html
    assert "María del Carmen Pérez López" in html and "00000000T" in html
    assert "window.print()" in html  # button
    assert "addEventListener('load'" not in html
    assert "addEventListener('load'" in client.get("/lead/1/ficha?print=1").get_data(as_text=True)
    assert client.get("/lead/9999/ficha").status_code == 404


# ── existing endpoints keep working ────────────────────────────────────────


def test_existing_endpoints_unchanged(client):
    assert client.get("/").status_code == 200
    leads = client.get("/api/leads").get_json()
    assert leads["total"] == 3
    all_leads = [lead for col in leads["columns"].values() for lead in col]
    assert all("registry_result" in lead for lead in all_leads)
    assert client.post("/api/leads/1/status", json={"status": "signed"}).get_json()["ok"]
    assert client.post("/api/leads/1/notes", json={"notes": "llamar mañana"}).get_json()["ok"]
    assert client.post("/api/leads/1/outcome", json={"outcome": "interested"}).get_json()["ok"]
    assert client.post("/api/leads/999/outcome", json={"outcome": "interested"}).status_code == 404
    stats = client.get("/api/stats").get_json()
    assert stats["funnel"]["contacted"] == 1 and stats["registry"]["ownership_rate"] is None


def test_dossier_reflects_outcome_notes_and_history(client):
    client.post("/api/leads/1/notes", json={"notes": "nota de prueba"})
    client.post("/api/leads/1/outcome", json={"outcome": "interested", "notes": "quiere vender"})
    html = client.get("/lead/1").get_data(as_text=True)
    assert "nota de prueba" in html
    assert "Interesado" in html and "quiere vender" in html


def test_board_lists_registry_result_per_lead(client):
    client.post("/api/leads/1/registry-checks", json={"result": "owner_confirmed"})
    leads = client.get("/api/leads").get_json()["columns"]
    flat = {lead["id"]: lead for col in leads.values() for lead in col}
    assert flat[1]["registry_result"] == "owner_confirmed"
    assert flat[2]["registry_result"] == ""


def test_build_dossier_unknown_lead_is_none(db_conn):
    assert build_dossier(db_conn, 42) is None


def test_dossier_shows_address_check_and_flat_references(client):
    assert "Sin comprobar todavía" in client.get("/lead/1").get_data(as_text=True)
    c = dash.get_connection()
    c.execute(
        "UPDATE leads SET address_check='ambiguous', address_check_detail='esc. 1 03-B; esc. 2 03-B',"
        " address_refs='[\"1111111XM1111A0001AB\",\"1111111XM1111A0002CD\"]' WHERE id=1"
    )
    c.commit()
    html = client.get("/lead/1").get_data(as_text=True)
    assert "coinciden varios pisos" in html and "esc. 2 03-B" in html
    assert "1111111XM1111A0001AB / 1111111XM1111A0002CD" in html
