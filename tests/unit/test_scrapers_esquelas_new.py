# ruff: noqa: E501
"""Offline tests for the Diario de Navarra / Diario del Alto Aragón esquela
scrapers and their shared parsing helpers. Fixtures are synthetic: they copy the
real page structure but every name is invented."""

from datetime import UTC, datetime
from unittest.mock import patch

from nadia_ai.scrapers import altoaragon, dnavarra
from nadia_ai.scrapers._esquela_common import (
    family_block,
    html_to_text,
    is_anniversary,
    parse_death_line,
    parse_relatives,
)

# ── Diario de Navarra fixtures ──────────────────────────────────────────────


def _dn_card(date: str, name: str, town: str, path: str) -> str:
    return (
        '<div class="u-grid-col-span-1"><div class="c-obituary__card">'
        f'<div class="c-obituary__card__date">{date}</div>'
        '<div class="c-obituary__card__data"><svg><path d="M0 0"/></svg>'
        f'<div class="c-obituary__card__txt"><div class="c-obituary__card__name">{name}</div>'
        f'<span class="c-obituary__card__loc">{town}</span>'
        '<div class="c-obituary__card__bottom"><span>Familia</span>'
        f'<a href="{path}" class="c-obituary__card__more">Ver</a></div>'
        "</div></div></div></div>"
    )


_DN_LISTING = (
    "<html><body>"
    + _dn_card("22 de diciembre de 2026", "Mateo Ibarra Sanz", "Pamplona",
               "/esquelas/mateo-ibarra-sanz-pamplona-900001.html")
    + _dn_card("22 de diciembre de 2026", "Lucía Goñi Arana", "Pamplona - Castellón",
               "/esquelas/lucia-goni-arana-pamplona-castellon-900002.html")
    + _dn_card("21 de diciembre de 2026", "Colegio de Abogados de Ejemplo", "Pamplona",
               "/esquelas/colegio-de-abogados-de-ejemplo-pamplona-900003.html")
    + '<a href="/esquelas/2">2</a></body></html>'
)

_DN_DETAIL = """<html><head><title>Mateo Ibarra Sanz</title></head><body>
<!-- DN-ESQ-INI --><style>div#ESQ_Wrap {width:fit-content;}</style>
<div id="ESQ_Wrap"><div class="ESQ_Box"><p>EL SEÑOR</p><p>Don Mateo Ibarra Sanz</p>
<p>falleció en Pamplona el día 20 de diciembre de 2026 a los 91 años de edad,
confortado con los Santos Sacramentos.</p><p>D. E. P.</p>
<p>Su esposa, Eulalia Zubiri Arana; hijos, Raquel y Eugenio, Mari Jose (†), Iñaki Ibarra Goñi;
hermanos, David (†) y Pilar, Delfina Barrena (†), Sor Julia (Hija de la Caridad);</p>
<p>nietos, Iruña, Izadi; sobrinos, primos y demás familiares</p>
<p>Agradecerán la asistencia a los funerales que se celebrarán HOY, día 22.</p>
<p>PAMPLONA, 22 DE DICIEMBRE DE 2026</p></div></div><!-- DN-ESQ-END -->
<aside>Otras noticias: Ana Falsa Persona falleció en Madrid el 1 de enero de 2020</aside>
</body></html>"""

_DN_ANNIVERSARY = """<!-- DN-ESQ-INI --><p>PRIMER ANIVERSARIO DE</p><p>Don Pío Falso Nombre</p>
<p>que falleció acompañado de su familia el día 23 de diciembre de 2025 a los 72 años.</p>
<p>Su esposa, Isabel Puig Roca; hijos, Carlos y Elena</p><!-- DN-ESQ-END -->"""

_DN_INSTITUTIONAL = """<!-- DN-ESQ-INI --><p>La Junta de Gobierno invita a la misa en sufragio
de los compañeros fallecidos durante este año: Javier Uno Dos, Ignacio Tres Cuatro</p>
<!-- DN-ESQ-END -->"""


