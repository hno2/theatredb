import json
import re
import shutil
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import Session, create_engine, select
from streamlit.proto.Block_pb2 import Block
from streamlit.testing.v1 import AppTest

from backend import library
from backend.entity_management import (
    build_text_lineage_index,
    catalog_page,
    catalog_suggestions,
    catalog_summary,
    catalog_text_families_page,
    get_organization_profile,
    get_people_productions,
    json_field_filter,
)
from backend.models import (
    EntitySource,
    EntityType,
    LineageRelation,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    Source,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
)
from backend.taxonomy import (
    backfill_source_tags,
    decide_suggestion,
    facet_filters,
    set_production_tags,
    sync_vocabulary,
)
from backend.user_management import get_session
from frontend.management import filters
from frontend.management.filters import field_value_options
from frontend.views import catalog
from frontend.views import organization as organization_view
from frontend.views import text as text_view
from frontend.views.catalog_map import parse_bbox
from frontend.views.helpers import theatre_label

VIEWS = Path(__file__).resolve().parents[1] / "frontend" / "views"


@pytest.fixture(autouse=True)
def public_ratings(monkeypatch):
    monkeypatch.setattr("frontend.views.personal.library.rating_summary", lambda *_: None)


def _production_titles(app: AppTest) -> list[str]:
    return [
        unescape(title)
        for card in _production_cards(app)
        for title in re.findall(r"<h4><a\b[^>]*>(.*?)</a></h4>", card, flags=re.DOTALL)
    ]


def _production_cards(app: AppTest) -> list[str]:
    """Each card body plus its separately rendered tag row."""
    return "".join(element.proto.body for element in app.get("html")).split('<article class="production-card">')[1:]


def _map_points(app: AppTest, key: str) -> list[dict]:
    element = next(
        element for element in app.get("bidi_component") if element.key is not None and element.key.startswith(key)
    )
    return json.loads(element.proto.json)["points"]


def _staging_titles(app: AppTest) -> list[str]:
    return [
        unescape(
            (
                re.findall(r'<p class="production-card-meta">(.*?)</p>', card)
                or re.findall(r"<h4><a\b[^>]*>(.*?)</a></h4>", card)
            )[0]
        )
        for card in _production_cards(app)
    ]


@pytest.fixture(scope="session")
def database_template(database_schema, tmp_path_factory):
    path = tmp_path_factory.mktemp("catalog-seed") / "catalog.db"
    shutil.copyfile(database_schema, path)
    engine = create_engine(f"sqlite:///{path}")
    theatre = Organization(name="Z Bühne", address_locality="Wien", address_country="Österreich", tags=["Oper"])
    person = Person(name="Z Person")
    text = Text(title="Z Text", genre="play")
    past = Production(name="Hamlet", premiere="2011-06-01", organization_id=theatre.id, tags=["Drama"])
    next_up = Production(name="Hamlet morgen", premiere="2026-11-21", organization_id=theatre.id)
    later = Production(
        name="Hamlet später",
        premiere="2026-11-30",
        organization_id=theatre.id,
        tags=["Schauspiel", "Drama", "Bühne"],
    )
    with Session(engine) as session:
        session.add_all(
            [
                theatre,
                Organization(name="A Bühne"),
                person,
                Person(name="A Person"),
                text,
                Text(title="A Text"),
                TextTitle(text_id=text.id, title="Variante"),
                past,
                next_up,
                later,
                ProductionText(production_id=past.id, text_id=text.id),
                ProductionText(production_id=next_up.id, text_id=text.id),
                ProductionText(production_id=later.id, text_id=text.id),
                Production(name="Ungefähr", premiere="2027"),
                Production(name="Ohne Datum"),
                ProductionMembership(person_id=person.id, production_id=past.id, role_name="director"),
                ProductionMembership(person_id=person.id, production_id=past.id, role_name="actor"),
            ]
        )
        session.commit()
    engine.dispose()
    return path


@pytest.fixture
def catalog_db(database):
    return database


def test_catalog_ranks_before_pagination_and_counts_each_production_once(catalog_db):
    for model, count in ((Organization, 3), (Person, 1), (Text, 3)):
        first, total = catalog_page(model, "", [], limit=1)
        second, _ = catalog_page(model, "", [], limit=1, offset=1)
        assert total == 2
        assert first[0]["production_count"] == count
        assert second[0]["production_count"] == 0
    with get_session() as session:
        text = session.exec(select(Text).where(Text.title == "Z Text")).one()
        assert catalog_suggestions(Text, "Vari", []) == [("Variante", str(text.id)), ("Z Text", str(text.id))]


def test_catalog_name_sort_is_available_for_discovery(catalog_db):
    rows, _ = catalog_page(Organization, "", [], limit=10, sort_by="name", descending=False)
    assert [row["name"] for row in rows] == ["A Bühne", "Z Bühne"]
    by_count = [row["production_count"] for row in catalog_page(Organization, "", [], limit=10)[0]]
    ascending = [row["production_count"] for row in catalog_page(Organization, "", [], limit=10, descending=False)[0]]
    assert by_count == sorted(by_count, reverse=True)
    assert ascending == sorted(by_count)
    assert len(set(by_count)) > 1


def test_text_detail_keeps_catalog_metadata_and_personal_actions(catalog_db):
    with get_session() as session:
        text = session.exec(select(Text).where(Text.title == "Z Text")).one()
        person = session.exec(select(Person).where(Person.name == "Z Person")).one()
        session.add(TextContribution(text_id=text.id, person_id=person.id, role="author"))
        session.commit()
        text_id, person_id = str(text.id), str(person.id)

    app = AppTest.from_file(VIEWS / "detail.py")
    app.query_params.update(kind="text", id=text_id)
    app.run()
    assert not app.exception
    assert app.title[0].value == "Z Text"
    assert "Schauspiel" in [element.value for element in app.text]
    assert any("Anmelden, damit" in element.value for element in app.caption)
    html = "\n".join(item.proto.body for item in app.get("html"))
    assert f"person-z-person-{person_id}" in html
    assert "Variante" not in [element.value for element in app.text]
    assert not _production_cards(app)
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[1].label
    app.run()
    assert not app.exception
    assert "Variante" in [element.value for element in app.text]
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[2].label
    app.run()
    assert not app.exception
    assert not any(
        element.key is not None and element.key.startswith("text_map_") for element in app.get("bidi_component")
    )
    assert any("Noch keine Theaterkoordinaten" in element.value for element in app.caption)


def test_text_family_uses_german_heading_and_italic_original_without_merging_versions(catalog_db):
    with get_session() as session:
        original = Text(title="The <Play & Story>", languages=["en"])
        translation = Text(title="Das Stück", languages=["de"])
        session.add_all(
            [
                original,
                translation,
                TextLineage(
                    source_text_id=original.id,
                    derived_text_id=translation.id,
                    relation=LineageRelation.TRANSLATION,
                ),
            ]
        )
        session.commit()
        original_id, translation_id = str(original.id), str(translation.id)

    app = AppTest.from_file(VIEWS / "catalog_texts.py").run()
    assert not app.exception
    html = "\n".join(item.proto.body for item in app.get("html"))
    assert f'text-das-stueck-{original_id}" target="_self">Das Stück</a></h4>' in html
    assert "Originaltitel: <em>The &lt;Play &amp; Story&gt;</em>" in html
    assert html.count('class="text-card-head"') == 3

    for text_id in (original_id, translation_id):
        detail = AppTest.from_file(VIEWS / "detail.py")
        detail.query_params.update(kind="text", id=text_id)
        detail.run()
        assert not detail.exception
        assert detail.title[0].value == "Das Stück"
        assert any(
            "Originaltitel: <em>The &lt;Play &amp; Story&gt;</em>" in item.proto.body for item in detail.get("html")
        )
    with get_session() as session:
        stored_original = session.get(Text, original.id)
        stored_translation = session.get(Text, translation.id)
        assert stored_original is not None and stored_original.title == "The <Play & Story>"
        assert stored_translation is not None and stored_translation.title == "Das Stück"


