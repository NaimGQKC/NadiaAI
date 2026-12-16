"""The daily notary list: cache, expiry, retries and the workbook. Invented data."""

from datetime import date

import openpyxl

from nadia_ai import notary_list

TODAY = date(2026, 12, 16)
NOTICE = (
    "Acta de declaración de herederos abintestato de don Zacarías Ombrete Luna, con último "
    "domicilio en calle Mayor de Prueba 26. Herederos: su hija doña Rita Ombrete Gil."
)
DATA = {
    "causantes": [
        {
            "nombre": "Zacarías Ombrete Luna",
            "ultimo_domicilio": "calle Mayor de Prueba 26",
            "municipio": "Zaragoza",
        }
    ],
    "herederos": [{"nombre": "Rita Ombrete Gil", "parentesco": "hija"}],
}


def item(n, province="ZARAGOZA", day="2026-12-15"):
    return {"id": f"BOE-N-{n}", "province": province, "url": f"https://x/{n}", "day": day}


def run(cache, items, extract=lambda text: DATA, text=NOTICE, calls=None):
    def fetch_text(url):
        if calls is not None:
            calls.append(url)
        return text

    return notary_list.update(
        cache,
        items,
        fetch_text=fetch_text,
        extract=extract,
        lookup_rc=lambda province, town, address: "1234567AB1234C",
        today=TODAY,
    )


def test_new_notice_is_processed_with_cadastral_reference():
    cache = {}

    stats = run(cache, [item(1)])

    assert stats["added"] == 1
    record = cache["BOE-N-1"]["record"]
    assert record["ref_catastral"] == "1234567AB1234C"
    assert cache["BOE-N-1"]["first_seen"] == "2026-12-16"


def test_processed_notice_is_not_downloaded_again():
    cache, calls = {}, []
    run(cache, [item(1)], calls=calls)

    run(cache, [item(1)], calls=calls)

    assert calls == ["https://x/1"]


def test_notice_is_retried_when_extraction_fails():
    cache = {}

    stats = run(cache, [item(1)], extract=lambda text: None)

    assert cache == {}
    assert stats["failed"] == 1


def test_notice_is_retried_when_download_is_empty():
    cache = {}

    run(cache, [item(1)], text="")

    assert cache == {}


def test_land_registry_notice_is_remembered_without_calling_the_model():
    cache = {}

    def never(text):
        raise AssertionError("model called for a non-declaration")

    run(cache, [item(1)], extract=never, text="Inmatriculación de finca. Herederos de X.")

    assert cache["BOE-N-1"]["record"] is None
    assert cache["BOE-N-1"]["reason"] == ""


def test_entries_older_than_ninety_days_are_forgotten():
    cache = {"BOE-N-old": {"day": "2026-09-01", "record": None, "reason": ""}}

    run(cache, [])

    assert cache == {}


def test_workbook_separates_zaragoza_and_puts_street_addresses_first(tmp_path):
    cache = {}
    run(cache, [item(1, day="2026-12-01"), item(2, "HUESCA")])
    town_only = {**DATA, "causantes": [{**DATA["causantes"][0], "ultimo_domicilio": None}]}
    run(cache, [item(3, day="2026-12-15")], extract=lambda text: town_only)

    path = notary_list.write_workbook(cache, tmp_path / "list.xlsx", today=TODAY)

    book = openpyxl.load_workbook(path)
    assert book.sheetnames == ["Zaragoza", "Huesca y Teruel", "Descartados", "Guía"]
    zaragoza = list(book["Zaragoza"].iter_rows(values_only=True))
    header = zaragoza[0]
    links = [row[header.index("Aviso BOE")] for row in zaragoza[1:]]
    assert links == ["https://x/1", "https://x/3"]
    assert len(list(book["Huesca y Teruel"].iter_rows())) == 2


def test_estate_without_assets_is_rejected_without_calling_the_model():
    cache = {}

    def never(text):
        raise AssertionError("model called for an estate with no assets")

    run(cache, [item(1)], extract=never, text=NOTICE + " Sin bienes recobrables.")

    assert cache["BOE-N-1"]["reason"] == "el aviso dice que no hay bienes"


def test_old_workbooks_are_deleted(tmp_path):
    old = tmp_path / "herederos_aragon_2026-09-01.xlsx"
    recent = tmp_path / "herederos_aragon_2026-12-01.xlsx"
    other = tmp_path / "notes.xlsx"
    for path in (old, recent, other):
        path.write_bytes(b"")

    notary_list.delete_expired_workbooks(tmp_path, today=TODAY)

    assert sorted(p.name for p in tmp_path.iterdir()) == [recent.name, other.name]