def test_dn_parse_listing_cards():
    cards = dnavarra.parse_listing(_DN_LISTING)
    assert [c["name"] for c in cards] == [
        "Mateo Ibarra Sanz", "Lucía Goñi Arana", "Colegio de Abogados de Ejemplo",
    ]
    assert cards[0]["path"] == "/esquelas/mateo-ibarra-sanz-pamplona-900001.html"
    assert cards[0]["published"] == datetime(2026, 12, 22, tzinfo=UTC)
    assert cards[1]["town"] == "Pamplona - Castellón"


def test_dn_town_to_localidad_takes_first_town():
    assert dnavarra._town_to_localidad("Pamplona - Castellón") == "Pamplona"
    assert dnavarra._town_to_localidad("Barañain") == "Barañain"
    assert dnavarra._town_to_localidad("") is None


def test_dn_parse_detail_death_line_and_relatives():
    d = dnavarra.parse_detail(_DN_DETAIL)
    assert d is not None
    assert d["place"] == "Pamplona"
    assert d["dod"] == datetime(2026, 12, 20, tzinfo=UTC)
    assert d["age"] == 91
    # Spouse + a full-name child; bare first names, (†) relatives, the nun and
    # "demás familiares" are all excluded.
    assert d["relatives"] == ["Eulalia Zubiri Arana", "Iñaki Ibarra Goñi"]


def test_dn_parse_detail_ignores_text_outside_esquela_block():
    d = dnavarra.parse_detail(_DN_DETAIL)
    assert d["dod"].year == 2026  # not the "2020" sidebar sentence


def test_dn_parse_detail_drops_anniversary_and_institutional():
    assert dnavarra.parse_detail(_DN_ANNIVERSARY) is None
    assert dnavarra.parse_detail(_DN_INSTITUTIONAL) is None
    assert dnavarra.parse_detail("<html>no block</html>") is None


class _Resp:
    def __init__(self, text: str, status: int = 200):
        self.text, self.status_code = text, status


def test_scrape_dnavarra_end_to_end_offline():
    pages = {
        dnavarra.LISTING: _DN_LISTING,
        dnavarra.BASE + "/esquelas/mateo-ibarra-sanz-pamplona-900001.html": _DN_DETAIL,
        # second card = a duplicate listing of the same person/date
        dnavarra.BASE + "/esquelas/lucia-goni-arana-pamplona-castellon-900002.html":
            _DN_DETAIL.replace("Mateo Ibarra Sanz", "Lucía Goñi Arana"),
    }

    def fake_get(url, **kw):
        return _Resp(pages.get(url, ""), 200 if url in pages else 404)

    since = datetime(2026, 12, 1, tzinfo=UTC)
    with patch.object(dnavarra.SESSION, "get", side_effect=fake_get), \
            patch.object(dnavarra.time, "sleep"):
        recs = dnavarra.scrape_dnavarra(since=since)

    # Page 1 is entirely newer than `since`, page 2 is a 404 → stop. The
    # institutional card is skipped without a detail fetch.
    assert [r.causante for r in recs] == ["Mateo Ibarra Sanz", "Lucía Goñi Arana"]
    r = recs[0]
    assert r.source == "dnavarra" and r.edict_type == "esquela_prensa"
    assert r.localidad == "Pamplona" and r.provincia == "Navarra"
    assert r.lugar_fallecimiento == "Pamplona"
    assert r.fecha_fallecimiento == "2026-12-20"
    assert r.heir_names[0] == "Eulalia Zubiri Arana"
    assert r.source_url.endswith("mateo-ibarra-sanz-pamplona-900001.html")
    assert len({x.source_id for x in recs}) == 2


def test_scrape_dnavarra_filters_old_deaths():
    pages = {
        dnavarra.LISTING: _DN_LISTING,
        dnavarra.BASE + "/esquelas/mateo-ibarra-sanz-pamplona-900001.html": _DN_DETAIL,
    }
    with patch.object(dnavarra.SESSION, "get",
                      side_effect=lambda u, **k: _Resp(pages.get(u, ""), 200 if u in pages else 404)), \
            patch.object(dnavarra.time, "sleep"):
        # death date 2026-12-20 is before `since` (but card publication is not)
        recs = dnavarra.scrape_dnavarra(since=datetime(2026, 12, 22, tzinfo=UTC))
    assert recs == []


