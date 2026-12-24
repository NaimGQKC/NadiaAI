"""Notary contact, heirs, death date, address and Tablón-OCR parsing for notarial edicts.

Every fixture is SYNTHETIC: invented people, numbers, IDs and mailboxes that reproduce the
wording and layout of real BOE-N notices and of OCR'd Tablón de Zaragoza scans (OCR quirks
kept: no accents, glued words, "Dona"). No real person, DNI, phone or e-mail appears here.
"""

import datetime
import json
import sqlite3

import pytest

from nadia_ai.merge import init_leads_schema
from nadia_ai.utils import edict_parse
from nadia_ai.utils.edict_parse import (
    EDICT_PARSE_VERSION,
    MAX_PARSE_ATTEMPTS,
    backfill_edict_contacts,
    clean_domicile_city,
    junk_causante,
    parse_causante_body,
    parse_death_date,
    parse_domicile_street,
    parse_heirs,
    parse_notaria_edict,
    parse_notary_contact,
    parse_notary_signer,
    valid_es_phone,
    valid_spanish_id,
)

# ── synthetic Tablón OCR ─────────────────────────────────────────────────────
TABLON_A = (
    "Don Mario Modelo Prueba, Notario del Ilustre Colegio deAragon,HAGOSABER: Que se esta "
    "tramitando en mi Notaria sita en Zaragoza, calle Coso, 66, 3° F, acta de notoriedad para "
    "declaracion de herederos abintestato delcausante don Luis Francisco Muestra Ficticio nacido el dia "
    "17 de octubre de 1960 en Zaragoza (Zaragoza) y fallecido el dia 29 de agosto de 2025 en "
    "Zaragoza (Zaragoza), en estado de soltero, siendo su ultimo domicilio en Zaragoza, en la calle "
    "Santander, numero 32; a instancia de su tia dona Teresa Pilar Ficticia Modelo. Lo que se pone en "
    "conocimiento de cualquier persona que pueda verse afectada por este expediente, a efectos de "
    "lo dispuesto en el numero 2 del articulo 56 de la Ley del Notariado por ignorase la identidad "
    "de alguno de los interesados, a fin de que, en el plazo de un mes a contar desde la publicacion "
    "de este anuncio, pueda comparecer en mi Notaria para alegar lo que estime oportuno. "
    "Zaragoza a 20 de noviembre de 2026. - Folio 1 -"
)
TABLON_B = (
    "TIMBRE 0512020 AnaIsabel Nuñez Sintetica,Notario del llustre Colegio de Aragon, con residencia en "
    "la Capital, Paseo Independencia,34, principal derecha. HAGO CONSTAR Que en virtud de acta "
    "autorizada bajo mi fe el dia dieciocho de noviembre de dos mil veintiseis bajoelnumero "
    "2.386deordende protocolo,se esta tramitando Acta de Notoriedad para acreditar quiénes son las "
    "unicas personas llamadas a la sucesion abintestato de Dona Antonia Modelo Sintetica, designando "
    "como tales, de todos sus bienes, a sus dos hermanos sobrevivientes, Dona Carmen Modelo Sintetica "
    "y Don Jose Luis Modelo Sintetica, por derecho propio, una cuarta parte a cada uno de ellos. "
    "Enlacitadaactasehanhechoconstarlossiguientesextremos: Que Dona Antonia Modelo Sintetica, nacida "
    "en Zuheros(Cordoba), el dia veintiocho de julio de mil novecientos cuarenta y nueve, hija de "
    "los conyuges Don Antonio y Dona Carmen, fallecio en Zaragoza, el dia diez de julio de dos mil "
    "veintiseis, ostentando al tiempo de su fallecimiento la nacionalidad espanola."
)