@pytest.mark.parametrize(
    ("languages", "translations", "expected"),
    [
        (["en"], [], ("Original", "")),
        (["de"], [{"id": "1", "title": "Deutsch", "languages": ["de"]}], ("Original", "")),
        (["en"], [{"id": "1", "title": "Inconnu", "languages": []}], ("Original", "")),
        (["en"], [{"id": "1", "title": "Original", "languages": ["de"]}], ("Original", "")),
        (
            ["en"],
            [
                {"id": "1", "title": "Z Titel", "languages": ["de"], "production_count": 2},
                {"id": "2", "title": "A Titel", "languages": ["de"], "production_count": 1, "matched": True},
            ],
            ("Z Titel", "Original"),
        ),
        (
            ["en"],
            [
                {"id": "1", "title": "Z Titel", "languages": ["de"]},
                {"id": "2", "title": "A Titel", "languages": ["de"]},
            ],
            ("A Titel", "Original"),
        ),
    ],
)
def test_family_heading_uses_language_evidence_and_stable_translation_preference(languages, translations, expected):
    assert (
        text_view._family_heading(
            {
                "title": "Original",
                "languages": languages,
                "translations": translations,
                "adaptations": [{"id": "adaptation", "title": "Keine Übersetzung", "languages": ["de"]}],
            }
        )
        == expected
    )


def test_upcoming_is_nearest_first_and_excludes_imprecise_dates(catalog_db):
    rows, _ = catalog_page(Production, "", [], limit=12, upcoming_from=datetime(2026, 11, 20))
    assert [row["name"] for row in rows] == ["Hamlet morgen", "Hamlet später"]
    rows, _ = catalog_page(Production, "", [], limit=12)
    assert [row["name"] for row in rows] == [
        "Ungefähr",
        "Hamlet später",
        "Hamlet morgen",
        "Hamlet",
        "Ohne Datum",
    ]
    assert catalog_summary(Production, "Wien", []) == [("2011", 1), ("2026", 2)]


def test_catalog_loads_url_filters_and_links_suggestions_to_details(catalog_db):
    app = AppTest.from_file(VIEWS / "catalog_productions.py")
    app.query_params.update(year_from="2012", q="Haml", exclude_planned="false")
    app.run()
    assert not app.exception
    assert app.number_input(key="year_from").value == 2012
    assert "Kommende Premieren" not in [heading.value for heading in app.header]
    with get_session() as session:
        production = session.exec(select(Production).where(Production.name == "Hamlet morgen")).one()
        assert any(
            f"produktion-hamlet-morgen-{production.id}" in element.value and ">Hamlet morgen</a>" in element.value
            for element in app.markdown
        )
    assert not app.pills
    assert app.query_params["q"] == "Haml"
    app.button(key="filter_production__reset").click().run()
    assert not app.exception
    assert "year_from" not in app.query_params


def test_catalog_combines_url_taxonomy_facets(catalog_db):
    with get_session() as session:
        sync_vocabulary(session)
        first = session.exec(select(Production).where(Production.name == "Hamlet")).one()
        second = session.exec(select(Production).where(Production.name == "Hamlet später")).one()
        set_production_tags(session, first.id, {"form.tanz", "premiere.ua"}, "editor")
        set_production_tags(session, second.id, {"form.tanz"}, "editor")
        session.commit()
    catalog._facet_fields.clear()
    try:
        app = AppTest.from_file(VIEWS / "catalog_productions.py")
        app.query_params.update(tag_form=["Tanz"], tag_premiere=["Uraufführung"], exclude_planned="false")
        app.run()
        assert not app.exception
        assert app.multiselect(key="tag_form").value == ["form.tanz"]
        assert app.multiselect(key="tag_premiere").value == ["premiere.ua"]
        results = _production_cards(app)
        assert len(results) == 1
        assert "Hamlet" in _production_titles(app)
        assert "Hamlet später" not in _production_titles(app)
        app.button(key="filter_production__reset").click().run()
        assert not app.exception
        assert "tag_form" not in app.query_params and "tag_premiere" not in app.query_params
    finally:
        catalog._facet_fields.clear()


def test_sparte_chip_colors_follow_card_palette_and_escape_labels(monkeypatch):
    styles = []
    monkeypatch.setattr(filters.st, "html", styles.append)
    filters.render_form_filter_colors(
        {"form.schauspiel": 'Schauspiel "</style>', "form.oper": "Oper & Operette", "form.performance": "Performance"}
    )
    assert len(styles) == 1
    assert "#a05542" in styles[0] and "#873f87" in styles[0]
    assert ".st-key-tag_form span[data-tag] { background-color: #666; color: white; }" in styles[0]
    assert "</style>" not in styles[0][:-8]
    assert "Performance" not in styles[0]


def test_theatre_sparte_matches_catalog_published_tags(catalog_db):
    with get_session() as session:
        sync_vocabulary(session)
        theatre = session.exec(select(Organization).where(Organization.name == "Z Bühne")).one()
        first = session.exec(select(Production).where(Production.name == "Hamlet")).one()
        second = session.exec(select(Production).where(Production.name == "Hamlet später")).one()
        rejected = session.exec(select(Production).where(Production.name == "Hamlet morgen")).one()
        set_production_tags(session, first.id, {"form.tanz"}, "editor")
        set_production_tags(session, second.id, {"form.oper"}, "editor")
        decide_suggestion(session, rejected.id, "form.tanz", accept=False, actor_id="editor")
        session.commit()
        theatre_id = str(theatre.id)

    profile = get_organization_profile(theatre_id)
    for selected in (["form.tanz"], ["form.tanz", "form.oper"]):
        matching = organization_view.filter_productions(profile["productions"], "", "", [], (), forms=selected)
        catalog_rows, _ = catalog_page(Production, "", facet_filters({"form": selected}), limit=20)
        assert {row["name"] for row in matching} == {row["name"] for row in catalog_rows}
    assert {row["name"] for row in matching} == {"Hamlet", "Hamlet später"}


def test_entity_links_restore_shared_sparte_without_carrying_other_filters(catalog_db):
    with get_session() as session:
        sync_vocabulary(session)
        session.commit()
    app = AppTest.from_string("""
import streamlit as st
from frontend.views.helpers import entity_url
st.text(entity_url("organization", "theatre"))
""")
    app.session_state["_shared_production_forms"] = ["form.oper", "form.schauspiel"]
    app.query_params["q"] = "not-shared"
    app.run()
    assert not app.exception
    assert "tag_form=Oper+%26+Operette" in app.text[0].value
    assert "tag_form=Schauspiel" in app.text[0].value
    assert "not-shared" not in app.text[0].value
    app.query_params["tag_form"] = "Tanz"
    app.run()
    assert "tag_form=Tanz" in app.text[0].value
    assert "tag_form=Schauspiel" not in app.text[0].value


@pytest.mark.parametrize(
    "file", ["catalog_theater.py", "catalog_productions.py", "catalog_people.py", "catalog_texts.py"]
)
def test_catalog_search_precedes_borderless_filters(catalog_db, file):
    app = AppTest.from_file(VIEWS / file).run()
    assert not app.exception
    elements = list(app.main.children.values())
    filters = next(index for index, element in enumerate(elements) if element.type == "expander")
    search = next(index for index, element in enumerate(elements) if element.type == "text_input")
    assert search < filters
    assert app.expander[0].proto.type == Block.Expandable.COMPACT
    assert not app.get("vega_lite_chart")


def test_catalog_search_resets_pagination(catalog_db, monkeypatch):
    monkeypatch.setattr(catalog, "PAGE_SIZE", 1)
    app = AppTest.from_file(VIEWS / "catalog_productions.py")
    app.query_params["exclude_planned"] = "false"
    app.run()
    app.pagination[0].set_value(3).run()
    assert app.pagination[0].value == 3
    assert app.query_params["page"] == "3"
    restored = AppTest.from_file(VIEWS / "catalog_productions.py")
    restored.query_params.update(exclude_planned="false", page="3")
    restored.run()
    assert not restored.exception
    assert restored.pagination[0].value == 3
    assert _production_titles(restored) == _production_titles(app)
    app.text_input(key="q").set_value("Wien").run()
    assert not app.exception
    assert app.pagination[0].value == 1
    assert "page" not in app.query_params