# ── Diario del Alto Aragón fixtures ─────────────────────────────────────────

_AA_LISTING = """<html><body>
<a href="/noticias/esquelas/2026/12/21/dona-rosa-calvet-mur-9000001.html" title="x">Doña Rosa Calvet Mur</a>
<a href="/noticias/esquelas/2026/12/21/dona-rosa-calvet-mur-9000001.html">dup</a>
<a href="/noticias/esquelas/2026/12/20/don-luis-inventado-pardo-9000002.html">Don Luis Inventado Pardo</a>
<a href="/esquelas/2/">2</a></body></html>"""

_AA_DETAIL = """<html><head><title>Don Luis Inventado Pardo</title></head><body><article>
<p class="c-paragraph">(VIUDO DE DOÑA ANA FALSA MORA)</p>
<p class="c-paragraph">Falleció en Zaragoza, el día 19 de diciembre de 2026, a los 74 años de edad</p>
<p class="c-paragraph">—Q.E.P.D.—</p>
<p class="c-paragraph">Sus apenados: Esposa, doña María Pilar Rodríguez Blanco; hijos, Sandra, Pili, Santi
y Belén; hijos políticos, Ramón Lecina, Carlos Cuenca; nietos, Hugo, Ízan; hermanos, Vicenta (†),
Alfonso, Miguel Ángel; sobrinos, primos y demás familia.</p>
<p class="c-paragraph">Participan a sus amistades tan dolorosa pérdida. Los funerales se celebrarán el día 20.</p>
</article></body></html>"""

_AA_DETAIL_ALT_ORDER = (
    '<title>Doña Rosa Calvet Mur</title><script type="application/ld+json">{"articleBody":'
    '"Falleció el día 21 de diciembre de 2026, en Huesca, a los 80 años de edad —Q.E.P.D.— '
    'Sus apenados: Esposo, don Pedro Ficticio Lasa; hijos, Ana y Marta. Participan a sus amistades."}'
    "</script>"
)


def test_aa_parse_listing_dedupes_and_dates_from_url():
    cards = altoaragon.parse_listing(_AA_LISTING)
    assert [c["slug"] for c in cards] == [
        "dona-rosa-calvet-mur-9000001", "don-luis-inventado-pardo-9000002",
    ]
    assert cards[1]["published"] == datetime(2026, 12, 20, tzinfo=UTC)


def test_aa_parse_detail_place_before_date():
    d = altoaragon.parse_detail(_AA_DETAIL)
    assert d["name"] == "Luis Inventado Pardo"
    assert d["place"] == "Zaragoza"
    assert d["dod"] == datetime(2026, 12, 19, tzinfo=UTC)
    assert d["age"] == 74
    assert d["relatives"] == [
        "María Pilar Rodríguez Blanco", "Ramón Lecina", "Carlos Cuenca",
    ]


def test_aa_parse_detail_date_before_place_and_jsonld_fallback():
    d = altoaragon.parse_detail(_AA_DETAIL_ALT_ORDER)
    assert d["name"] == "Rosa Calvet Mur"
    assert d["place"] == "Huesca"
    assert d["dod"] == datetime(2026, 12, 21, tzinfo=UTC)
    assert d["relatives"] == ["Pedro Ficticio Lasa"]


def test_aa_parse_detail_rejects_anniversary_and_non_person():
    ann = _AA_DETAIL.replace("(VIUDO DE DOÑA ANA FALSA MORA)", "PRIMER ANIVERSARIO")
    assert altoaragon.parse_detail(ann) is None
    assert altoaragon.parse_detail("<title>Esquelas</title><p class='c-paragraph'>x</p>") is None


