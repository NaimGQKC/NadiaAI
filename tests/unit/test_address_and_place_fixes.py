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
    # municipality resolves to its province even without a stated one …
    assert region_for_record(SimpleNamespace(localidad="Telde", provincia=None)) == "Las Palmas"
    # … and a locality nobody knows keeps its own name (no regression)
    assert region_for_record(SimpleNamespace(localidad="Xyzzyville", provincia=None)) == "Xyzzyville"


def test_ocr_degrades_gracefully(monkeypatch):
    from nadia_ai.utils import pdf_text

    monkeypatch.setattr(pdf_text, "_ocr_engine", None)
    monkeypatch.setattr(pdf_text, "_ocr_unavailable", True)
    assert pdf_text.ocr_pdf_bytes(b"%PDF-1.4 not really") == ""
    assert pdf_text.pdf_bytes_to_text(b"garbage") == ""


@pytest.mark.parametrize(
    "text,name",
    [
        ("acta, relativa al difunto DON TOMAS ORELLANA LOPEZ, con DNI número 11111111H, fallecido", "Tomas Orellana Lopez"),
        ("declaración de herederos AB-INTESTATO de don Ángel Dieste Lobera, que falleció en Zaragoza", "Ángel Dieste Lobera"),
        ("Herederos Abintestato del finado DON JOSÉ DE LA FUENTE JIMÉNEZ, nacido en Ávila", "José de la Fuente Jiménez"),
        ("Declaración de Herederos Ab Intestado de Doña Manuela Pérez Cabrerizo, con D.N.I número 27, quién", "Manuela Pérez Cabrerizo"),
        ("ACTA DE NOTORIEDAD PARA DECLARACIÓN DE HEREDEROS ABINTESTATO de su padre DON JULIÁN PEREA MUÑOZ fallecido el", "Julián Perea Muñoz"),
        ("abintestato de colaterales de DOÑA FRANCISCA VICTORIA BARRETO MARRERO, autorizado", "Francisca Victoria Barreto Marrero"),
        ("ab-intestato de conformidad con el art. 56 de la Ley del Notariado, que falleció", ""),
    ],
)
def test_parse_causante_body(text, name):
    from nadia_ai.utils.edict_parse import parse_causante_body

    assert parse_causante_body(text) == name


def test_parse_death_date():
    from nadia_ai.utils.edict_parse import parse_death_date

    assert parse_death_date("fallecido el día 11 de agosto de 2.026, siendo") == "2026-08-11"
    assert parse_death_date("que falleció en Zaragoza el día 17 de septiembre de 2026") == "2026-09-17"
    assert parse_death_date("falleció el 11 de Diciembre de 2025") == "2025-12-11"
    # birth dates / protocol dates must not be read as the death date
    assert parse_death_date("nacido el día 3 de diciembre de 1950, protocolo de 2026") == ""


def test_parse_domicile_unit():
    from nadia_ai.utils.edict_parse import parse_domicile_unit as u

    assert u("último domicilio en la calle Peña Santa de Enol, nº 6, 8º C, el día") == "8º C"
    assert u("último domicilio en Oviedo, Calle Bermúdez de Castro, número 76, planta 4ª, puerta E. II.-Que") == "planta 4ª, puerta E"
    assert u("último domicilio en El Prat, calle Estany de la Murtra, número 2, piso 2º, puerta 2ª, el día 25") == "piso 2º, puerta 2ª"
    assert u("último domicilio en Zaragoza, en la calle Santander, número 32, falleció") == ""


def test_parse_causante_id():
    from nadia_ai.utils.edict_parse import parse_causante_id as i

    assert i("de Alberto Fernandez Leal, con DNI número 22222222J, quien falleció", "Alberto Fernandez Leal") == "22222222J"
    assert i("Manuela Pérez Cabrerizo, con D.N.I número 44.444.444-A, quién", "Manuela Pérez Cabrerizo") == "44444444A"
    # masked IDs and IDs that belong to the requester are not returned
    assert i("Pilar Rodríguez Jiménez, con Documento Nacional de Identidad número ***04K c", "Pilar Rodríguez Jiménez") == ""
    assert i("Juan Pérez Ruiz, a requerimiento de Doña Ana Gil con DNI 12345678Z", "Juan Pérez Ruiz") == ""


def test_clean_domicile_city():
    from nadia_ai.utils.edict_parse import clean_domicile_city as c

    assert c("Logroño (La Rioja)") == "Logroño"
    assert c("esta última localidad") == ""
    assert c("19005 Guadalajara") == "Guadalajara"


def test_causante_id_requires_full_name_match():
    from nadia_ai.utils.edict_parse import parse_causante_id as i

    txt = "a instancia de don Javier Cosío González, con NIF número 33333333P, de su abuelo, don Javier Cosío Mazón, fallecido"
    assert i(txt, "Javier Cosío Mazón") == ""  # the ID is the requester's


def test_death_date_is_the_deceased_not_a_relative():
    from nadia_ai.utils.edict_parse import parse_death_date

    t = ("relativa al difunto DON AGUSTÍN PÉREZ-LIZANO ROYO, nacido en Zaragoza, el 23 de junio de 1936. "
         "Que su hijo, DON BORIS PÉREZ, falleció en La Habana, el día 21 de noviembre de 2004, careciendo")
    assert parse_death_date(t, "Agustín Pérez-Lizano Royo") == ""
    assert parse_death_date("don Ángel Dieste Lobera, que falleció en Zaragoza el día 17 de septiembre de 2026", "Ángel Dieste Lobera") == "2026-09-17"
