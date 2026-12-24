"""Tests for postal-code resolution, the backfill step and the registry sheet (HTTP mocked)."""

import sqlite3

import pytest
import responses

from nadia_ai import registry_sheet
from nadia_ai.merge import init_leads_schema
from nadia_ai.utils import postal
from nadia_ai.utils.postal import (
    CARTOCIUDAD_URL,
    EXACT,
    NOMINATIM_URL,
    STREET_ONLY,
    backfill_postal_codes,
    parse_address,
    resolve_lead_postal_code,
    resolve_postal_code,
)


@pytest.fixture(autouse=True)
def _fast(monkeypatch, tmp_path):
    """No sleeping, isolated cache, closed breaker."""
    monkeypatch.setattr(postal.time, "sleep", lambda s: None)
    monkeypatch.setenv("NADIA_POSTAL_CACHE", str(tmp_path / "cp.sqlite"))
    monkeypatch.delenv("NADIA_POSTAL_DISABLE", raising=False)
    postal.reset_breaker()
    yield
    postal.reset_breaker()


def _portal(address, muni, number, cp="50007", rc="6407705XM7160E"):
    return {
        "type": "portal",
        "address": address,
        "muni": muni,
        "poblacion": muni,
        "postalCode": cp,
        "portalNumber": number,
        "noNumber": False,
        "refCatastral": rc,
    }


def _street(address, muni, cp="50007"):
    return {
        "type": "callejero",
        "address": address,
        "muni": muni,
        "poblacion": muni,
        "postalCode": cp,
        "portalNumber": None,
        "refCatastral": None,
    }


# ── parse_address ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text,street,number,unit,cp",
    [
        ("Calle Orense 80", "Calle Orense", "80", "", ""),
        ("Calle Pablo y Juan Hurus 26, 7ºA", "Calle Pablo y Juan Hurus", "26", "7ºA", ""),
        (
            "Paseo Sagasta 50, escalera 2, piso 7º D",
            "Paseo Sagasta",
            "50",
            "escalera 2, piso 7º D",
            "",
        ),
        (
            "€16.000 — Calle San Quintín, 31, local 1. Fraga — Servicios",
            "Calle San Quintín",
            "31",
            "local 1. Fraga",
            "",
        ),
        ("C. de Cannaregio, 9, 50021 Zaragoza", "C. de Cannaregio", "9", "", "50021"),
        (
            "Calle Ramón y Cajal, s/n 44700 MONTALBAN (Teruel)",
            "Calle Ramón y Cajal",
            "",
            "",
            "44700",
        ),
        ("Calle Gran Vía nº 12", "Calle Gran Vía", "12", "", ""),
    ],
)
def test_parse_address(text, street, number, unit, cp):
    p = parse_address(text)
    assert (p.street, p.number, p.unit, p.postal_code) == (street, number, unit, cp)


def test_parse_address_empty():
    assert not parse_address("").street
    assert not parse_address(None).street


# ── resolve_postal_code ────────────────────────────────────────────────────


@responses.activate
def test_cartociudad_exact_number():
    responses.add(
        responses.GET,
        CARTOCIUDAD_URL,
        json=[
            _portal("CALLE ORENSE 81, Zaragoza", "Zaragoza", 81),
            _portal("CALLE ORENSE 80, Zaragoza", "Zaragoza", 80, cp="50007"),
        ],
    )
    r = resolve_postal_code("Calle Orense", "80", "Zaragoza", "Zaragoza")
    assert (r.postal_code, r.confidence, r.source) == ("50007", EXACT, "cartociudad")
    assert r.ref_catastral == "6407705XM7160E"
    assert len(responses.calls) == 1
    assert responses.calls[0].request.headers["User-Agent"] == postal.USER_AGENT
    assert "NadiaAI" not in postal.USER_AGENT


@responses.activate
def test_rejects_same_street_in_other_municipality():
    # Fuzzy geocoder answers another town's 'Calle Sevilla 26'; must not be accepted.
    responses.add(
        responses.GET,
        CARTOCIUDAD_URL,
        json=[_portal("CALLE SEVILLA 26, Abarán", "Abarán", 26, "30559")],
    )
    responses.add(responses.GET, NOMINATIM_URL, json=[])
    r = resolve_postal_code("Calle Sevilla", "26", "Sevilla", "Sevilla")
    assert not r and r.confidence == ""