@pytest.mark.parametrize("page", ["0", "-1", "invalid"])
def test_catalog_rejects_invalid_page_urls(catalog_db, page):
    app = AppTest.from_file(VIEWS / "catalog_people.py")
    app.query_params["page"] = page
    app.run()
    assert not app.exception
    assert app.error[0].value == "Ungültige Seitennummer."


def test_catalog_clamps_restored_page_after_results_shrink(catalog_db, monkeypatch):
    monkeypatch.setattr(catalog, "PAGE_SIZE", 1)
    app = AppTest.from_file(VIEWS / "catalog_people.py")
    app.query_params["page"] = "999"
    app.run()
    assert not app.exception
    assert app.pagination[0].value == 2
    assert app.query_params["page"] == "2"


@pytest.mark.parametrize(
    ("name", "city", "label"),
    [
        ("Stadttheater Würzburg", " WÜRZBURG ", "Stadttheater Würzburg"),
        ("Thalia Theater", "Hamburg", "Thalia Theater · Hamburg"),
        ("Schauspielhaus Zürich", "Zu\u0308rich", "Schauspielhaus Zürich"),
        ("Burgtheater", None, "Burgtheater"),
        ("Münchner Kammerspiele", "München", "Münchner Kammerspiele"),
        ("Dresdner Staatsschauspiel", "Dresden", "Dresdner Staatsschauspiel"),
        ("Bremer Theater", "Bremen", "Bremer Theater"),
        ("Stadttheater Bremerhaven", "Bremen", "Stadttheater Bremerhaven · Bremen"),
    ],
)
def test_theatre_label_only_adds_missing_city(name, city, label):
    assert theatre_label(name, city) == label


def test_text_detail_shows_cast_rights_authors_and_unique_theatre_locations(catalog_db):
    with get_session() as session:
        text = session.exec(select(Text).where(Text.title == "Z Text")).one()
        person = session.exec(select(Person).where(Person.name == "Z Person")).one()
        theatre = session.exec(select(Organization).where(Organization.name == "Z Bühne")).one()
        theatre.name, theatre.address_locality = "Münchner Kammerspiele", "München"
        theatre.latitude, theatre.longitude = 48.14, 11.58
        text.total_cast_min, text.total_cast_max = 4, 6
        text.women_min, text.women_max = 0, 0
        text.men_max = 3
        text.cast_note = "Doppelbesetzungen möglich."
        text.suggested_min_age = 12
        text.has_role_book = False
        text.school_amateur_note = "Beim Verlag anfragen."
        text.translations_note_en = "Translation available."
        session.add_all([text, theatre, TextContribution(text_id=text.id, person_id=person.id, role="author")])
        undated = Production(name="Undated")
        session.add_all([undated, ProductionText(production_id=undated.id, text_id=text.id)])
        session.commit()
        text_id = str(text.id)

    app = AppTest.from_file(VIEWS / "detail.py")
    app.query_params.update(kind="text", id=text_id)
    app.run()
    assert not app.exception
    html = "\n".join(item.proto.body for item in app.get("html"))
    assert 'class="text-detail-authors"' in html and "Z Person" in html
    assert {metric.label: metric.value for metric in app.metric} == {
        "Rollen gesamt": "4-6",
        "Frauen": "0",
        "Männer": "bis 3",
    }
    assert any("Ab 12 Jahren" in item.value for item in app.markdown)
    assert "Doppelbesetzungen möglich." in [item.value for item in app.markdown]
    assert "Rollenbuch vorhanden: Nein" in [item.value for item in app.text]
    assert "Auslandsrechte: Nein" not in [item.value for item in app.text]
    assert "Beim Verlag anfragen." in [item.value for item in app.markdown]
    assert not _production_cards(app)
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[2].label
    app.run()
    assert not app.exception
    cards = _production_cards(app)
    assert any('<span class="production-card-premiere gray">01.06.2011</span>' in card for card in cards)
    assert "01.06.2011" not in [item.value for item in app.caption]
    assert not any(item.proto.help for item in app.markdown)
    assert not any(":material/help:" in item.value for item in app.markdown)
    assert sum(">Münchner Kammerspiele</a>" in card for card in cards) == 3
    points = _map_points(app, "text_map_")
    assert points[0]["radius"] < 11
    assert len(points) == 1
    assert not points[0]["city"]

    app.session_state["_language_english"] = True
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[0].label
    app.run()
    assert not app.exception
    assert "Translation available." in [item.value for item in app.markdown]
    assert "Role book available: No" in [item.value for item in app.text]


@pytest.mark.parametrize("only_current", [False, True])
def test_staging_groups_do_not_repeat_status_or_help_icons(only_current):
    def script(current: bool) -> None:
        from frontend.views.text import render_stagings  # ruff: ignore[import-outside-top-level]

        rows = [
            {"id": "a", "name": "First", "status": "recent", "theatre": "Bühne", "city": None, "premiere": "2026"},
            {"id": "b", "name": "Second", "status": "recent", "theatre": "Bühne", "city": None, "premiere": "2026"},
            {"id": "c", "name": "Archive", "status": "unknown", "theatre": None, "city": None, "premiere": ""},
        ]
        render_stagings(rows, only_current=current)

    app = AppTest.from_function(script, args=(only_current,)).run()
    assert not app.exception
    body = "\n".join(item.value for item in app.markdown)
    assert body.count("Kürzlich Premiere") == 1
    assert _staging_titles(app) == (["First", "Second"] if only_current else ["First", "Second", "Archive"])
    assert ":material/help:" not in body
    assert not any(item.proto.help for item in app.markdown)


def test_staging_browser_loads_ten_resets_on_filter_sort_and_keeps_all_map_locations(catalog_db, monkeypatch):
    with get_session() as session:
        text_id = str(session.exec(select(Text).where(Text.title == "Z Text")).one().id)
    rows = []
    for index in range(25):
        start = datetime(2026, 1, 1) + timedelta(days=index)
        status = ["upcoming", "recent", "past", "unknown"][index % 4]
        rows.append(
            {
                "id": f"production-{index}",
                "name": f"Staging {index:02}",
                "status": status,
                "start": start if status != "unknown" else None,
                "premiere": start.strftime("%d.%m.%Y"),
                "organization_id": f"theatre-{index}",
                "theatre": f"Theatre {index:02}",
                "city": "Berlin" if index < 20 else "Wien",
                "latitude": 48 + index / 10,
                "longitude": 11,
            }
        )
    monkeypatch.setattr(text_view, "stagings", lambda _: rows)
    app = AppTest.from_file(VIEWS / "detail.py")
    app.query_params.update(kind="text", id=text_id)
    app.run()
    prefix = f"text_stagings_{text_id}"
    assert not app.exception
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[2].label
    app.run()
    assert not app.exception
    assert len(_staging_titles(app)) == 10
    assert _staging_titles(app)[0] == "Staging 24"
    assert len(_map_points(app, "text_map_")) == 25
    app.button(key=f"{prefix}_more").click().run()
    assert len(_staging_titles(app)) == 20
    app.button(key=f"{prefix}_more").click().run()
    assert len(_staging_titles(app)) == 25
    assert f"{prefix}_more" not in [button.key for button in app.button]

    app.multiselect(key=f"{prefix}_city").set_value(["Berlin"]).run()
    assert not app.exception
    assert len(_staging_titles(app)) == 10
    assert len(_map_points(app, "text_map_")) == 25
    app.selectbox(key=f"{prefix}_sort").select("name").run()
    assert _staging_titles(app) == [f"Staging {index:02}" for index in range(10)]
    app.button(key=f"{prefix}_more").click().run()
    assert len(_staging_titles(app)) == 20
    app.button(key=f"{prefix}_sort_direction").click().run()
    assert _staging_titles(app) == [f"Staging {index:02}" for index in range(19, 9, -1)]
    app.multiselect(key=f"{prefix}_status").set_value(["recent"]).run()
    assert _staging_titles(app) == ["Staging 17", "Staging 13", "Staging 09", "Staging 05", "Staging 01"]
    app.button(key=f"{prefix}__reset").click().run()
    assert len(_staging_titles(app)) == 10
    assert not app.multiselect(key=f"{prefix}_city").value
    app.multiselect(key=f"{prefix}_theatres").set_value(["theatre-0"]).run()
    assert _staging_titles(app) == ["Staging 00"]
    chip = app.button(key=f"{prefix}__remove_Theater")
    assert chip.label == "Theater: Theatre 00 · Berlin"
    app.multiselect(key=f"{prefix}_status").set_value(["unknown"]).run()
    assert not _staging_titles(app)
    assert len(_map_points(app, "text_map_")) == 25
    app.button(key=f"{prefix}__remove_Premierenstatus").click().run()
    assert not app.exception
    assert _staging_titles(app) == ["Staging 00"]
    app.button(key=f"{prefix}__reset").click().run()
    app.selectbox(key=f"{prefix}_sort").select("premiere").run()
    app.button(key=f"{prefix}_sort_direction").click().run()
    app.button(key=f"{prefix}_more").click().run()
    app.button(key=f"{prefix}_more").click().run()
    assert not app.exception
    assert _staging_titles(app)[0] == "Staging 00"
    assert _staging_titles(app)[-1] == "Staging 23"


