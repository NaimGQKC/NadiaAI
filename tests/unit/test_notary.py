"""Notary heir-declaration list. All names and addresses here are invented."""

from nadia_ai.notary import build_record, is_heir_declaration, parse_index

INDEX = """
<h5>NOTARÍAS</h5>
<h6>SORIA</h6><ul><li class="notif"><p>NOTARÍA DE A DE SORIA. Anuncio.</p>
<a href="/boe_n/dias/2026/12/01/not.php?id=BOE-N-2026-1">PDF</a></li></ul>
<h6>ZARAGOZA</h6><ul><li class="notif"><p>NOTARÍA DE B DE ZARAGOZA. Anuncio.</p>
<a href="/boe_n/dias/2026/12/01/not.php?id=BOE-N-2026-2">PDF</a></li></ul>
"""

NOTICE = (
    "NOTARÍA DE BLAS IRUELA DE ZARAGOZA. Yo, Blas Iruela, Notario, con despacho en la "
    "calle Coso, 10, hago constar que se está tramitando Acta para la declaración de "
    "herederos abintestato de don Zacarías Ombrete Luna (D.N.I. 11.222.333-K), que falleció "
    "en Zaragoza el día 2 de mayo de 2026, con su último domicilio en esta ciudad, calle "
    "Mayor de Prueba 26, 7ºA. No dejó hijos; el llamamiento es a favor de sus hermanos "
    "don Pío Ombrete Luna y doña Rita Ombrete Luna, a instancia de doña Rita Ombrete Luna."
)


def extracted(**overrides):
    data = {
        "causantes": [
            {
                "nombre": "Zacarías Ombrete Luna",
                "dni": "11222333K",
                "fecha_fallecimiento": "2026-05-02",
                "ultimo_domicilio": "calle Mayor de Prueba 26, 7ºA",
                "municipio": "Zaragoza",
                "conyuge_vivo": None,
            }
        ],
        "herederos": [
            {"nombre": "Pío Ombrete Luna", "parentesco": "hermano"},
            {"nombre": "Rita Ombrete Luna", "parentesco": "hermana"},
        ],
        "renuncian": [],
        "solicitantes": [{"nombre": "Rita Ombrete Luna", "parentesco": "hermana"}],
    }
    data.update(overrides)
    return data


def deceased(**overrides):
    return [{**extracted()["causantes"][0], **overrides}]


def test_index_keeps_only_aragon_notaries():
    items = parse_index(INDEX)

    assert [(i["id"], i["province"]) for i in items] == [("BOE-N-2026-2", "ZARAGOZA")]
    assert items[0]["url"] == "https://www.boe.es/boe_n/dias/2026/12/01/not.php?id=BOE-N-2026-2"


def test_heir_declarations_are_recognised():
    assert is_heir_declaration(NOTICE)
    assert is_heir_declaration("acta requiriendo declaración de los herederos de doña X")
    assert is_heir_declaration("acta de notoriedad abintestato")


def test_land_registry_notice_mentioning_heirs_is_not_a_declaration():
    text = "Acta de reanudación de tracto. Se notifica al titular registral o a sus herederos."

    assert not is_heir_declaration(text)


def test_complete_notice_gives_deceased_heirs_address_and_dni():
    record, reason = build_record(NOTICE, extracted())

    assert reason == ""
    assert record["causante"] == "Zacarías Ombrete Luna"
    assert record["dni"] == "11222333K"
    assert record["fecha_fallecimiento"] == "2026-05-02"
    assert record["herederos"] == ["Pío Ombrete Luna (hermano)", "Rita Ombrete Luna (hermana)"]
    assert record["domicilio"] == "calle Mayor de Prueba 26, 7ºA"
    assert record["domicilio_con_numero"] is True


def test_invented_heir_is_dropped():
    heirs = [{"nombre": "Nadie Inventado", "parentesco": "hijo"}]

    record, reason = build_record(NOTICE, extracted(herederos=heirs, solicitantes=[]))

    assert record is None
    assert reason == "no nombra a ningún familiar"


def test_state_as_only_heir_is_rejected():
    text = NOTICE + " Heredará la Administración General del Estado."
    heirs = [{"nombre": "Administración General del Estado", "parentesco": ""}]

    record, reason = build_record(text, extracted(herederos=heirs, solicitantes=[]))

    assert record is None
    assert reason == "hereda el Estado"


def test_renounced_heir_does_not_count():
    data = extracted(
        herederos=[{"nombre": "Pío Ombrete Luna", "parentesco": "hijo"}],
        renuncian=["Pío Ombrete Luna"],
        solicitantes=[],
    )

    record, reason = build_record(NOTICE, data)

    assert record is None
    assert reason == "el heredero nombrado renunció"


def test_relative_who_applied_counts_when_no_heir_is_listed():
    data = extracted(herederos=[], solicitantes=[{"nombre": "Rita Ombrete Luna", "parentesco": ""}])

    record, _ = build_record(NOTICE, data)

    assert record["herederos"] == ["Rita Ombrete Luna (solicitante)"]