@responses.activate
def test_street_only_when_number_missing_from_portals():
    responses.add(responses.GET, CARTOCIUDAD_URL, json=[])  # no portal match
    responses.add(
        responses.GET,
        CARTOCIUDAD_URL,
        json=[_street("CALLE EMILIA PARDO BAZAN (Vigo)", "Vigo", "36203 36204")],
    )
    responses.add(responses.GET, NOMINATIM_URL, json=[])
    r = resolve_postal_code("Calle Emilia Pardo Bazán", "76", "Vigo", "Pontevedra")
    assert r.confidence == STREET_ONLY
    assert r.postal_code == "36203 36204"  # multi-CP street keeps every candidate


@responses.activate
def test_neighbouring_portal_is_street_only():
    responses.add(
        responses.GET, CARTOCIUDAD_URL, json=[_portal("CALLE ORENSE 78, Zaragoza", "Zaragoza", 78)]
    )
    r = resolve_postal_code("Calle Orense", "80", "Zaragoza", "")
    assert (r.postal_code, r.confidence) == ("50007", STREET_ONLY)


@responses.activate
def test_nominatim_fallback_exact():
    responses.add(responses.GET, CARTOCIUDAD_URL, json=[])
    responses.add(
        responses.GET,
        NOMINATIM_URL,
        json=[
            {
                "display_name": "50, Calle de Fray Julián Garcés, Zaragoza",
                "address": {"house_number": "50", "postcode": "50007", "city": "Zaragoza"},
            }
        ],
    )
    r = resolve_postal_code("Calle Fray Julián Garcés", "50", "Zaragoza", "Zaragoza")
    assert (r.postal_code, r.confidence, r.source) == ("50007", EXACT, "nominatim")


@responses.activate
def test_nominatim_street_only_and_wrong_city_ignored():
    responses.add(responses.GET, CARTOCIUDAD_URL, json=[])
    responses.add(
        responses.GET,
        NOMINATIM_URL,
        json=[
            {"address": {"postcode": "28001", "city": "Madrid", "house_number": "9"}},
            {"address": {"postcode": "38350", "town": "Tacoronte"}},
        ],
    )
    r = resolve_postal_code("Pasaje Acosta", "7", "Tacoronte", "")
    assert (r.postal_code, r.confidence) == ("38350", STREET_ONLY)


@responses.activate
def test_cache_hit_and_negative_cache():
    responses.add(
        responses.GET, CARTOCIUDAD_URL, json=[_portal("CALLE ORENSE 80, Zaragoza", "Zaragoza", 80)]
    )
    resolve_postal_code("Calle Orense", "80", "Zaragoza", "")
    resolve_postal_code("calle ORENSE", "80", "zaragoza", "")  # normalised key
    assert len(responses.calls) == 1

    responses.reset()
    responses.add(responses.GET, CARTOCIUDAD_URL, json=[])
    responses.add(responses.GET, NOMINATIM_URL, json=[])
    assert not resolve_postal_code("Calle Inventada", "1", "Zaragoza", "")
    n = len(responses.calls)
    assert n == 3  # portal pass + street pass + nominatim
    assert not resolve_postal_code("Calle Inventada", "1", "Zaragoza", "")
    assert len(responses.calls) == n  # negative result served from cache


@responses.activate
def test_transient_failure_not_cached_and_never_raises():
    responses.add(responses.GET, CARTOCIUDAD_URL, status=503)
    responses.add(responses.GET, NOMINATIM_URL, body=ConnectionError("down"))
    assert not resolve_postal_code("Calle Orense", "80", "Zaragoza", "")
    responses.reset()
    responses.add(
        responses.GET, CARTOCIUDAD_URL, json=[_portal("CALLE ORENSE 80, Zaragoza", "Zaragoza", 80)]
    )
    assert resolve_postal_code("Calle Orense", "80", "Zaragoza", "").postal_code == "50007"


