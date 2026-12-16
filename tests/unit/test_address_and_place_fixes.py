"""Regressions for the address/place bugs found in the Zaragoza lead-gap review."""

from types import SimpleNamespace

import pytest

from nadia_ai.catastro import _parse_address
from nadia_ai.merge import region_for_record
from nadia_ai.scrapers.boe import _iter_notarial_items, _notarial_city
from nadia_ai.utils.edict_parse import parse_domicile_street, parse_notaria_edict


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("calle Santander, número 32", ("CL", "SANTANDER", "32")),
        ("avenida Guillem Graell número 36", ("AV", "GUILLEM GRAELL", "36")),
        ("Calle Mayor 5", ("CL", "MAYOR", "5")),
        ("C/ Alfonso I, nº 12", ("CL", "ALFONSO I", "12")),
    ],
)
def test_parse_address_spelled_out_number(raw, expected):
    assert _parse_address(raw) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("falleció con último domicilio en la calle Peña Santa de Enol, nº 6, 8º C, el día", "Calle Peña Santa de Enol 6"),
        ("último domicilio en Logroño (La Rioja), en la Calle Villamediana 28, planta 6ª", "Calle Villamediana 28"),
        ("último domicilio sito en Avenida Marítima, número 25, 4º piso", "Avenida Marítima 25"),
        ("último domicilio en Zaragoza, en la calle Santander, número 32, falleció", "Calle Santander 32"),
        # notary's own office after the sentence end must NOT be returned
        ("último domicilio en Madrid. Notaría sita en calle Mayor 5", ""),
        ("sin domicilio alguno", ""),
    ],
)
def test_parse_domicile_street(text, expected):
    assert parse_domicile_street(text) == expected


def test_notaria_edict_exposes_street():
    out = parse_notaria_edict("falleció con último domicilio en Zaragoza, en la calle Santander, número 32, el día 3")
    assert out["street"] == "Calle Santander 32"


def test_notarial_city_multi_de():
    assert _notarial_city("JUAN PÉREZ DE LAS PALMAS DE GRAN CANARIA") == "Las Palmas de Gran Canaria"
    assert _notarial_city("ANA LÓPEZ DE EJEA DE LOS CABALLEROS") == "Ejea de los Caballeros"
    assert _notarial_city("MARÍA RUIZ DE TELDE") == "Telde"
    assert _notarial_city("SIN CIUDAD") is None


def test_iter_notarial_items_tracks_province_and_skips_other_sections():
    html = (
        '<h5>NOTARÍAS</h5><h6>ZARAGOZA</h6><li class="notif"><p>a</p></li>'
        '<h6>A CORUÑA</h6><li class="notif"><p>b</p></li>'
        '<h5>REGISTROS</h5><li class="notif"><p>c</p></li>'
    )
    assert list(_iter_notarial_items(html)) == [("Zaragoza", "<p>a</p>"), ("A Coruña", "<p>b</p>")]


def test_region_for_record_prefers_mapped_town_then_province():
    assert region_for_record(SimpleNamespace(localidad="Calatayud", provincia=None)) == "Zaragoza"
    assert region_for_record(SimpleNamespace(localidad="Telde", provincia="Las Palmas")) == "Las Palmas"
    assert region_for_record(SimpleNamespace(localidad="Telde", provincia=None)) == "Telde"


def test_ocr_degrades_gracefully(monkeypatch):
    from nadia_ai.utils import pdf_text

    monkeypatch.setattr(pdf_text, "_ocr_engine", None)
    monkeypatch.setattr(pdf_text, "_ocr_unavailable", True)
    assert pdf_text.ocr_pdf_bytes(b"%PDF-1.4 not really") == ""
    assert pdf_text.pdf_bytes_to_text(b"garbage") == ""