def test_staging_map_colors_prioritize_upcoming_and_recent_at_shared_theatres(catalog_db, monkeypatch):
    with get_session() as session:
        text_id = str(session.exec(select(Text).where(Text.title == "Z Text")).one().id)
    rows = []
    for index, (theatre, status, start) in enumerate(
        [
            ("Soon", "upcoming", datetime(2027, 1, 1)),
            ("Soon", "past", datetime(2024, 1, 1)),
            ("Current", "recent", datetime(2024, 6, 1)),
            ("Current", "unknown", None),
            ("Past", "past", datetime(2025, 1, 1)),
            ("Past", "past", datetime(2023, 1, 1)),
            ("Undated", "unknown", None),
            ("Missing coordinates", "upcoming", datetime(2027, 1, 1)),
        ]
    ):
        rows.append(
            {
                "id": str(index),
                "name": f"Staging {index}",
                "status": status,
                "start": start,
                "premiere": "2026",
                "organization_id": theatre,
                "theatre": theatre,
                "city": None,
                "latitude": 0 if theatre != "Missing coordinates" else None,
                "longitude": 0,
            }
        )
    monkeypatch.setattr(text_view, "stagings", lambda _: rows)
    app = AppTest.from_file(VIEWS / "detail.py")
    app.query_params.update(kind="text", id=text_id)
    app.run()
    assert not app.exception
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[2].label
    app.run()
    assert not app.exception
    layer = _map_points(app, "text_map_")
    colors = {point["name"]: point["color"] for point in layer}
    assert [point["name"] for point in layer] == ["Undated", "Current", "Past", "Soon"]
    assert set(colors) == {"Soon", "Current", "Past", "Undated"}
    assert colors["Past"] == colors["Undated"]
    assert colors["Soon"] != colors["Current"] != colors["Past"]
    assert len(_staging_titles(app)) == 8
    app.session_state[f"text_stagings_{text_id}_hover_location"] = "Current"
    app.run()
    highlighted = _map_points(app, "text_map_")
    points = {point["id"]: point for point in highlighted}
    assert [point["name"] for point in highlighted] == ["Undated", "Past", "Soon", "Current"]
    assert points["Current"]["color"] != colors["Current"]
    assert points["Current"]["radius"] > points["Soon"]["radius"]
    assert points["Soon"]["color"] == colors["Soon"]
    app.session_state[f"text_stagings_{text_id}_hover_location"] = "Undated"
    app.run()
    assert _map_points(app, "text_map_")[-1]["id"] == "Undated"
    app.session_state[f"text_stagings_{text_id}_hover_location"] = "hidden-or-removed"
    app.run()
    restored = _map_points(app, "text_map_")
    assert [point["name"] for point in restored] == ["Undated", "Current", "Past", "Soon"]
    assert {point["name"]: point["color"] for point in restored} == colors


def test_staging_cards_reuse_chevron_and_actions_hide_only_matching_title(catalog_db, monkeypatch):
    with get_session() as session:
        text_id = str(session.exec(select(Text).where(Text.title == "Z Text")).one().id)
    rows: list[dict] = [
        {"id": "same", "name": "  z TEXT ", "theatre": "Münchner Kammerspiele", "city": "München"},
        {"id": "different", "name": "<Other & title>", "theatre": "Thalia Theater", "city": "Hamburg"},
        {"id": "no-theatre", "name": "Z Text", "theatre": None, "city": None},
    ]
    for row in rows:
        row.update(status="past", premiere="2026", start=None)
    monkeypatch.setattr(text_view, "stagings", lambda _: rows)
    actions = []
    monkeypatch.setattr("frontend.views.organization.render_card_actions", actions.append)
    app = AppTest.from_file(VIEWS / "detail.py")
    app.query_params.update(kind="text", id=text_id)
    app.run()
    assert not app.exception
    assert not actions
    app.session_state[f"text_tabs_{text_id}"] = app.tabs[2].label
    app.run()
    assert not app.exception
    cards = _production_cards(app)
    assert len(cards) == 3 and set(actions) == {"same", "different", "no-theatre"}
    same = next(card for card in cards if '-same"' in card)
    assert ">Münchner Kammerspiele</a>" in same
    assert "z TEXT" not in same
    different = next(card for card in cards if '-different"' in card)
    assert ">Thalia Theater · Hamburg</a>" in different
    assert '<p class="production-card-meta">&lt;Other &amp; title&gt;</p>' in different
    assert all('class="production-card-chevron"' in card for card in cards)
    no_theatre = next(card for card in cards if '-no-theatre"' in card)
    assert ">Z Text</a>" in no_theatre


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [
        ({"total_cast_from": "5", "total_cast_to": "5"}, {"Flexible", "Open high", "Open low"}),
        ({"total_cast_to": "0"}, {"Zero", "Open low"}),
        ({"total_cast_from": "9"}, {"Open high"}),
        ({"women_from": "0", "women_to": "0"}, {"Zero"}),
        ({"total_cast_from": "7", "total_cast_to": "2"}, set()),
    ],
)
def test_text_cast_filters_overlap_ranges_and_reset_url_bounds(catalog_db, bounds, expected):
    with get_session() as session:
        session.add_all(
            [
                Text(title="Flexible", total_cast_min=4, total_cast_max=6),
                Text(title="Open high", total_cast_min=4),
                Text(title="Open low", total_cast_max=6),
                Text(title="Zero", total_cast_min=0, total_cast_max=0, women_min=0, women_max=0),
            ]
        )
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_texts.py")
    app.query_params.update(bounds)
    app.run()
    assert not app.exception
    html = "\n".join(item.proto.body for item in app.get("html"))
    names = set(re.findall(r'<div class="text-card-head"><h4><a\b[^>]*>(.*?)</a></h4>', html))
    assert names == expected
    if not expected:
        assert any("Untergrenze" in item.value for item in app.error)
    app.button(key="filter_text__reset").click().run()
    assert not app.exception
    assert not set(bounds).intersection(app.query_params)


def test_text_catalog_combines_age_keywords_and_false_rights_with_author_cards(catalog_db):
    with get_session() as session:
        text = session.exec(select(Text).where(Text.title == "Z Text")).one()
        person = session.exec(select(Person).where(Person.name == "Z Person")).one()
        text.suggested_min_age, text.total_cast_min, text.total_cast_max = 12, 4, 6
        text.keywords, text.has_role_book = ["Freundschaft"], False
        session.add_all([text, TextContribution(text_id=text.id, person_id=person.id, role="author")])
        session.add(Text(title="Too old", suggested_min_age=18, keywords=text.keywords, has_role_book=False))
        session.add(Text(title="No rights info", suggested_min_age=10, keywords=text.keywords))
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_texts.py")
    app.query_params.update(suggested_min_age_to="12", keywords=["Freundschaft"], has_role_book="Nein")
    app.run()
    assert not app.exception
    assert app.selectbox(key="has_role_book").value is False
    body = "\n".join(item.proto.body for item in app.get("html"))
    assert "Z Text</a>" in body and "Too old</a>" not in body and "No rights info</a>" not in body
    assert 'class="text-card-authors"' in body and "Z Person</a>" in body
    assert '>3</span><span class="text-card-stat-label">Produktionen gesamt</span>' in body
    assert "4-6 Rollen" in body and "Ab 12 Jahren" in body
    app.button(key="filter_text__reset").click().run()
    assert not app.exception
    assert not {"suggested_min_age_to", "keywords", "has_role_book"}.intersection(app.query_params)


