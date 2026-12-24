"""Address existence check (Catastro) and the anti-hallucination gate. No network, no real people."""

import json
import sqlite3

import pytest

from nadia_ai.merge import init_leads_schema
from nadia_ai.registry_sheet import HEADERS, best_registry_route, build_rows
from nadia_ai.utils import address_check as ac
from nadia_ai.utils.grounding import SourceText, drop_ungrounded
from nadia_ai.utils.postal import PostalResult


def _rcdnp(stair, floor, door, car, use="Residencial", number="26", street="FICTICIO, PEPE Y ANA"):
    return {
        "rc": {"pc1": "1111111", "pc2": "XM1111A", "car": car, "cc1": "A", "cc2": "B"},
        "dt": {"locs": {"lous": {"lourb": {
            "dir": {"tv": "CL", "nv": street, "pnp": number},
            "loint": {"es": stair, "pt": floor, "pu": door},
        }}}},
        "debi": {"luso": use, "sfc": "90"},
    }  # fmt: skip


BUILDING = [
    _rcdnp("1", "07", "A", "0001"),
    _rcdnp("2", "07", "A", "0002"),
    _rcdnp("2", "07", "B", "0003"),
    _rcdnp("", "05", "IZ", "0004"),
    _rcdnp("1", "-1", "01", "0005", use="Almacen-Estacionamiento"),
]


@pytest.fixture
def catastro(monkeypatch):
    """A one-street Catastro. ``calls`` records what was asked; ``units`` can be replaced."""
    state = {"units": BUILDING, "calls": [], "down": False, "error": "EL NUMERO NO EXISTE", "ign": PostalResult()}

    def call(op, **kw):
        state["calls"].append((op, kw))
        if state["down"]:
            raise ac.CatastroUnavailable("403")
        if op == "ObtenerMunicipios":
            towns = ["ZARAGOZA", "LOGROÑO"]
            return {"municipiero": {"muni": [{"nm": t} for t in towns if kw["Municipio"] in t]}}
        if op == "ObtenerCallejero":
            name = "FICTICIO, PEPE Y ANA"
            return {"callejero": {"calle": [{"dir": {"tv": "CL", "nv": name}}] if kw["NomVia"] in name else []}}
        if kw.get("Numero", "26") != "26":
            near = {"nump": [{"num": {"pnp": "97"}}]}
            return {"numerero": near, "lerr": [{"cod": "43", "des": state["error"]}]}
        return {"lrcdnp": {"rcdnp": state["units"]}}

    monkeypatch.setattr(ac, "_call", call)
    monkeypatch.setattr(ac, "resolve_postal_code", lambda *a, **k: state["ign"])
    monkeypatch.setattr(ac, "_towns", {})
    return state


@pytest.mark.parametrize(
    "address, status, n_refs",
    [
        ("Calle Pepe y Ana Ficticio 26, 7ºA", ac.AMBIGUOUS, 2),
        ("Calle Pepe y Ana Ficticio 26, escalera 2, 7º A", ac.VERIFIED, 1),
        ("Calle Pepe y Ana Ficticio 26, piso 5º izquierda", ac.VERIFIED, 1),
        ("Calle Pepe y Ana Ficticio 26, 9ºZ", ac.UNIT_NOT_FOUND, 0),
        ("Calle Pepe y Ana Ficticio 26", ac.NEEDS_UNIT, 0),
        ("Calle Pepe y Ana Ficticio 99", ac.NUMBER_NOT_FOUND, 0),
        ("Calle Inventada Del Todo 26", ac.STREET_NOT_FOUND, 0),
    ],
)
def test_verdicts(catastro, address, status, n_refs):
    r = ac.check_address(address, "Zaragoza", "Zaragoza")
    assert (r.status, len(r.refs)) == (status, n_refs)


def test_undivided_property_needs_no_floor(catastro):
    catastro["units"] = [_rcdnp("T", "OD", "OS", "0001")]
    assert ac.check_address("Calle Pepe y Ana Ficticio 26", "Zaragoza", "Zaragoza").status == ac.SINGLE