def test_scrape_altoaragon_end_to_end_offline():
    pages = {
        altoaragon.LISTING: _AA_LISTING,
        altoaragon.BASE + "/noticias/esquelas/2026/12/21/dona-rosa-calvet-mur-9000001.html":
            _AA_DETAIL_ALT_ORDER,
        altoaragon.BASE + "/noticias/esquelas/2026/12/20/don-luis-inventado-pardo-9000002.html":
            _AA_DETAIL,
    }
    with patch.object(altoaragon.SESSION, "get",
                      side_effect=lambda u, **k: _Resp(pages.get(u, ""), 200 if u in pages else 404)), \
            patch.object(altoaragon.time, "sleep"):
        recs = altoaragon.scrape_altoaragon(since=datetime(2026, 12, 1, tzinfo=UTC))
    assert [r.causante for r in recs] == ["Rosa Calvet Mur", "Luis Inventado Pardo"]
    assert all(r.source == "altoaragon" and r.provincia == "Huesca" for r in recs)
    assert recs[1].localidad == "Zaragoza"
    assert recs[1].fecha_fallecimiento == "2026-12-19"
    assert recs[0].published_at == datetime(2026, 12, 21, tzinfo=UTC)


# ── shared helpers ──────────────────────────────────────────────────────────


def test_parse_death_line_variants():
    a = parse_death_line("falleció en Puente la Reina el día 13 de diciembre de 2026 a los 89 años")
    assert a["place"] == "Puente la Reina" and a["age"] == 89
    assert a["dod"] == datetime(2026, 12, 13, tzinfo=UTC)
    b = parse_death_line("Falleció en Pamplona día 18 de diciembre de 2026 a los 86 años")
    assert b["place"] == "Pamplona" and b["dod"].day == 18
    c = parse_death_line("Falleció en el hospital el 5 de enero de 2026")
    assert c["place"] is None  # lowercase "el hospital" is not a place
    assert parse_death_line("misa en sufragio de los difuntos") is None


def test_family_block_requires_start_marker_and_stops_at_funeral_text():
    assert family_block("Falleció en Aoiz. D. E. P. Agradecerán la asistencia.") == ""
    blk = family_block("falleció en Aoiz. D.E.P. Su esposa, Carmen Falsa Ruiz; hijas, Ana. "
                       "Agradecerán la asistencia al funeral.")
    assert blk.startswith("Su esposa") and "Agradecer" not in blk


def test_parse_relatives_orders_spouse_first_and_skips_deceased_and_collectives():
    text = ("falleció en Aoiz el 2 de enero de 2026. D.E.P. Sus apenados: hermanos, Luis Pardo Rey, "
            "Ana Mora (†); esposa, doña Elena Ficticia Ros; sobrinos, primos y demás familiares.")
    assert parse_relatives(text) == ["Elena Ficticia Ros", "Luis Pardo Rey"]


def test_parse_relatives_rejects_compound_given_names_and_nuns():
    text = ("falleció en Aoiz el 2 de enero de 2026. Sus hijos, Miguel Ángel, Rosa María y "
            "Mari Carmen; hermanas, Sor Julia Pérez Gil.")
    assert parse_relatives(text) == []


def test_is_anniversary_and_html_to_text():
    assert is_anniversary("PRIMER ANIVERSARIO de Don X") and is_anniversary("cabo de año")
    assert not is_anniversary("falleció en Pamplona")
    assert html_to_text("<style>a{}</style><p>Hola&nbsp;</p><p>mundo &amp; más</p>") == "Hola mundo & más"


def test_parse_death_line_place_before_formulaic_text_without_comma():
    d = parse_death_line("Falleció el día 20 de diciembre de 2026, a los 101 años de edad, "
                         "en Huesca Habiendo recibido los santos sacramentos —Q.E.P.D.—")
    assert d["place"] == "Huesca" and d["age"] == 101


def test_dn_town_to_localidad_handles_slug_style_hyphen():
    assert dnavarra._town_to_localidad("Aizoain-pamplona") == "Aizoain"
    assert dnavarra._town_to_localidad("Urroz-Villa") == "Urroz-Villa"


def test_parse_relatives_rejects_more_compound_given_names():
    assert parse_relatives("falleció en Aoiz el 2 de enero de 2026. Sus hijos, Mari Mar, "
                           "María Asunción y Jesús Mari;") == []