def test_text_catalog_groups_lineage_deduplicates_titles_and_searches_subcard_contributors(catalog_db):
    with get_session() as session:
        shakespeare = Person(name="William Shakespeare")
        schlegel = Person(name="August Wilhelm Schlegel")
        mueller = Person(name="Heiner Müller")
        hamlet = Text(title="Hamlet", genre="play", languages=["en"])
        tr_same = Text(title="Hamlet", genre="play", languages=["de"])
        based = Text(title="Die Hamletmaschine", genre="play", languages=["de"])
        standalone_zero = Text(title="Zero Play", genre="play", languages=["de"])
        session.add_all([shakespeare, schlegel, mueller, hamlet, tr_same, based, standalone_zero])
        session.flush()
        p_hamlet = Production(name="Hamlet")
        p_schlegel_1 = Production(name="Hamlet Schlegel 1")
        p_schlegel_2 = Production(name="Hamlet Schlegel 2")
        p_based = Production(name="Hamletmaschine")
        session.add_all(
            [
                TextContribution(text_id=hamlet.id, person_id=shakespeare.id, role="author"),
                TextContribution(text_id=tr_same.id, person_id=schlegel.id, role="translator"),
                TextContribution(text_id=based.id, person_id=mueller.id, role="author"),
                TextLineage(source_text_id=hamlet.id, derived_text_id=tr_same.id, relation=LineageRelation.TRANSLATION),
                TextLineage(source_text_id=hamlet.id, derived_text_id=based.id, relation=LineageRelation.BASED_ON),
                p_hamlet,
                p_schlegel_1,
                p_schlegel_2,
                p_based,
                ProductionText(production_id=p_hamlet.id, text_id=hamlet.id),
                ProductionText(production_id=p_schlegel_1.id, text_id=tr_same.id),
                ProductionText(production_id=p_schlegel_2.id, text_id=tr_same.id),
                ProductionText(production_id=p_based.id, text_id=based.id),
            ]
        )
        session.commit()

    index = build_text_lineage_index()
    # Unfiltered default sort ranks Hamlet first by rolled-up family count (1 + 2 + 1 = 4)
    cards, total = catalog_text_families_page(
        "", [], limit=12, offset=0, sort_by="premiere", descending=True, lineage_index=index
    )
    assert total == 4  # Z Text, A Text, Hamlet, Zero Play (derived texts are grouped under Hamlet)
    assert cards[0]["title"] == "Hamlet"
    assert cards[0]["total_production_count"] == 4
    assert len(cards[0]["translations"]) == 1 and len(cards[0]["other_linked"]) == 1

    # Ascending sort puts 0-production roots before nonzero roots
    asc_cards, asc_total = catalog_text_families_page(
        "", [], limit=12, offset=0, sort_by="premiere", descending=False, lineage_index=index
    )
    assert asc_total == 4
    assert asc_cards[-1]["title"] == "Hamlet"

    # Searching a subcard's author surfaces the root card and flags only the matched subcard
    app = AppTest.from_file(VIEWS / "catalog_texts.py")
    app.query_params.update(q="Heiner Müller")
    app.run()
    assert not app.exception
    html = "\n".join(item.proto.body for item in app.get("html"))
    assert ">Hamlet</a></h4>" in html
    assert '<span class="text-card-match">Treffer</span>' in html
    assert ">Die Hamletmaschine</a>" in html
    assert ">August Wilhelm Schlegel</a>" in html
    # Same-title translation omits redundant "Hamlet" title in its row
    assert html.count(">Hamlet</a>") == 1


def test_text_detail_renders_shared_lineage_card_and_sources(catalog_db):
    with get_session() as session:
        shakespeare = Person(name="William Shakespeare")
        schlegel = Person(name="August Wilhelm Schlegel")
        hamlet = Text(title="Hamlet", genre="play", languages=["en"])
        tr_same = Text(title="Hamlet", genre="play", languages=["de"])
        source = Source(name="Theatertexte", base_url="https://theatertexte.de")
        session.add_all([shakespeare, schlegel, hamlet, tr_same, source])
        session.flush()
        p_hamlet = Production(name="Hamlet")
        p_schlegel = Production(name="Hamlet Schlegel")
        session.add_all(
            [
                TextContribution(text_id=hamlet.id, person_id=shakespeare.id, role="author"),
                TextContribution(text_id=tr_same.id, person_id=schlegel.id, role="translator"),
                TextLineage(source_text_id=hamlet.id, derived_text_id=tr_same.id, relation=LineageRelation.TRANSLATION),
                p_hamlet,
                p_schlegel,
                ProductionText(production_id=p_hamlet.id, text_id=hamlet.id),
                ProductionText(production_id=p_schlegel.id, text_id=tr_same.id),
                EntitySource(
                    entity_type=EntityType.TEXT,
                    entity_id=hamlet.id,
                    source_id=source.id,
                    external_url="https://theatertexte.de/hamlet",
                ),
            ]
        )
        session.commit()
        hamlet_id, tr_id = str(hamlet.id), str(tr_same.id)

    # Root text detail: shows family lineage card + sources
    root_app = AppTest.from_file(VIEWS / "detail.py")
    root_app.query_params.update(kind="text", id=hamlet_id)
    root_app.run()
    assert not root_app.exception
    root_app.session_state[f"text_tabs_{hamlet_id}"] = root_app.tabs[1].label
    root_app.run()
    assert not root_app.exception
    root_html = "\n".join(item.proto.body for item in root_app.get("html"))
    assert "August Wilhelm Schlegel" in root_html
    assert '>2</span><span class="text-card-stat-label">Produktionen gesamt</span>' in root_html
    root_app.session_state[f"text_tabs_{hamlet_id}"] = root_app.tabs[3].label
    root_app.run()
    assert not root_app.exception
    assert any("Theatertexte" in item.value for item in root_app.markdown)

    # Derived text detail: shows upstream origin + root header + Aktuell marker on self
    derived_app = AppTest.from_file(VIEWS / "detail.py")
    derived_app.query_params.update(kind="text", id=tr_id)
    derived_app.run()
    assert not derived_app.exception
    derived_app.session_state[f"text_tabs_{tr_id}"] = derived_app.tabs[1].label
    derived_app.run()
    assert not derived_app.exception
    derived_html = "\n".join(item.proto.body for item in derived_app.get("html"))
    assert 'class="text-detail-origin"' in derived_html and "Übersetzung von" in derived_html
    assert '<span class="text-card-match">Aktuell</span>' in derived_html
    assert ">Hamlet</a></h4>" in derived_html


def test_text_search_defaults_to_relevance_prioritizes_main_title_and_highlights(catalog_db):
    with get_session() as session:
        hamlet = Text(title="Hamlet", genre="play", languages=["en"])
        alpha_prefix = Text(title="A Hamlet Story", genre="play", languages=["de"])
        subcard_parent = Text(title="Alpha Werk", genre="play", languages=["de"])
        subcard_child = Text(title="Hamlet Variation", genre="play", languages=["de"])
        mueller = Person(name="Heiner Müller")
        session.add_all([hamlet, alpha_prefix, subcard_parent, subcard_child, mueller])
        session.flush()
        alphas = [Production(name=f"Alpha {i}") for i in range(10)]
        p_hamlet = Production(name="Hamlet")
        session.add_all(
            [
                TextContribution(text_id=subcard_child.id, person_id=mueller.id, role="author"),
                TextLineage(
                    source_text_id=subcard_parent.id,
                    derived_text_id=subcard_child.id,
                    relation=LineageRelation.BASED_ON,
                ),
                # Give Alpha Werk far more productions so production-count sort would put it first.
                *alphas,
                p_hamlet,
                *(ProductionText(production_id=p.id, text_id=subcard_parent.id) for p in alphas),
                ProductionText(production_id=p_hamlet.id, text_id=hamlet.id),
            ]
        )
        session.commit()

    # Without search: no "Relevanz" sort option
    app = AppTest.from_file(VIEWS / "catalog_texts.py")
    app.run()
    assert not app.exception
    assert "Relevanz" not in app.selectbox(key="sort").options

    # Enter search "Hamlet": switches to Relevanz (default), exact main title ranks #1, terms highlighted
    app.text_input(key="q").set_value("Hamlet").run()
    assert not app.exception
    assert app.selectbox(key="sort").value == "relevance"
    assert "Relevanz" in app.selectbox(key="sort").options
    html_cards = [item.proto.body for item in app.get("html") if 'class="text-card"' in item.proto.body]
    assert '<mark class="text-card-hl">Hamlet</mark>' in html_cards[0]
    assert ">Alpha Werk</a>" not in html_cards[0]

    # Accent-insensitive highlight ("muller" highlights "Müller")
    app.text_input(key="q").set_value("muller").run()
    assert not app.exception
    html_muller = "\n".join(item.proto.body for item in app.get("html"))
    assert '<mark class="text-card-hl">Müller</mark>' in html_muller

    # Clearing search removes Relevanz option cleanly
    app.text_input(key="q").set_value("").run()
    assert not app.exception
    assert "Relevanz" not in app.selectbox(key="sort").options