# ── phone / email ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text,phone,email",
    [
        ("Notario, con despacho en 33004 Ciudad, calle Falsa, número 2 (teléfono 984112233; "
         "notaria@notaria-ejemplo.es; www.notaria-ejemplo.es), hago saber:", "984112233", "notaria@notaria-ejemplo.es"),
        ("Calle Ficticia 18 bajos, C.P. 25700 Villa (Lleida) Teléfono: 973 41 20 07 "
         "e-mail: oficina@correo-ejemplo.org Villa, 25 de noviembre", "973412007", "oficina@correo-ejemplo.org"),
        # the fax number must never be taken for the phone
        ("de Villanueva, (Teléfono 926515942, Fax 926515943). Hago constar", "926515942", ""),
        ("(Tel 938 574 848 / Fax 936 398 308; info@notaria-ejemplo.es). Art. 56", "938574848", "info@notaria-ejemplo.es"),
        ("Madrid (Tf. 976 080292) para alegar cuanto tengan por conveniente", "976080292", ""),
        ("cita previa en el teléfono 981 767 504. Porto, 14 de diciembre", "981767504", ""),
        ("con número de teléfono 954546207. Sevilla, 23 de noviembre", "954546207", ""),
        ("y con teléfono número 954.546.207. Sevilla, 5 de noviembre", "954546207", ""),
        ("CORREO ELECTRÓNICO: info@notaria-ejemplo.com TLFNO: 937700949 En VILLA", "937700949", "info@notaria-ejemplo.com"),
        ("previa cita en cita@notaria-ejemplo.es o llamando al 91 005 47 40, en el plazo", "910054740", "cita@notaria-ejemplo.es"),
        ("con teléfono de contacto 978 75 05 95 o bien al mail: notaria.villa@correo-ejemplo.com se está",
         "978750595", "notaria.villa@correo-ejemplo.com"),
        ("Teléfono de la notaría: 972875958 y correo electrónico de la notaría: villa@correo-ejemplo.com En Villa",
         "972875958", "villa@correo-ejemplo.com"),
        ("con teléfono +34 976 12 34 56 para citas", "976123456", ""),
    ],
)
def test_notary_contact_formats(text, phone, email):
    assert parse_notary_contact(text) == (phone, email)


@pytest.mark.parametrize(
    "text",
    [
        "con DNI número 00000000T, quien falleció el 12 de mayo de 2026, protocolo 2.386/2026, C.P. 25700",
        "NIF 976123456 del requirente",
        "el requirente, Don Juan Modelo, teléfono 600 11 22 33, solicita",
        "la heredera Doña Ana Ficticia (teléfono 655443322) reside",
        "teléfono 123456789", "teléfono 803 123 456", "teléfono 666666666", "tel 12 34 56",
        "escriba a notificaciones@boe.es para dudas",
        "d0b9d037690069fc5e0b5e756dc74e82de16b00c-6202-N-EOB :evc se.eob.www//:sptth",
        "",
    ],
)
def test_notary_contact_rejects_noise(text):
    assert parse_notary_contact(text) == ("", "")


def test_valid_es_phone():
    assert valid_es_phone("976123456") and valid_es_phone("612345678") and valid_es_phone("712345678")
    assert not valid_es_phone("512345678") and not valid_es_phone("752345678")
    assert not valid_es_phone("97612345") and not valid_es_phone("905123456")


# ── causante from the body (regressions) ─────────────────────────────────────
def test_causante_never_the_parents_named_after_hija_de():
    # The deceased is glued to "hija" ("…ALONSOhija"): the old cue fell through to the parents.
    t = ("Que en mi Notaría se tramita acta de notoriedad de declaración de herederos abintestato de DOÑA MARIA "
         "ANGELES MUESTRA PRUEBAhija de don Bernardino y de doña Isabel, nacida el 25 de octubre de 1953 en Mieres, "
         "falleció en su domicilio, el día 10 de noviembre de 2026.")
    assert parse_causante_body(t) == "Maria Angeles Muestra Prueba"
    only_parents = "acta de notoriedad. hija de don Bernardino y de doña Isabel, nacida el 25 de octubre de 1953 en Mieres"
    assert parse_causante_body(only_parents) == ""


def test_causante_fallecimiento_cue_beats_predeceased_sibling():
    t = ("acta de notoriedad de declaración de herederos abintestato con motivo del fallecimiento de Don Jesús "
         "Fernando Modelo Prueba, acaecido en Villa, el día 22 de Febrero de 2.026. Su hermano Don José Francisco "
         "Modelo Prueba había fallecido en 1999. Don José Francisco Modelo Prueba ha tenido dos hijos.")
    assert parse_causante_body(t) == "Jesús Fernando Modelo Prueba"


def test_causante_requires_no_relative_before_name():
    # "casado con doña X, nacida …" / "viudo de doña X, nacida" are spouses, not the deceased
    assert parse_causante_body("estado de casado con doña Lucía Falsa Modelo, nacida en Madrid el 3 de mayo") == ""


def test_junk_causante():
    assert junk_causante("Bernardino y de doña Isabel")
    assert junk_causante("José Francisco Villoria Trasmonte ha")
    assert not junk_causante("Raimundo Casado Cembranos")  # "Casado" is a surname