@responses.activate
def test_circuit_breaker_stops_network_calls():
    responses.add(responses.GET, CARTOCIUDAD_URL, status=500)
    responses.add(responses.GET, NOMINATIM_URL, status=500)
    for i in range(6):
        resolve_postal_code("Calle Orense", str(i + 1), "Zaragoza", "")
    calls = len(responses.calls)
    resolve_postal_code("Calle Orense", "99", "Zaragoza", "")
    assert len(responses.calls) == calls  # breaker open: no more requests


@responses.activate
def test_rate_limit_throttles_per_provider(monkeypatch):
    sleeps = []
    monkeypatch.setattr(postal.time, "sleep", sleeps.append)
    postal._last_call.clear()
    responses.add(responses.GET, NOMINATIM_URL, json=[])
    postal._http_json("nominatim", NOMINATIM_URL, {})
    postal._http_json("nominatim", NOMINATIM_URL, {})
    assert sleeps and 0 < sleeps[-1] <= 1.0


@responses.activate
def test_disabled_and_missing_inputs_make_no_requests(monkeypatch):
    assert not resolve_postal_code("", "1", "Zaragoza", "")
    assert not resolve_postal_code("Calle Orense", "1", "", "")
    monkeypatch.setenv("NADIA_POSTAL_DISABLE", "1")
    assert not resolve_postal_code("Calle Orense", "80", "Zaragoza", "")
    assert len(responses.calls) == 0


@responses.activate
def test_lead_level_uses_cp_in_text_without_network():
    r = resolve_lead_postal_code("C. de Cannaregio, 9, 50021 Zaragoza", "Zaragoza")
    assert (r.postal_code, r.confidence) == ("50021", "source_text")
    assert len(responses.calls) == 0


# ── backfill ───────────────────────────────────────────────────────────────


def _db():
    conn = sqlite3.connect(":memory:")
    init_leads_schema(conn)
    return conn


def _lead(conn, direccion, localidad, region, subsource="BOE-N", **kw):
    conn.execute(
        "INSERT INTO leads (causante, direccion, localidad, region, subsource, nif) "
        "VALUES (?,?,?,?,?,?)",
        (kw.get("causante", "Fulano"), direccion, localidad, region, subsource, kw.get("nif", "")),
    )


def test_migration_adds_columns():
    cols = {r[1] for r in _db().execute("PRAGMA table_info(leads)")}
    assert {"codigo_postal", "cp_confidence"} <= cols


@responses.activate
def test_backfill_fills_caps_and_skips_businesses():
    conn = _db()
    _lead(conn, "Calle Orense 80", "Zaragoza", "Zaragoza")
    _lead(conn, "Calle Aragón 1", "Huesca", "Huesca")
    _lead(conn, "C. de Cannaregio, 9, 50021 Zaragoza", "Zaragoza", "Zaragoza")
    _lead(conn, "Calle Negocio 3", "Zaragoza", "Zaragoza", subsource="Traspasos")
    _lead(conn, "Zaragoza", "Zaragoza", "Zaragoza")  # city only: not a street
    responses.add(
        responses.GET,
        CARTOCIUDAD_URL,
        json=[
            _portal("CALLE ORENSE 80, Zaragoza", "Zaragoza", 80),
            _portal("CALLE ARAGON 1, Huesca", "Huesca", 1, cp="22006"),
        ],
    )
    stats = backfill_postal_codes(conn, limit=1)
    rows = dict(conn.execute("SELECT direccion, codigo_postal || '/' || cp_confidence FROM leads"))
    assert stats["network_calls"] == 1  # cap respected
    assert stats["source_text"] == 1  # CP in text costs no call
    assert rows["C. de Cannaregio, 9, 50021 Zaragoza"] == "50021/source_text"
    assert rows["Calle Negocio 3"] == "/"  # business lead untouched
    assert rows["Zaragoza"] == "/"
    assert sum(1 for v in rows.values() if v.endswith(EXACT)) == 1
    # Second run finishes the rest; already-filled leads are not re-queried.
    stats2 = backfill_postal_codes(conn, limit=5)
    assert stats2["network_calls"] == 1
    assert conn.execute("SELECT COUNT(*) FROM leads WHERE codigo_postal != ''").fetchone()[0] == 3