def test_catalog_chips_remove_only_their_filter_and_keep_url_sort(catalog_db):
    app = AppTest.from_file(VIEWS / "catalog_texts.py")
    app.query_params.update(
        q="missing", total_cast_from="0", total_cast_to="2", has_role_book="Nein", sort="Titel", order="desc"
    )
    app.run()
    assert not app.exception
    assert "0 Treffer" in [caption.value for caption in app.caption]
    assert not app.expander[0].get("button")
    assert app.button(key="filter_text__remove_Besetzung gesamt").label == "Besetzung gesamt: 0 - 2"
    assert app.button(key="filter_text__remove_Rollenbuch vorhanden").label == "Rollenbuch vorhanden: Nein"
    app.button(key="filter_text__remove_Besetzung gesamt").click().run()
    assert not app.exception
    assert not {"total_cast_from", "total_cast_to"}.intersection(app.query_params)
    assert app.selectbox(key="has_role_book").value is False
    assert app.query_params["q"] == "missing"
    assert app.query_params["sort"] == "Titel" and app.query_params["order"] == "desc"
    app.button(key="filter_text__reset").click().run()
    assert not app.exception
    assert not {"q", "has_role_book"}.intersection(app.query_params)
    assert "2 Treffer" in [caption.value for caption in app.caption]
    assert app.query_params["sort"] == "Titel" and app.query_params["order"] == "desc"


def test_empty_theatre_catalog_can_clear_verified_filter(catalog_db):
    app = AppTest.from_file(VIEWS / "catalog_theater.py").run()
    assert not app.exception
    assert "0 Treffer" in [caption.value for caption in app.caption]
    assert any("Setze die Filter zurück" in info.value for info in app.info)
    app.button(key="filter_organization__remove_Nur geprüfte Theater").click().run()
    assert not app.exception
    assert app.session_state["verified_only"] is False
    assert "filter_organization__remove_Nur geprüfte Theater" not in [button.key for button in app.button]
    assert "2 Treffer" in [caption.value for caption in app.caption]


@pytest.mark.parametrize("kind", ["organization", "production"])
def test_catalog_does_not_repeat_city_in_results(monkeypatch, kind):
    def entry(name: str, city: str) -> dict:
        theatre = {"id": "theatre", "name": name, "address_locality": city, "address_country": "Deutschland"}
        if kind == "production":
            return {"id": name, "name": "Hamlet", "premiere": "2022-01-01", "organization": theatre}
        return {**theatre, "id": name, "production_count": 1}

    rows = [entry("Stadttheater Würzburg", "Würzburg"), entry("Thalia Theater", "Hamburg")]
    monkeypatch.setattr(catalog, "catalog_page", lambda *args, **kwargs: (rows, len(rows)))
    monkeypatch.setattr(catalog, "catalog_theatre_locations", lambda *args, **kwargs: [])
    monkeypatch.setattr(catalog, "catalog_suggestions", lambda *args: [])
    monkeypatch.setattr(catalog, "_summary", lambda *args: [])
    monkeypatch.setattr(filters, "get_unique_field_values", lambda *args, **kwargs: [])
    monkeypatch.setattr(catalog, "_facet_fields", list)
    file = "catalog_productions.py" if kind == "production" else "catalog_theater.py"
    app = AppTest.from_file(VIEWS / file)
    app.query_params["q"] = "test"
    app.run()
    assert not app.exception
    context = _production_cards(app) if kind == "production" else [item.proto.body for item in app.get("html")]
    assert sum(line.count("Würzburg") for line in context) == 1
    assert sum(line.count("Hamburg") for line in context) == 1
    if kind == "production":
        assert ">Thalia Theater · Hamburg</a>" in "".join(context)


@pytest.mark.parametrize("kind", ["organization", "production"])
def test_json_tag_filter_uses_own_tags_and_exact_values(catalog_db, kind):
    model = Organization if kind == "organization" else Production
    partial, count = catalog_page(model, "", [json_field_filter(model, "tags", ["Dram"])], limit=12)
    assert not partial and count == 0
    tags = ["Oper", "Drama"]
    rows, total = catalog_page(model, "", [json_field_filter(model, "tags", tags)], limit=12)
    assert total == (1 if kind == "organization" else 2)
    assert all(set(row["tags"]).intersection(tags) for row in rows)
    if kind == "organization":
        assert catalog_page(model, "", [json_field_filter(model, "tags", ["Drama"])], limit=12)[1] == 0
    else:
        assert catalog_page(model, "", [json_field_filter(model, "tags", ["Bühne"])], limit=12)[1] == 1


@pytest.mark.parametrize(
    ("file", "selected", "options", "badge"),
    [
        ("catalog_theater.py", "Oper", ["Oper"], ":gray-badge[Oper]"),
        ("catalog_productions.py", "Drama", ["Bühne", "Drama"], ":gray-badge[Drama]"),
    ],
)
def test_tag_multiselect_is_shareable_and_resettable(catalog_db, file, selected, options, badge):
    if file == "catalog_theater.py":
        with get_session() as session:
            theatre = session.exec(select(Organization).where(Organization.name == "Z Bühne")).one()
            theatre.latitude, theatre.longitude = 48, 16
            session.add(theatre)
            session.commit()
    app = AppTest.from_file(VIEWS / file)
    app.query_params.update(tags=[selected], verified_only="0")
    app.run()
    assert not app.exception
    widget = app.multiselect(key="tags")
    assert widget.options == options
    assert widget.value == [selected]
    if file == "catalog_productions.py":
        assert any(f"<span>{selected}</span>" in card for card in _production_cards(app))
    else:
        assert any(element.value == badge for element in app.markdown)
    assert "Kommende Premieren" not in [heading.value for heading in app.header]
    app.button(key=f"filter_{'production' if 'productions' in file else 'organization'}__reset").click().run()
    assert not app.exception
    assert "tags" not in app.query_params


def test_backfilled_facets_keep_source_pills_but_leave_keyword_filter(catalog_db):
    with get_session() as session:
        sync_vocabulary(session)
        row = session.exec(select(Production).where(Production.name == "Hamlet später")).one()
        row.tags = ["Schauspiel", "UA", "Drama", "Bühne"]
        session.add(row)
        session.commit()
        backfill_source_tags(session)
    field_value_options.clear()
    catalog._facet_fields.clear()
    try:
        app = AppTest.from_file(VIEWS / "catalog_productions.py")
        app.query_params.update(tag_form=["Schauspiel"], tag_premiere=["Uraufführung"], exclude_planned="false")
        app.run()
        assert not app.exception
        assert app.multiselect(key="tags").options == ["Bühne", "Drama"]
        assert _production_titles(app) == ["Hamlet später"]
        card = _production_cards(app)[0]
        assert "<span>Schauspiel</span>" in card
        assert "<span>UA</span>" in card
    finally:
        catalog._facet_fields.clear()