# ── death date ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text,expected",
    [
        ("fallecio en Zaragoza, el dia diez de julio de dos mil veintiseis, ostentando", "2026-07-10"),
        ("fallecido el día el día veintiuno de abril de dos mil veintiséis, sin haber", "2026-04-21"),
        ("fallecido en Villa el ocho de marzo de dos mil veintiséis, según el certificado", "2026-03-08"),
        ("falleció el treinta y uno de agosto de dos mil veinticinco.", "2025-08-31"),
        ("fallecido en Vinaròs el día 22 de septiembre del año 2026, en estado", "2026-09-22"),
        ("fallecido en X el diecinueve de febrero de mil novecientos noventa y ocho. Que", "1998-02-19"),
        ("falleció el 17 de septiembre de 2026", "2026-09-17"),
        ("cuyo fallecimiento ocurrió el día 13/4/2022 en Alicante", "2022-04-13"),
        # invalid / implausible: no date rather than a wrong one
        ("falleció el treinta y uno de febrero de dos mil veintiséis", ""),
        ("falleció el diez de julio de dos mil", ""),
        ("falleció el 3 de mayo de 1975", ""),  # before 1990
        ("falleció el 3 de mayo de 2999", ""),  # in the future
        ("nacida en Madrid el veintiocho de julio de mil novecientos cuarenta y nueve, hija de Don A", ""),
    ],
)
def test_parse_death_date(text, expected):
    assert parse_death_date(text) == expected


def test_death_date_not_the_birth_date_after_fallecimiento():
    t = ("declaración de herederos de doña Cristina Ficticia Modelo. La causante, de nacionalidad española al tiempo de "
         "su fallecimiento, nació el 30 de mayo de 1974 en Constanta, era hija de don Ion y doña Lucia.")
    assert parse_death_date(t, "Cristina Ficticia Modelo") == ""


def test_death_date_spelled_out_beats_a_relatives_digit_date():
    t = ("Doña Ana Prueba Modelo, nacida el 3 de enero de 1950, hija de los cónyuges don Pedro y doña Luisa (fallecidos el "
         "03/05/1990 y el 1/2/2001), falleció en Villa el día treinta de marzo de dos mil veintiséis.")
    assert parse_death_date(t, "Ana Prueba Modelo") == "2026-03-30"


@pytest.mark.parametrize(
    "t",
    [
        "Doña Ana Prueba Modelo, hija de los cónyuges don Pedro y doña Luisa, fallecidos el 3 de mayo de 2001.",
        "Doña Ana Prueba Modelo (su hijo Don Luis Prueba, fallecido el 21 de noviembre de 2004), sin descendientes.",
        "Doña Ana Prueba Modelo tuvo dos hijas, una hija llamada Doña Laura Prueba Modelo, fallecida el 13 de diciembre de 1996.",
        "Doña Ana Prueba Modelo; su marido don Juan Pérez falleció el 5 de abril de 2010.",
        "Doña Ana Prueba Modelo; don Gregorio Pérez Batista falleció con anterioridad, el día 19 de julio de 2007.",
        "Doña Ana Prueba Modelo, heredan todos, excepto Doña Petra Gil, quien falleció el 24 de junio de 2001.",
    ],
)
def test_death_date_ignores_relatives(t):
    assert parse_death_date(t, "Ana Prueba Modelo") == ""


def test_death_date_name_absent_or_ambiguous_is_empty():
    t = "Doña Ana Prueba Modelo falleció el 5 de abril de 2025."
    assert parse_death_date(t, "Otra Persona Distinta") == ""
    # nameless: two different plausible dates → can't tell which is the deceased's
    assert parse_death_date("falleció el 5 de abril de 2025; falleció el 6 de mayo de 2025") == ""
    assert parse_death_date("falleció el 5 de abril de 2025") == "2025-04-05"


def test_death_date_is_a_real_past_date():
    today = datetime.date.today()
    future = today + datetime.timedelta(days=40)
    assert parse_death_date(f"falleció el {future.day} de enero de {future.year + 1}") == ""