def test_not_called_missing_when_the_ign_knows_the_portal(catastro):
    catastro["ign"] = PostalResult(postal_code="50001", confidence="exact_number", source="cartociudad")
    r = ac.check_address("Calle Inventada Del Todo 26", "Zaragoza", "Zaragoza")
    assert r.status == ac.UNRESOLVED


def test_only_an_explicit_no_counts_as_missing(catastro):
    r = ac.check_address("Calle Pepe y Ana Ficticio 99", "Zaragoza", "Zaragoza")
    assert r.status == ac.NUMBER_NOT_FOUND and "números cercanos: 97" in r.detail
    catastro["error"] = "EL MUNICIPIO NO EXISTE."
    r = ac.check_address("Calle Pepe y Ana Ficticio 99", "Zaragoza", "Zaragoza")
    assert r.status == ac.UNRESOLVED


def test_one_shared_word_is_not_the_same_street(catastro):
    # The town has "FICTICIO, PEPE Y ANA" (surname first) but no "Calle Pepe".
    assert ac.find_streets("Calle Pepe", "Zaragoza", "Zaragoza") == []
    assert ac.find_streets("Calle Ficticio", "Zaragoza", "Zaragoza")[0][2] is False


def test_foral_provinces_and_unknown_towns_are_not_called_missing(catastro):
    assert ac.check_address("Calle Mayor 1", "Bilbao", "Bizkaia").status == ac.NOT_COVERED
    assert not catastro["calls"]
    assert ac.check_address("Calle Mayor 1", "Villainexistente", "Zaragoza").status == ac.UNRESOLVED


def test_bilingual_town_names(catastro):
    assert ac.catastro_town("Logroño/Logronyo", "La Rioja") == "LOGROÑO"
    assert ac.catastro_town("Logronyo/Logroño", "La Rioja") == "LOGROÑO"


def test_catastro_spelling_of_places():
    assert ac.catastro_province("Santa Cruz de Tenerife") == "S.C. TENERIFE"
    assert ac.catastro_province("Alicante") == "ALACANT"
    assert ac.catastro_province("León") == "LEON"
    assert ac._upper("Logroño") == "LOGROÑO"


@pytest.mark.parametrize(
    "text, parsed",
    [
        ("7ºA", ("", "7", "A")),
        ("escalera 2, piso 7º D", ("2", "7", "D")),
        ("piso 5º izquierda", ("", "5", "IZ")),
        ("planta 4ª, puerta E", ("", "4", "E")),
        ("bajo derecha", ("", "0", "DR")),
        ("4º piso, puerta 403", ("", "4", "403")),
        ("1º, 2ª", ("", "1", "2")),
        ("", ("", "", "")),
    ],
)
def test_parse_unit(text, parsed):
    assert ac.parse_unit(text) == parsed


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    init_leads_schema(c)
    c.execute(
        "INSERT INTO leads (id, causante, direccion, localidad, region, codigo_postal)"
        " VALUES (1, 'Pepe Ficticio Mur', 'Calle Pepe y Ana Ficticio 26', 'Zaragoza', 'Zaragoza', '50001')"
    )
    return c


def test_backfill_checks_once_and_again_when_the_address_changes(conn, catastro):
    assert ac.backfill_address_checks(conn)["checked"] == 1
    assert conn.execute("SELECT address_check FROM leads").fetchone()[0] == ac.NEEDS_UNIT
    assert ac.backfill_address_checks(conn)["checked"] == 0
    conn.execute("UPDATE leads SET direccion = direccion || ', escalera 2, 7º A'")
    assert ac.backfill_address_checks(conn)[ac.VERIFIED] == 1
    assert json.loads(conn.execute("SELECT address_refs FROM leads").fetchone()[0]) == ["1111111XM1111A0002AB"]


def test_backfill_network_failure_is_not_a_verdict(conn, catastro):
    catastro["down"] = True
    assert ac.backfill_address_checks(conn) == {"checked": 0, "failed": 1}
    assert not conn.execute("SELECT address_check FROM leads").fetchone()[0]
    catastro["down"] = False
    assert ac.backfill_address_checks(conn)["checked"] == 1


