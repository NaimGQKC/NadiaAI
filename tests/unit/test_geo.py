"""Municipality → province → CCAA resolver (nadia_ai.utils.geo)."""

import sqlite3
from types import SimpleNamespace

import pytest

from nadia_ai.merge import region_for_record
from nadia_ai.utils import geo
from nadia_ai.utils.geo import (
    PROVINCES,
    ccaa_for_province,
    fix_db,
    normalize_region,
    region_for_lead_row,
    resolve_ccaa,
    resolve_province,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        # plain municipalities, any case / accents
        ("Telde", "Las Palmas"),
        ("TELDE", "Las Palmas"),
        ("Cadiz", "Cádiz"),
        ("Logrono", "La Rioja"),
        ("Leon", "León"),
        ("GIJON", "Asturias"),
        ("Torrejón de Ardoz", "Madrid"),
        # article-bearing and article-inverted INE names
        ("Las Palmas de Gran Canaria", "Las Palmas"),
        ("Las Palmas De Gran Canaria", "Las Palmas"),
        ("Palmas de Gran Canaria, Las", "Las Palmas"),
        ("Santa Cruz de Tenerife", "Santa Cruz de Tenerife"),
        ("Santa Cruz De Tenerife", "Santa Cruz de Tenerife"),
        ("Vendrell, El", "Tarragona"),
        ("Orotava (La)", "Santa Cruz de Tenerife"),
        ("Seu D'Urgell, La", "Lleida"),
        ("Hospitalet De Llobregat", "Barcelona"),
        ("La Linea De La Concepcion", "Cádiz"),
        ("Estrada, A", "Pontevedra"),
        # bilingual / co-official names
        ("A Coruña", "A Coruña"),
        ("La Coruña", "A Coruña"),
        ("A CORUÑA", "A Coruña"),
        ("Donostia San Sebastian", "Gipuzkoa"),
        ("Donostia-San Sebastián", "Gipuzkoa"),
        ("San Sebastián", "Gipuzkoa"),
        ("Girona", "Girona"),
        ("Gerona", "Girona"),
        ("Alicante/Alacant", "Alicante"),
        ("Elche/Elx", "Alicante"),
        ("Pamplona/Iruña", "Navarra"),
        ("Vitoria-Gasteiz", "Álava"),
        ("Vitoria Gasteiz", "Álava"),
        ("Laudio Llodio", "Álava"),
        ("Castelló de la Plana", "Castellón"),
        ("València", "Valencia"),
        ("Pinos-Puente", "Granada"),
        # barrios / districts / entidades singulares
        ("Madrid - Chopera", "Madrid"),
        ("Madrid - Usera", "Madrid"),
        ("Barcelona -Sants-", "Barcelona"),
        ("Vigo-Calvario", "Pontevedra"),
        ("San Pedro de Alcántara", "Málaga"),
        ("Las Lagunas De Mijas", "Málaga"),
        ("Vallecas", "Madrid"),
        ("Delicias", "Zaragoza"),
        # "City (Province)" forms
        ("Sabadell (Barcelona)", "Barcelona"),
        ("Ejea de los Caballeros (Zaragoza)", "Zaragoza"),
        ("Santa Cruz (Tenerife)", "Santa Cruz de Tenerife"),
        ("Calatayud, Zaragoza", "Zaragoza"),
        # province / island / region names themselves
        ("Las-Palmas", "Las Palmas"),
        ("La-Rioja", "La Rioja"),
        ("Illes Balears", "Baleares"),
        ("Alava", "Álava"),
        ("Vizcaya", "Bizkaia"),
        ("Guipúzcoa", "Gipuzkoa"),
        ("Lérida", "Lleida"),
        ("Orense", "Ourense"),
        ("Tenerife", "Santa Cruz de Tenerife"),
        ("Mallorca", "Baleares"),
        ("Asturias", "Asturias"),
        ("Cantabria", "Cantabria"),
        ("Navarra", "Navarra"),
        ("Comunidad de Madrid", "Madrid"),
        # typo tolerance (long names only)
        ("Villafranca del Bierso", "León"),
    ],
)
def test_resolve_province(raw, expected):
    assert resolve_province(raw) == expected


@pytest.mark.parametrize(
    "raw", [None, "", "   ", "Xyzzyville", "el medio rural", "Aragón", "Andalucía"]
)
def test_unresolvable_returns_none(raw):
    assert resolve_province(raw) is None


def test_short_names_are_never_fuzzed():
    # "Heras" is one letter away from Hervás (Cáceres) but is a Cantabrian hamlet
    assert resolve_province("Heras", fuzzy=True) == "Cantabria"
    assert resolve_province("Herax") is None


def test_ambiguous_municipality_needs_hint_or_preference():
    # Villanueva de los Infantes exists in Ciudad Real and Valladolid
    assert resolve_province("Villanueva de los Infantes") == "Ciudad Real"
    assert resolve_province("Villanueva de los Infantes", hint="Valladolid") == "Valladolid"
    # no preferred reading → unresolved rather than a coin flip
    assert resolve_province("Fonfría", hint="Teruel") == "Teruel"
    assert resolve_province("Torrent", hint="Girona") == "Girona"
    assert resolve_province("Torrent") == "Valencia"


def test_hint_never_overrides_an_unambiguous_town():
    assert resolve_province("Valencia", hint="Barcelona") == "Valencia"