# ── street / city ────────────────────────────────────────────────────────────
def test_street_not_the_notarys_office_after_domicile_sentence():
    t = ("falleció en Madrid el 16 de mayo de 2026, donde tuvo su último domicilio. Por la presente, se cita a otros "
         "posibles herederos a comparecer en mi notaría, c/ Almagro 38, planta 1ª.")
    assert parse_domicile_street(t) == ""
    t2 = ("Yo, Notario, en mi notaría sita en la calle Gran Vía 12, hago constar: falleció con último domicilio en "
          "calle Gran Vía 12, de Madrid.")
    assert parse_domicile_street(t2) == ""  # same address is printed as the office


@pytest.mark.parametrize(
    "t,expected",
    [
        ("último domicilio en calle Serrano 45, falleció", "Calle Serrano 45"),
        ("último domicilio en la calle Conde Toreno, número 49, falleció", "Calle Conde Toreno 49"),
        ("último domicilio en calle Mayor nº 4, planta 2", "Calle Mayor 4"),
        ("último domicilio en calle Marqués de Prueba, número 14", "Calle Marqués de Prueba 14"),
        ("último domicilio en calle calle Marqués de Prueba 42, de Gijón", "Calle Marqués de Prueba 42"),
        ("último domicilio en la calle Calle Mayor 7", "Calle Mayor 7"),
    ],
)
def test_street_names_keep_their_ending_and_via_not_repeated(t, expected):
    assert parse_domicile_street(t) == expected


@pytest.mark.parametrize("raw", ["España", "Avda", "URB", "Ronda del Secanillo", "España en Carretera a San Clodio",
                                 "esta última localidad", "Rúa Irida", "Calle Real"])
def test_city_junk_rejected(raw):
    assert clean_domicile_city(raw) == ""


@pytest.mark.parametrize("raw,expected", [("Logroño (La Rioja)", "Logroño"), ("Ronda", "Ronda"),
                                          ("el Lugar de Moreda", "Moreda"), ("la ciudad de Gijón", "Gijón")])
def test_city_kept(raw, expected):
    assert clean_domicile_city(raw) == expected


# ── requester / heirs ────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Que, a instancia de Dª. Rosa Muestra Prueba y Dª. Francisca Muestra Prueba, se sigue ante mi acta "
         "para la declaración de herederos abintestato de D. Juan Ficticio Borras, vecino",
         ["Rosa Muestra Prueba", "Francisca Muestra Prueba"]),
        ("hago constar que en mi Notaría, a instancia de Doña MARIA OLAYA PRUEBA GOMEZ, con DNI. 00000000T, se está "
         "tramitando acta para la declaración de herederos abintestato de su prima, Doña MARIA DEL CARMEN FALSA "
         "SAN JOSE, fallecida", ["Maria Olaya Prueba Gomez"]),
        ("a requerimiento de don Gian Luis del Modelo Nava, Acta de requerimiento de declaración de notoriedad de "
         "herederos de su padre, don Juan Jose Ficticio Valero, fallecido en Madrid", ["Gian Luis del Modelo Nava"]),
        ("habiéndose propuesto como sus herederos abintestato a sus hijos DON MANUEL MUESTRA MUESTRA, DON RICARDO "
         "MUESTRA MUESTRA y DON JESUS MUESTRA MUESTRA, sin perjuicio del usufructo de la viuda Doña Ana Pérez Gil.",
         ["Manuel Muestra Muestra", "Ricardo Muestra Muestra", "Jesus Muestra Muestra"]),
        ("Reclaman la herencia, sus hermanos DOÑA MARIA ISABEL, DOÑA MARIA CRISTINA MATILDE Y DOÑA BEATRIZ DOLORES "
         "PRUEBA BLANCO y sus sobrinos DON IGNACIO MANUEL y DON ANDRES ANDUIZA CEBRIAN (hijos de Doña Maria Marta "
         "Prueba Blanco).", ["Beatriz Dolores Prueba Blanco"]),
        ("Se pretende declarar herederos a sus tres hermanos: DOÑA ELENA SINTETICA GARCIA, DON PABLO SINTETICO GARCIA y "
         "DOÑA ROSA SINTETICA GARCIA; Lo que se hace público", ["Elena Sintetica Garcia", "Pablo Sintetico Garcia",
                                                                "Rosa Sintetica Garcia"]),
    ],
)
def test_parse_heirs_positive(text, expected):
    assert parse_heirs(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "declaración de herederos abintestato de madre, doña María Rosario Falsa Modelo, mayor de edad",
        "herederos de su padre, don Juan Jose Ficticio Valero, fallecido en Madrid",
        "Reclaman la herencia, su hija DOÑA MARIA CORONACION MUESTRA RIVERA, hoy fallecida. La requirente",
        "a sus sobrinos, hijos del sobrino de la causante, don José Jiménez Falso, fallecido el día",
        "El Notario. D./Dña. Julián Notario Modelo 0123456789abcdef",
        "a instancia de parte interesada se inició el procedimiento de Declaración de Herederos de Julio Ficticio",
        "a requerimiento de la persona titular del DNI 00000000T se está tramitando",
        "solicitado por parte de don Manuel-Benjamín y don Miguel, la declaración de herederos",
        "",
    ],
)
def test_parse_heirs_negative(text):
    assert parse_heirs(text) == []