def test_missing_street_in_the_notary_town_is_only_a_doubt(conn, catastro):
    conn.execute("UPDATE leads SET direccion = 'Calle Inventada Del Todo 26'")
    ac.backfill_address_checks(conn)
    assert conn.execute("SELECT address_check FROM leads").fetchone()[0] == ac.STREET_NOT_FOUND
    conn.execute(
        "UPDATE leads SET address_checked_for = '', juzgado = 'Notaría De Juan Ficticio De Zaragoza'"
    )
    ac.backfill_address_checks(conn)
    status, detail = conn.execute("SELECT address_check, address_check_detail FROM leads").fetchone()
    assert status == ac.UNRESOLVED and "notaría" in detail


def test_sheet_tells_the_agent_not_to_pay_for_a_bad_address(conn, catastro):
    ac.backfill_address_checks(conn)
    row = dict(zip(HEADERS, build_rows(conn)[0], strict=True))
    assert "falta el piso" in row["Comprobación dirección"]
    assert row["Mejor vía registral"] == "Por finca — incompleto (falta el piso)"
    args = ("Calle X", "1", "50001", "Zaragoza", "")
    assert best_registry_route("", *args, ac.STREET_NOT_FOUND).startswith("No pedir")
    assert best_registry_route("", *args, ac.VERIFIED).startswith("Por finca (dirección")


# ── anti-hallucination gate ────────────────────────────────────────────────

NOTICE = """relativa al difunto DON PEPE FICTICIO MUR, con último domicilio en Zaragoza, calle Rosal
Inventado, números 16-18, piso 5º. Falleció el día 12 de marzo de 2.026. Son herederas sus hermanas
doña Ana y doña Luisa Ficticio Mur. Protocolo 451."""


def test_grounded_values_are_kept():
    data = {
        "deceased_name": "Pepe Ficticio Mur",
        "property_address": "C/ Rosal Inventado nº 16, 5º",
        "date_of_death": "2026-03-12",
        "list_of_heirs": ["Ana Ficticio Mur", "Luisa Ficticio Mur"],
    }
    assert drop_ungrounded(data, NOTICE) == (data, [])


def test_invented_values_are_dropped():
    out, dropped = drop_ungrounded(
        {
            "deceased_name": "Pepe Ficticio Soler",
            "property_address": "Calle Rosal Inventado 451",  # number printed, but elsewhere
            "date_of_death": "2026-03-15",
            "referencia_catastral": "1111111XM1111A0002AB",
            "list_of_heirs": ["Ana Ficticio Mur", "Carlos Ficticio Mur"],
        },
        NOTICE,
    )
    assert out["list_of_heirs"] == ["Ana Ficticio Mur"]
    assert not any(v for k, v in out.items() if k != "list_of_heirs")
    assert len(dropped) == 5


@pytest.mark.parametrize(
    "text",
    [
        "falleció el 12 de marzo de 2026",
        "falleció el 12/03/2026",
        "fallecido el doce de marzo de dos mil veintiséis",
        "falleció el día 12 de marzo del año 2.026",
    ],
)
def test_date_forms(text):
    assert SourceText(text).has_date("2026-03-12")
    assert not SourceText(text).has_date("2025-03-12")


def test_llm_output_goes_through_the_gate(monkeypatch):
    from nadia_ai.utils import extraction

    monkeypatch.setattr(
        extraction,
        "_extract_via_llm",
        lambda prompt: {
            "deceased_name": "Pepe Ficticio Mur",
            "list_of_heirs": ["Ana Ficticio Mur", "Marta Soler Gil"],
            "property_address": "Avenida Goya Nueva 44",
            "date_of_death": "2026-03-12",
            "referencia_catastral": None,
        },
    )
    out = extraction.extract_inheritance_data(NOTICE)
    assert out["property_address"] is None
    assert out["list_of_heirs"] == ["Ana Ficticio Mur"]
    assert out["date_of_death"] == "2026-03-12"