def test_production_catalog_omits_empty_keyword_filter(catalog_db):
    with get_session() as session:
        for row in session.exec(select(Production)):
            row.tags = ["Schauspiel", "UA"]
        session.commit()
    field_value_options.clear()
    app = AppTest.from_file(VIEWS / "catalog_productions.py").run()
    assert not app.exception
    assert "tags" not in [widget.key for widget in app.multiselect]
    assert "<span>UA</span>" in _production_cards(app)[0]


@pytest.mark.parametrize(
    ("sort_by", "descending", "names"),
    [
        ("name", False, ["Hamlet", "Hamlet morgen", "Hamlet später", "Ohne Datum", "Ungefähr"]),
        ("name", True, ["Ungefähr", "Ohne Datum", "Hamlet später", "Hamlet morgen", "Hamlet"]),
        ("premiere", False, ["Hamlet", "Hamlet morgen", "Hamlet später", "Ungefähr", "Ohne Datum"]),
        ("premiere", True, ["Ungefähr", "Hamlet später", "Hamlet morgen", "Hamlet", "Ohne Datum"]),
    ],
)
def test_production_sort_is_applied_before_pagination(catalog_db, sort_by, descending, names):
    rows, total = catalog_page(Production, "", [], limit=2, offset=1, sort_by=sort_by, descending=descending)
    assert total == 5
    assert [row["name"] for row in rows] == names[1:3]


def test_planned_filter_keeps_today_and_undated_but_not_tomorrow(catalog_db):
    today = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None, hour=23, minute=59, second=0, microsecond=0)
    with get_session() as session:
        session.add_all(
            [
                Production(name="Boundary today", premiere=today),
                Production(name="Boundary tomorrow", premiere=(today + timedelta(days=1)).replace(hour=0, minute=0)),
                Production(name="Boundary undated"),
            ]
        )
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_productions.py")
    app.query_params["q"] = "Boundary"
    app.run()
    assert not app.exception
    assert app.toggle(key="exclude_planned").value is True
    titles = _production_titles(app)
    assert "Boundary today" in titles
    assert "Boundary undated" in titles
    assert "Boundary tomorrow" not in titles
    app.toggle(key="exclude_planned").set_value(False).run()
    assert not app.exception
    assert "Boundary tomorrow" in _production_titles(app)
    assert app.toggle(key="exclude_planned").proto.query_param_key == "exclude_planned"
    app.button(key="filter_production__reset").click().run()
    assert app.toggle(key="exclude_planned").value is True


def test_production_sort_url_direction_button_and_pagination_reset(catalog_db, monkeypatch):
    monkeypatch.setattr(catalog, "PAGE_SIZE", 1)
    app = AppTest.from_file(VIEWS / "catalog_productions.py")
    app.query_params.update(exclude_planned="false", q="e", sort="Name", order="desc")
    app.run()
    assert not app.exception
    assert app.selectbox(key="sort").value == "name"
    assert "Ungefähr" in _production_titles(app)
    app.button(key="sort_direction").click().run()
    assert app.query_params.get("order") is None
    assert "Hamlet" in _production_titles(app)
    app.pagination[0].set_value(3).run()
    app.selectbox(key="sort").set_value("premiere").run()
    assert not app.exception
    assert app.pagination[0].value == 1
    assert "Ungefähr" in _production_titles(app)
    app.button(key="sort_direction").click().run()
    assert app.query_params["order"] == "asc"
    assert "Hamlet" in _production_titles(app)


def test_upcoming_preview_is_not_repeated_in_main_list(catalog_db):
    with get_session() as session:
        today = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None, hour=20, minute=0)
        session.add(Production(name="Heute Premiere", premiere=today))
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_productions.py").run()
    assert not app.exception
    titles = _production_titles(app)
    assert titles.count("Heute Premiere") == 1
    app.toggle(key="exclude_planned").set_value(False).run()
    titles = _production_titles(app)
    assert titles.count("Hamlet morgen") == 1
    assert titles.count("Ungefähr") == 1


def test_planned_filter_does_not_hide_upcoming_preview(catalog_db):
    with get_session() as session:
        tomorrow = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None) + timedelta(days=1)
        session.add(Production(name="Nächste Premiere", premiere=tomorrow))
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_productions.py").run()
    assert not app.exception
    assert app.toggle(key="exclude_planned").value is True
    assert "Kommende Premieren" in [heading.value for heading in app.header]
    assert app.text_input(key="organization_id").proto.placeholder == "Suchbegriff eingeben"
    assert app.multiselect(key="tags").proto.placeholder == "Schlagworte wählen"
    app.toggle(key="exclude_planned").set_value(False).run()
    assert "Kommende Premieren" in [heading.value for heading in app.header]


def test_suggestions_keep_duplicate_names_and_text_variant_identity(catalog_db):
    with get_session() as session:
        duplicates = [Production(name="Identischer Titel"), Production(name="Identischer Titel")]
        session.add_all(duplicates)
        session.commit()
        assert set(catalog_suggestions(Production, "Ident", [])) == {
            ("Identischer Titel", str(production.id)) for production in duplicates
        }
        text = session.exec(select(Text).where(Text.title == "Z Text")).one()
        text_id = str(text.id)
    app = AppTest.from_file(VIEWS / "catalog_texts.py")
    app.query_params["q"] = "Vari"
    app.run()
    assert not app.exception
    assert any(
        f'text-variante-{text_id}"' in element.value and ">Variante</a>" in element.value for element in app.markdown
    )
    assert app.text_input(key="q").value == "Vari"


def test_upcoming_loads_more_grouped_cards_without_duplicates(catalog_db):
    today = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None, hour=20, minute=0)
    with get_session() as session:
        session.add_all(
            Production(name=f"Neue Premiere {index}", premiere=today + timedelta(days=offset))
            for index, offset in enumerate([0, 0, 0, 1, 3, 7, 8, 30, 31, 40, 50, 60, 70])
        )
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_productions.py").run()
    assert not app.exception
    assert sum(title.startswith("Neue Premiere") for title in _production_titles(app)) == 9
    assert {"Heute", "Morgen", "In den nächsten Tagen"} <= {item.value for item in app.subheader}
    app.button(key="upcoming_more").click().run()
    assert not app.exception
    assert sum(title.startswith("Neue Premiere") for title in _production_titles(app)) == 13
    assert {"In den nächsten Wochen", "Später"} <= {item.value for item in app.subheader}
    assert not any(button.key == "upcoming_more" for button in app.button)
    app.toggle(key="exclude_planned").set_value(False).run()
    titles = [title for title in _production_titles(app) if title.startswith("Neue Premiere")]
    assert len(titles) == len(set(titles)) == 13


def test_upcoming_can_load_beyond_catalog_query_limit(catalog_db):
    with get_session() as session:
        tomorrow = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None) + timedelta(days=1)
        session.add_all(Production(name=f"Premiere {index}", premiere=tomorrow) for index in range(105))
        session.commit()
    entries, count = catalog._upcoming(108)
    assert len(entries) == count == 105
    assert len({entry["id"] for entry in entries}) == 105


def test_upcoming_loads_every_today_plus_six_later(catalog_db):
    today = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None, hour=20, minute=0)
    with get_session() as session:
        session.add_all(Production(name=f"Heute {index:03}", premiere=today) for index in range(105))
        session.add_all(
            Production(name=f"Morgen {index:03}", premiere=today + timedelta(days=1)) for index in range(10)
        )
        session.commit()
    entries, count = catalog._upcoming(6)
    assert count == 115
    assert len(entries) == 111
    assert sum(entry["name"].startswith("Heute ") for entry in entries) == 105
    assert sum(entry["name"].startswith("Morgen ") for entry in entries) == 6


def test_upcoming_map_deduplicates_and_highlights_theatre(catalog_db):
    today = datetime.now(ZoneInfo("Europe/Berlin")).replace(tzinfo=None, hour=20, minute=0)
    with get_session() as session:
        theatre = session.exec(select(Organization).where(Organization.name == "Z Bühne")).one()
        theatre_id = str(theatre.id)
        theatre.latitude, theatre.longitude = 48, 16
        session.add(theatre)
        session.add_all(
            [
                Production(name="Heute eins", premiere=today, organization_id=theatre.id),
                Production(name="Heute zwei", premiere=today, organization_id=theatre.id),
                Production(name="Ohne Theater", premiere=today),
            ]
        )
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_productions.py")
    app.session_state["upcoming_hover_location"] = theatre_id
    app.run()
    assert not app.exception
    points = _map_points(app, "upcoming_map")
    assert len(points) == 1
    assert points[0]["id"] == theatre_id
    assert points[0]["color"] == [255, 170, 0, 255]