def test_parse_heirs_never_returns_causante_or_notary():
    text = "a instancia de Don Julio Ficticio Reyes, se tramita la herencia de Don Julio Ficticio Reyes"
    assert parse_heirs(text, causante="Julio Ficticio Reyes") == []
    text2 = "a requerimiento de DOÑA GLORIA MODELO TEBAR, DON RAFAEL CEPEDA PRUEBA, se tramita"
    assert parse_heirs(text2, notary="RAFAEL CEPEDA PRUEBA") == ["Gloria Modelo Tebar"]


# ── Tablón scans (OCR text) ──────────────────────────────────────────────────
def test_tablon_ocr_a():
    out = parse_notaria_edict(TABLON_A)
    assert out["causante"] == "Luis Francisco Muestra Ficticio"
    assert out["street"] == "Calle Santander 32"
    assert out["death_date"] == "2025-08-29"
    assert out["notary"] == "MARIO MODELO PRUEBA"  # signature line (no BOE-N header in a scan)
    assert out["heirs"] == ["Teresa Pilar Ficticia Modelo"]


def test_tablon_ocr_b_spelled_out_date_and_heirs():
    out = parse_notaria_edict(TABLON_B)
    assert out["causante"] == "Antonia Modelo Sintetica"
    assert out["death_date"] == "2026-07-10"
    assert out["heirs"] == ["Carmen Modelo Sintetica", "Jose Luis Modelo Sintetica"]
    assert parse_notary_signer(TABLON_B) == "ANAISABEL NUÑEZ SINTETICA"


def test_causante_hint_anchors_death_date_and_id():
    t = ("NOTARÍA DE PEDRO NOTARIO MODELO DE VILLA. Acta de notoriedad de declaración de herederos de don Luis "
         "Prueba Modelo, con DNI 11111111H, nacido el 2 de enero de 1950, falleció el 4 de junio de 2026. Su hermano "
         "don Hugo Prueba Modelo, con DNI 87654321X, falleció el 1 de mayo de 2020.")
    out = parse_notaria_edict(t, causante="Hugo Prueba Modelo")
    assert out["causante"] == "Hugo Prueba Modelo"
    assert out["causante_id"] == "87654321X" and out["death_date"] == "2020-05-01"
    assert parse_notaria_edict(t)["causante_id"] == "11111111H"


def test_valid_spanish_id_checks_letter():
    assert valid_spanish_id("12345678Z") and valid_spanish_id("00000000T") and valid_spanish_id("X0000000T")
    assert not valid_spanish_id("12345678A") and not valid_spanish_id("")


# ── backfill ─────────────────────────────────────────────────────────────────
BOE_N = (
    "NOTARÍA DE PEDRO NOTARIO MODELO DE PORTO. Anuncio de notificación de 14 de diciembre de 2026 "
    "en procedimiento de declaración de herederos ab intestato de don Pedro Lago Ficticio, con DNI 12345678Z, "
    "que falleció el 3 de noviembre de 2026, con último domicilio en Calle Real 5, a instancia de Doña Ana "
    "Lago Prueba, con DNI 11111111H. cita previa en el teléfono 981 767 504 y correo "
    "notaria.porto@correo-ejemplo.com. Porto, 14 de diciembre de 2026.- El Notario."
)


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_leads_schema(conn)
    return conn


def _lead(conn, subsource, url, **kw):
    cols = {"causante": "", "heir_names_json": "[]", "sources": "[]", "source_urls": json.dumps([url]),
            "subsource": subsource, "localidad": "", "region": ""}
    cols.update(kw)
    cur = conn.execute(
        f"INSERT INTO leads ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", tuple(cols.values())
    )
    conn.commit()
    return cur.lastrowid


def _row(conn, lid):
    return dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lid,)).fetchone())