def test_estate_without_assets_is_rejected():
    record, reason = build_record(NOTICE + " Falleció sin bienes recobrables.", extracted())

    assert record is None
    assert reason == "el aviso dice que no hay bienes"


def test_notary_office_is_not_taken_as_the_home_address():
    office = deceased(ultimo_domicilio="calle Coso, 10")

    record, _ = build_record(NOTICE, extracted(causantes=office))

    assert record["domicilio"] == ""


def test_address_that_is_not_in_the_notice_is_dropped():
    data = extracted(causantes=deceased(ultimo_domicilio="calle Inventada 99"))

    record, _ = build_record(NOTICE, data)

    assert record["domicilio"] == ""


def test_town_only_address_is_kept_but_not_marked_as_street():
    data = extracted(causantes=deceased(ultimo_domicilio="Zaragoza"))

    record, _ = build_record(NOTICE, data)

    assert record["domicilio"] == "Zaragoza"
    assert record["domicilio_con_numero"] is False


def test_another_persons_dni_is_not_attributed_to_the_deceased():
    text = NOTICE + " " * 5 + "x " * 100 + "Comparece la titular del D.N.I. 99888777R."

    record, _ = build_record(text, extracted(causantes=deceased(dni="99888777R")))

    assert record["dni"] == ""


def test_notice_covering_two_deceased_keeps_both():
    text = NOTICE + " También de doña Tecla Vidal Sanz, fallecida el 3 de abril de 2020."
    two = deceased() + [{"nombre": "Tecla Vidal Sanz", "fecha_fallecimiento": "2020-04-03"}]

    record, _ = build_record(text, extracted(causantes=two))

    assert record["causante"] == "Zacarías Ombrete Luna; Tecla Vidal Sanz"


def test_renunciation_is_the_reason_even_if_the_heir_is_not_listed_as_heir():
    data = extracted(herederos=[], solicitantes=[], renuncian=["Pío Ombrete Luna"])

    _, reason = build_record(NOTICE, data)

    assert reason == "el heredero nombrado renunció"


def test_town_of_death_is_not_shown_without_a_home_address():
    record, _ = build_record(NOTICE, extracted(causantes=deceased(ultimo_domicilio=None)))

    assert record["municipio"] == ""


def test_heir_the_notice_says_renounced_is_dropped_even_if_the_model_misses_it():
    text = (
        "Declaración de herederos abintestato de don Zacarías Ombrete Luna, que dejó un hijo, "
        "Pío Ombrete Sanz, mayor de edad, vecino de Fraga, que renunció a la herencia."
    )
    data = extracted(
        herederos=[{"nombre": "Pío Ombrete Sanz", "parentesco": "hijo"}], solicitantes=[]
    )

    record, reason = build_record(text, data)

    assert record is None
    assert reason == "el heredero nombrado renunció"


def test_courtesy_titles_are_removed_from_names():
    text = NOTICE
    data = extracted(
        causantes=deceased(nombre="don Zacarías Ombrete Luna"),
        herederos=[{"nombre": "doña Rita Ombrete Luna", "parentesco": "hermana"}],
    )

    record, _ = build_record(text, data)

    assert record["causante"] == "Zacarías Ombrete Luna"
    assert record["herederos"] == ["Rita Ombrete Luna (hermana)"]


def test_model_may_list_renouncers_as_objects():
    data = extracted(
        herederos=[{"nombre": "Pío Ombrete Luna", "parentesco": "hijo"}],
        renuncian=[{"nombre": "Pío Ombrete Luna", "parentesco": "hijo"}],
        solicitantes=[],
    )

    record, reason = build_record(NOTICE, data)

    assert record is None
    assert reason == "el heredero nombrado renunció"


def test_people_and_deceased_may_come_back_as_plain_strings():
    data = extracted(herederos=["Pío Ombrete Luna"], causantes=["Zacarías Ombrete Luna"])

    record, _ = build_record(NOTICE, data)

    assert record["causante"] == "Zacarías Ombrete Luna"
    assert record["herederos"] == ["Pío Ombrete Luna"]


def test_signing_date_of_the_notice_is_not_a_death_date():
    text = NOTICE + " Zaragoza, 13 de noviembre de 2026.- El Notario."
    data = extracted(causantes=deceased(fecha_fallecimiento="2026-11-13"))

    record, _ = build_record(text, data)

    assert record["fecha_fallecimiento"] == ""


def test_date_placeholder_echoed_by_the_model_is_blank():
    data = extracted(causantes=deceased(fecha_fallecimiento="AAAA-MM-DD"))

    record, _ = build_record(NOTICE, data)

    assert record["fecha_fallecimiento"] == ""


def test_courtesy_title_is_removed_from_the_spouse():
    widow = deceased(conyuge_vivo="doña Rita Ombrete Luna")

    record, _ = build_record(NOTICE, extracted(causantes=widow))

    assert record["conyuge_vivo"] == "Rita Ombrete Luna"