def test_theatre_viewport_filters_full_catalog_and_wraps_dateline(catalog_db):
    with get_session() as session:
        session.add_all(
            [
                Organization(name="West", latitude=0, longitude=-175),
                Organization(name="East", latitude=0, longitude=175),
                Organization(name="Outside", latitude=0, longitude=0),
                Organization(name="Unmapped"),
            ]
        )
        session.commit()
    bounds = {"south": -10, "north": 10, "west": 170, "east": 190}
    rows, total = catalog_page(Organization, "", catalog._viewport_filter(bounds), limit=12)
    assert total == 2
    assert {row["name"] for row in rows} == {"West", "East"}
    with pytest.raises(ValueError, match="Invalid theatre map viewport"):
        catalog._viewport_filter({"south": float("nan"), "north": 10, "west": 0, "east": 1})


def test_theatre_bbox_deeplink_combines_filters_and_rejects_bad_bounds(catalog_db):
    with get_session() as session:
        theatre = session.exec(select(Organization).where(Organization.name == "Z Bühne")).one()
        theatre.latitude, theatre.longitude = 48, 16
        session.add(theatre)
        session.add(Organization(name="Other", tags=["Oper"], latitude=52, longitude=13))
        session.commit()
    app = AppTest.from_file(VIEWS / "catalog_theater.py")
    app.query_params.update(verified_only="0", bbox="15,47,17,49", tags=["Oper"])
    app.run()
    assert not app.exception
    html = "".join(item.proto.body for item in app.get("html"))
    assert "Z Bühne" in html and ">Other</a>" not in html
    assert app.multiselect(key="tags").value == ["Oper"]
    app.query_params["bbox"] = "not-a-box"
    app.run()
    assert not app.exception
    assert any("Ungültiger Kartenausschnitt" in item.value for item in app.error)


@pytest.mark.parametrize("value", ["nan,0,1,1", "0,10,1,1", "0,0,361,1", "0,0,0,1", "x"])
def test_invalid_bbox_is_rejected(value):
    with pytest.raises(ValueError, match="Invalid map bounding box"):
        parse_bbox(value)


def test_theatre_catalog_excludes_unmapped_entries(catalog_db):
    app = AppTest.from_file(VIEWS / "catalog_theater.py")
    app.query_params["verified_only"] = "0"
    app.run()
    assert not app.exception
    assert any("keine Koordinaten" in item.value for item in app.caption)
    assert not any('class="production-card"' in item.proto.body for item in app.get("html"))


@pytest.mark.parametrize(
    ("days", "label"),
    [
        (0, "Heute"),
        (1, "Morgen"),
        (2, "In den nächsten Tagen"),
        (7, "In den nächsten Tagen"),
        (8, "In den nächsten Wochen"),
        (30, "In den nächsten Wochen"),
        (31, "Später"),
    ],
)
def test_premiere_groups_use_calendar_day_boundaries(days, label):
    today = datetime(2026, 12, 1)
    entry = {"premiere": (today + timedelta(days=days, hours=23)).isoformat()}
    assert catalog._premiere_group(entry, today.date()) == label


def test_statistics_reuses_all_catalog_aggregates(catalog_db):
    with get_session() as session:
        person = session.exec(select(Person).where(Person.name == "Z Person")).one()
        person.nationality = "Österreich"
        session.add(person)
        session.commit()
    catalog._summary.clear()
    app = AppTest.from_file(VIEWS / "statistics.py").run()
    assert not app.exception
    assert app.title[0].value == "Statistiken"
    assert {item.value for item in app.subheader} == {config[3] for config in catalog.CATALOGS.values()}
    assert len(app.get("vega_lite_chart")) == 4
    catalog._summary.clear()


def test_production_cards_link_title_and_chevron_and_escape_source_content():
    app = AppTest.from_string("""
from frontend.views.organization import render_production_card
render_production_card({
    "id": "production",
    "name": 'Hamlet <script>alert("title")</script>',
    "premiere": "2099-11-30",
    "performance_dates": ["2099-12-01", "2099-12-03T19:30", "2099-12-02"],
    "organization": {"id": "theatre", "name": "Bühne", "address_locality": "Wien"},
    "duration": 90,
    "suggested_min_age": 0,
    "description": "<img src=x onerror=alert(1)>",
    "critics": ["<script>alert('review')</script>"],
    "tags": ["<script>tag</script>"],
    "text": {"title": "<script>text</script>"},
    "memberships": [{"role_name": "director", "person": {"name": "<script>person</script>"}}],
})
""").run()
    assert not app.exception
    card = _production_cards(app)[0]
    assert '<h4><a href="produktion-hamlet-script-alert-title-script-production"' in card
    assert "Produktion ansehen" not in card
    assert 'class="production-card-chevron" aria-hidden="true"' in card
    assert ">Bühne · Wien</a>" in card
    assert "90 Minuten · Ab 0 Jahren" in card
    assert "Premiere: 30.11.2099 · 01.12.2099, 02.12.2099 (+1 weitere)</p>" in card
    assert "<summary>Beschreibung</summary>" not in card and "<summary>Kritiken</summary>" in card
    assert "<script>" not in card and "<img" not in card
    assert "&lt;script&gt;" in card and "&lt;img" not in card


@pytest.mark.parametrize(
    ("tags", "kind"),
    [
        ([" Schauspiel "], "play"),
        (["Operette"], "opera"),
        (["Musical"], "musical"),
        (["Konzert"], "concert"),
        (["Ballett"], "dance"),
        (["Schauspiel", "Jugendtheater"], "youth"),
        (["unbekannt"], None),
        ([], None),
    ],
)
def test_production_card_type_accent(tags, kind):
    app = AppTest.from_string(
        f"""
from frontend.views.organization import render_production_card
render_production_card({{"id": "test", "name": "Test", "tags": {tags!r}}})
"""
    ).run()
    assert not app.exception
    html = next(item.proto.body for item in app.get("html") if '<article class="production-card">' in item.proto.body)
    if kind:
        assert f'<span class="production-type-{kind}" hidden></span>' in html
    else:
        assert '<span class="production-type-' not in html


def test_published_card_type_overrides_source_and_is_visible(catalog_db):
    with get_session() as session:
        sync_vocabulary(session)
        production = session.exec(select(Production).where(Production.name == "Hamlet später")).one()
        person = session.exec(select(Person).where(Person.name == "Z Person")).one()
        session.add(ProductionMembership(person_id=person.id, production_id=production.id, role_name="actor"))
        set_production_tags(session, production.id, {"form.oper"}, "editor")
        session.commit()
        production_id = str(production.id)
        organization_id = str(production.organization_id)
        person_id = str(person.id)
        linked_text = session.exec(
            select(ProductionText.text_id).where(ProductionText.production_id == production.id)
        ).one()
        stagings = library.stagings(session, linked_text)
    rows, _ = catalog_page(Production, "", [], limit=12)
    row = next(row for row in rows if row["id"] == production_id)
    assert "Oper & Operette" in row["card_tags"]
    assert "Schauspiel" not in row["card_tags"]
    person_row = next(row for row in get_people_productions([person_id]) if row["id"] == production_id)
    theatre_row = next(
        row for row in get_organization_profile(organization_id)["productions"] if row["id"] == production_id
    )
    staging = next(row for row in stagings if str(row["id"]) == production_id)
    assert person_row["card_tags"] == theatre_row["card_tags"] == staging["card_tags"] == row["card_tags"]
    app = AppTest.from_string(f"""
from frontend.views.organization import render_production_card
render_production_card({theatre_row!r}, show_organization=False, theatre_profile=True)
""").run()
    assert not app.exception
    card = _production_cards(app)[0]
    assert 'class="production-type-opera"' in card
    assert "<span>Oper &amp; Operette</span>" in card