def _boe(monkeypatch, text_or_fn):
    import nadia_ai.scrapers.boe as boe

    monkeypatch.setattr(boe, "extract_pdf_text", text_or_fn if callable(text_or_fn) else (lambda url: text_or_fn))
    monkeypatch.setattr(edict_parse, "_sleep", lambda s: None)


def test_backfill_boen_writes_phone_email_heirs(monkeypatch):
    _boe(monkeypatch, BOE_N)
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/diario_boe/txt.php?id=BOE-N-2026-1")
    stats = backfill_edict_contacts(conn)
    r = _row(conn, lid)
    assert stats["phone"] == 1 and stats["email"] == 1  # `phone` used to be hard-wired to 0 for notarial
    assert r["contact_phone"] == "981767504" and r["contact_email"] == "notaria.porto@correo-ejemplo.com"
    assert r["juzgado"] == "PEDRO NOTARIO MODELO"
    assert json.loads(r["heir_names_json"]) == ["Ana Lago Prueba"] and r["heir_name"] == "Ana Lago Prueba"
    assert r["date_of_death"] == "2026-11-03" and r["nif"] == "12345678Z"
    assert r["causante"] == "Pedro Lago Ficticio" and r["causante_norm"] == "pedro lago ficticio"
    assert r["edict_parse_v"] == EDICT_PARSE_VERSION and r["contact_source"] == "notaria"


def test_backfill_does_not_clobber_existing_contact(monkeypatch):
    _boe(monkeypatch, BOE_N)
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/x", contact_phone="976000111", heir_names_json='["Ana Lago Prueba"]',
                causante="Pedro Lago Ficticio")
    backfill_edict_contacts(conn)
    r = _row(conn, lid)
    assert r["contact_phone"] == "976000111"
    assert json.loads(r["heir_names_json"]) == ["Ana Lago Prueba"]


def test_backfill_rereads_boen_after_version_bump(monkeypatch):
    _boe(monkeypatch, BOE_N)
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/x", contact_source="notaria", edict_parse_v=EDICT_PARSE_VERSION - 1)
    done = _lead(conn, "BOE-N", "https://www.boe.es/y", contact_source="notaria", edict_parse_v=EDICT_PARSE_VERSION)
    assert backfill_edict_contacts(conn)["scanned"] == 1
    assert _row(conn, lid)["contact_phone"] == "981767504"
    assert _row(conn, done)["contact_phone"] in ("", None)


def test_backfill_anchors_on_leads_causante_and_replaces_junk_one(monkeypatch):
    _boe(monkeypatch, BOE_N)
    conn = _conn()
    junk = _lead(conn, "BOE-N", "https://www.boe.es/a", causante="Bernardino y de doña Isabel")
    other = _lead(conn, "BOE-N", "https://www.boe.es/b", causante="Persona Distinta Ficticia")
    backfill_edict_contacts(conn)
    r = _row(conn, junk)
    assert r["causante"] == "Pedro Lago Ficticio" and r["causante_norm"] == "pedro lago ficticio"
    assert r["nif"] == "12345678Z" and r["date_of_death"] == "2026-11-03"
    o = _row(conn, other)
    assert o["causante"] == "Persona Distinta Ficticia"
    # the lead's own name is not in the notice → neither its ID nor a death date may be taken from it
    assert o["nif"] in ("", None) and o["date_of_death"] in ("", None)


def test_backfill_nif_requires_valid_check_letter(monkeypatch):
    _boe(monkeypatch, BOE_N.replace("12345678Z", "12345678A"))
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/x")
    backfill_edict_contacts(conn)
    assert _row(conn, lid)["nif"] in ("", None)


def test_backfill_tier_not_overridden_by_llm_and_a_never_demoted(monkeypatch):
    _boe(monkeypatch, BOE_N.replace("3 de noviembre de 2026", "3 de noviembre de 2024"))  # old death
    conn = _conn()
    sources = json.dumps(["BOE Notarial"])
    llm = _lead(conn, "BOE-N", "https://www.boe.es/a", causante="Pedro Lago Ficticio", tier="B", ai_extraction_done=1,
                sources=sources)
    hot = _lead(conn, "BOE-N", "https://www.boe.es/b", causante="Pedro Lago Ficticio", tier="A", direccion="Calle X 1",
                sources=sources)
    cold = _lead(conn, "BOE-N", "https://www.boe.es/c", causante="Pedro Lago Ficticio", tier="C", sources=sources)
    backfill_edict_contacts(conn)
    assert _row(conn, llm)["tier"] == "B"  # LLM-derived tier untouched
    assert _row(conn, hot)["tier"] == "A"  # an old death date doesn't demote an A lead
    assert _row(conn, cold)["tier"] in ("A", "B")  # un-LLM'd C lead is re-tiered once it has name + address