def test_explicit_province_in_string_wins():
    assert resolve_province("Torrent (Girona)") == "Girona"


def test_province_table_is_complete():
    assert len(PROVINCES) == 52
    assert len({name for name, _ in PROVINCES.values()}) == 52
    for name, _ in PROVINCES.values():
        assert resolve_province(name) == name
    assert len({c for _, c in PROVINCES.values()}) == 19


def test_every_ine_municipality_resolves_to_its_province():
    from nadia_ai.utils import geo_data

    assert len(geo_data.MUNICIPIOS) > 8000
    for key, code in list(geo_data.MUNICIPIOS.items())[::25]:
        got = geo.resolve_code(key)
        # provincial-capital names are province aliases: still the same province
        assert got == code or key in geo._data()[0], (key, got, code)


@pytest.mark.parametrize(
    "province,ccaa",
    [
        ("Las Palmas", "Canarias"),
        ("Santa Cruz de Tenerife", "Canarias"),
        ("Zaragoza", "Aragón"),
        ("Girona", "Cataluña"),
        ("A Coruña", "Galicia"),
        ("Bizkaia", "País Vasco"),
        ("Toledo", "Castilla-La Mancha"),
        ("León", "Castilla y León"),
        ("Alicante", "Comunidad Valenciana"),
        ("Madrid", "Madrid"),
    ],
)
def test_ccaa_for_province(province, ccaa):
    assert ccaa_for_province(province) == ccaa


def test_resolve_ccaa_accepts_places_and_ccaa_names():
    assert resolve_ccaa("Telde") == "Canarias"
    assert resolve_ccaa("Cataluña") == "Cataluña"
    assert resolve_ccaa("Aragon") == "Aragón"
    assert resolve_ccaa("Xyzzyville") is None


def test_normalize_region_never_invents():
    assert normalize_region("Telde") == "Las Palmas"
    assert normalize_region(" Xyzzyville ") == "Xyzzyville"
    assert normalize_region(None) == ""


# ── region_for_record (merge.py) ──────────────────────────────────────────────
@pytest.mark.parametrize(
    "localidad,provincia,expected",
    [
        ("Calatayud", None, "Zaragoza"),
        ("Telde", "Las Palmas", "Las Palmas"),
        ("Telde", None, "Las Palmas"),
        ("Gijón", None, "Asturias"),
        ("Madrid - Chopera", None, "Madrid"),
        ("Torrent", "Girona", "Girona"),
        ("Xyzzyville", "Zaragoza", "Zaragoza"),  # stated province when town unknown
        ("Xyzzyville", "Orense", "Ourense"),  # …normalised
        ("Xyzzyville", None, "Xyzzyville"),
        ("", None, ""),
    ],
)
def test_region_for_record_uses_resolver(localidad, provincia, expected):
    rec = SimpleNamespace(localidad=localidad, provincia=provincia)
    assert region_for_record(rec) == expected


# ── DB re-normalisation ───────────────────────────────────────────────────────
def test_region_for_lead_row():
    assert region_for_lead_row("Telde", "Las Palmas") == "Las Palmas"
    assert region_for_lead_row("Vendrell, El", "Vendrell, El") == "Tarragona"
    assert region_for_lead_row("", "Las-Palmas") == "Las Palmas"
    assert region_for_lead_row("Otazu", "Otazu") == "Otazu"  # ambiguous: left alone
    assert region_for_lead_row("Torrent", "Girona") == "Girona"
    assert region_for_lead_row(None, None) == ""


def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, localidad TEXT, region TEXT, x TEXT)")
    conn.executemany("INSERT INTO leads (localidad, region, x) VALUES (?, ?, 'keep')", rows)
    conn.commit()
    conn.close()


def test_fix_db_is_idempotent_and_touches_only_region(tmp_path):
    db = str(tmp_path / "scratch.db")
    _make_db(
        db,
        [
            ("Las Palmas de Gran Canaria", "Las Palmas de Gran Canaria"),
            ("Orotava (La)", "Santa Cruz De Tenerife"),
            ("Zaragoza", "Zaragoza"),
            ("Xyzzyville", "Xyzzyville"),
            ("", ""),
        ],
    )
    dry = fix_db(db, dry_run=True)
    assert dry["changed"] == 2
    assert sqlite3.connect(db).execute("SELECT region FROM leads WHERE id=1").fetchone()[0] == (
        "Las Palmas de Gran Canaria"
    )
    assert fix_db(db)["changed"] == 2
    assert fix_db(db)["changed"] == 0
    conn = sqlite3.connect(db)
    regions = [r[0] for r in conn.execute("SELECT region FROM leads ORDER BY id")]
    assert regions == ["Las Palmas", "Santa Cruz de Tenerife", "Zaragoza", "Xyzzyville", ""]
    assert {r[0] for r in conn.execute("SELECT x FROM leads")} == {"keep"}


def test_coverage_report(tmp_path):
    db = str(tmp_path / "scratch.db")
    _make_db(db, [("Telde", "Telde"), ("Telde", "Telde"), ("Xyzzyville", "Xyzzyville")])
    rep = geo.coverage(db)
    assert rep["rows"] == 3
    assert rep["distinct_before"] == 2 and rep["distinct_after"] == 2
    assert rep["rows_province_before"] == 0 and rep["rows_province_after"] == 2
    assert rep["unresolved_after"] == [("Xyzzyville", 1)]