@responses.activate
def test_backfill_survives_total_network_failure():
    conn = _db()
    _lead(conn, "Calle Orense 80", "Zaragoza", "Zaragoza")
    responses.add(responses.GET, CARTOCIUDAD_URL, status=500)
    responses.add(responses.GET, NOMINATIM_URL, status=500)
    stats = backfill_postal_codes(conn, limit=10)
    assert stats["filled"] == 0 and stats["not_found"] == 1


# ── registry sheet ─────────────────────────────────────────────────────────


def test_route_prefers_person_over_address():
    f = registry_sheet.best_registry_route
    assert f("12345678Z", "Calle A", "1", "50007", "Zaragoza").startswith("Por persona")
    assert f("", "Calle A", "1", "50007", "Zaragoza").startswith("Por finca (dirección + CP)")
    assert "falta nº, CP" in f("", "Calle A", "", "", "Zaragoza")
    assert f("", "", "", "", "").startswith("Sin datos")


def test_expand_regions():
    assert registry_sheet.expand_regions("Aragón") == ["Zaragoza", "Huesca", "Teruel"]
    assert registry_sheet.expand_regions("Madrid, aragon")[0] == "Madrid"


def test_build_rows_and_write(tmp_path):
    conn = _db()
    conn.execute(
        "INSERT INTO leads (causante, nif, direccion, localidad, region, date_of_death, "
        "heir_names_json, juzgado, source_urls, codigo_postal, cp_confidence, subsource) "
        "VALUES ('Ana Ruiz','12345678Z','Calle Orense 80, 3ºB','Zaragoza','Zaragoza','2026-05-01',"
        "'[\"Luis Ruiz\",\"Eva Ruiz\"]','Notaría De X','[\"https://www.boe.es/a\"]','50007','exact_number','BOE-N')"
    )
    _lead(conn, "Calle Aragón 1", "Huesca", "Huesca")  # street but no CP (legacy-style row)
    _lead(conn, "", "Teruel", "Teruel")  # nothing actionable
    _lead(conn, "Calle Madrid 1", "Madrid", "Madrid")  # other region
    rows = registry_sheet.build_rows(conn, ["Zaragoza", "Huesca", "Teruel"])
    assert len(rows) == 2
    first = rows[0] if rows[0][1] == "Ana Ruiz" else rows[1]
    assert first[2:7] == ["12345678Z", "Calle Orense", "80", "3ºB", "50007"]
    assert first[12] == "Luis Ruiz; Eva Ruiz"
    assert first[14] == "https://www.boe.es/a"
    assert first[-1].startswith("Por persona")
    assert len(registry_sheet.build_rows(conn, ["Teruel"], include_all=True)) == 1

    out = registry_sheet.write_sheet(rows, tmp_path / "s.csv")
    text = out.read_text(encoding="utf-8-sig")
    assert text.splitlines()[0].split(";") == registry_sheet.HEADERS
    xlsx = registry_sheet.write_sheet(rows, tmp_path / "s.xlsx")
    assert xlsx.stat().st_size > 0


def test_build_rows_works_on_legacy_db_without_cp_columns():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE leads (id INTEGER PRIMARY KEY, causante TEXT, nif TEXT, direccion TEXT, "
        "localidad TEXT, region TEXT, referencia_catastral TEXT, date_of_death TEXT, "
        "fecha_fallecimiento TEXT, heir_names_json TEXT, heir_name TEXT, juzgado TEXT, "
        "source_urls TEXT, subsource TEXT)"
    )
    conn.execute(
        "INSERT INTO leads VALUES "
        "(1,'A B','','Calle Orense 80','Zaragoza','Zaragoza','','','','[]','','','[]','BOE-N')"
    )
    rows = registry_sheet.build_rows(conn, ["Zaragoza"])
    assert rows[0][6] == "" and rows[0][-1].startswith("Por finca — incompleto")