def test_backfill_localidad_only_known_municipality_and_region_follows(monkeypatch):
    _boe(monkeypatch, BOE_N.replace("Calle Real 5", "Sevilla (Sevilla), calle Real 5"))
    conn = _conn()
    known = _lead(conn, "BOE-N", "https://www.boe.es/a", causante="Pedro Lago Ficticio", localidad="Coria del Río",
                  region="Sevilla")
    empty = _lead(conn, "BOE-N", "https://www.boe.es/b", causante="Pedro Lago Ficticio", localidad="", region="")
    t = BOE_N.replace("con último domicilio en Calle Real 5", "con último domicilio en Dragonal Alto, calle Real 5")
    backfill_edict_contacts(conn)
    assert _row(conn, known)["localidad"] == "Sevilla" and _row(conn, known)["region"] == "Sevilla"
    assert _row(conn, empty)["localidad"] == "Sevilla"
    # an unknown place name never replaces an existing localidad
    _boe(monkeypatch, t)
    c2 = _conn()
    keep = _lead(c2, "BOE-N", "https://www.boe.es/c", causante="Pedro Lago Ficticio", localidad="Coria del Río",
                 region="Sevilla")
    backfill_edict_contacts(c2)
    assert _row(c2, keep)["localidad"] == "Coria del Río"


def test_backfill_death_date_not_overwritten_when_lead_has_one(monkeypatch):
    _boe(monkeypatch, BOE_N)
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/a", causante="Pedro Lago Ficticio", date_of_death="2026-10-01",
                days_since_death=50)
    backfill_edict_contacts(conn)
    r = _row(conn, lid)
    assert r["date_of_death"] == "2026-10-01" and r["days_since_death"] == 50


# ── backfill robustness: retry, attempts, deadline ───────────────────────────
def test_backfill_retries_with_backoff_then_succeeds(monkeypatch):
    sleeps: list[float] = []
    calls = {"n": 0}

    def flaky(url):
        calls["n"] += 1
        return BOE_N if calls["n"] == 3 else ""

    import nadia_ai.scrapers.boe as boe

    monkeypatch.setattr(boe, "extract_pdf_text", flaky)
    monkeypatch.setattr(edict_parse, "_sleep", sleeps.append)
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/x")
    backfill_edict_contacts(conn)
    assert calls["n"] == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0]  # exponential backoff
    assert _row(conn, lid)["contact_phone"] == "981767504"


def test_backfill_parks_a_lead_after_three_failed_passes(monkeypatch):
    calls = {"n": 0}

    def dead(url):
        calls["n"] += 1
        return ""

    _boe(monkeypatch, dead)
    conn = _conn()
    lid = _lead(conn, "BOE-N", "https://www.boe.es/dead")
    for _ in range(MAX_PARSE_ATTEMPTS):
        assert backfill_edict_contacts(conn)["fetch_failed"] == 1
    assert _row(conn, lid)["edict_parse_attempts"] == MAX_PARSE_ATTEMPTS
    calls["n"] = 0
    assert backfill_edict_contacts(conn)["scanned"] == 0 and calls["n"] == 0  # no longer fetched, no cap slot used


def test_failing_leads_do_not_starve_the_cap(monkeypatch):
    def fetch(url):
        return "" if url.endswith("/dead") else BOE_N

    _boe(monkeypatch, fetch)
    conn = _conn()
    good = _lead(conn, "BOE-N", "https://www.boe.es/ok", first_seen_at="2026-01-01 00:00:00")
    for i in range(3):
        _lead(conn, "BOE-N", f"https://www.boe.es/{i}/dead", first_seen_at="2026-06-01 00:00:00")
    for _ in range(MAX_PARSE_ATTEMPTS):
        backfill_edict_contacts(conn, limit=3)
    backfill_edict_contacts(conn, limit=3)
    assert _row(conn, good)["contact_phone"] == "981767504"


def test_backfill_stops_at_deadline(monkeypatch):
    import time

    _boe(monkeypatch, BOE_N)
    conn = _conn()
    _lead(conn, "BOE-N", "https://www.boe.es/a")
    stats = backfill_edict_contacts(conn, deadline=time.monotonic() - 1)
    assert stats["deadline_hit"] == 1 and stats["scanned"] == 0


def test_migration_adds_attempts_column():
    assert "edict_parse_attempts" in {r[1] for r in _conn().execute("PRAGMA table_info(leads)")}


# ── Tablón via OCR ───────────────────────────────────────────────────────────
def _patch_tablon(monkeypatch, text, ocr=True, calls=None):
    import nadia_ai.utils.pdf_text as pt

    def fake_fetch(url, timeout=30):
        if calls is not None:
            calls.append(url)
        return text

    monkeypatch.setattr(pt, "fetch_document_text", fake_fetch)
    monkeypatch.setattr(pt, "ocr_available", lambda: ocr)
    monkeypatch.setattr(edict_parse, "_sleep", lambda s: None)


def test_backfill_tablon_ocr_fills_fields(monkeypatch):
    calls: list[str] = []
    _patch_tablon(monkeypatch, TABLON_A, calls=calls)
    conn = _conn()
    page = "https://www.zaragoza.es/sede/servicio/tablon-edicto/9001"
    lid = _lead(conn, "Tablón", page, causante="Luis Francisco Muestra Ficticio", localidad="Zaragoza", region="Zaragoza")
    stats = backfill_edict_contacts(conn)
    r = _row(conn, lid)
    assert calls == [page + "/document"]
    assert stats["tablon_scanned"] == 1
    assert r["direccion"] == "Calle Santander 32" and r["address_norm"]
    assert r["date_of_death"] == "2025-08-29" and r["fecha_fallecimiento"] == "2025-08-29"
    assert json.loads(r["heir_names_json"]) == ["Teresa Pilar Ficticia Modelo"]
    assert r["juzgado"] == "MARIO MODELO PRUEBA" and r["contact_source"] == "notaria"
    assert r["contact_source_url"] == page  # the human page, not the /document download
    assert r["edict_parse_v"] == EDICT_PARSE_VERSION
    calls.clear()
    backfill_edict_contacts(conn)  # already at the current version → not fetched again
    assert calls == []


def test_backfill_tablon_without_ocr_is_skipped_not_marked(monkeypatch):
    calls: list[str] = []
    _patch_tablon(monkeypatch, "", ocr=False, calls=calls)
    conn = _conn()
    lid = _lead(conn, "Tablón", "https://www.zaragoza.es/sede/servicio/tablon-edicto/9001")
    stats = backfill_edict_contacts(conn)  # must not raise
    assert calls == [] and stats["scanned"] == 0
    assert (_row(conn, lid)["edict_parse_v"] or 0) == 0 and (_row(conn, lid)["edict_parse_attempts"] or 0) == 0
    _patch_tablon(monkeypatch, TABLON_A, ocr=True, calls=calls)  # picked up as soon as OCR is installed
    backfill_edict_contacts(conn)
    assert _row(conn, lid)["direccion"] == "Calle Santander 32"


def test_backfill_tablon_empty_document_counts_an_attempt_not_a_version(monkeypatch):
    _patch_tablon(monkeypatch, "")
    conn = _conn()
    lid = _lead(conn, "Tablón", "https://www.zaragoza.es/sede/servicio/tablon-edicto/1")
    backfill_edict_contacts(conn)
    r = _row(conn, lid)
    assert (r["edict_parse_v"] or 0) == 0 and r["edict_parse_attempts"] == 1


def test_backfill_tablon_drops_ocr_garbled_dni(monkeypatch):
    text = TABLON_A.replace("don Luis Francisco Muestra Ficticio nacido",
                            "don Luis Francisco Muestra Ficticio, con DNI 12345678A, nacido")
    _patch_tablon(monkeypatch, text)
    conn = _conn()
    lid = _lead(conn, "Tablón", "https://www.zaragoza.es/sede/servicio/tablon-edicto/2")
    backfill_edict_contacts(conn)
    assert _row(conn, lid)["nif"] in ("", None)


def test_plural_numeros_portal_range_keeps_street_and_unit():
    from nadia_ai.utils.edict_parse import parse_domicile_street, parse_domicile_unit

    t = "habiendo sido su último domicilio en Zaragoza, calle Pepe Ficticio, números 16-18, piso 5º izquierda (C.P. 50.015)."
    assert parse_domicile_street(t) == "Calle Pepe Ficticio 16"
    assert "5º" in parse_domicile_unit(t) and "izquierda" in parse_domicile_unit(t)
