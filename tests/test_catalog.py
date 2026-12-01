import re
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from streamlit.proto.Block_pb2 import Block
from streamlit.testing.v1 import AppTest

from backend.entity_management import catalog_page, catalog_suggestions, catalog_summary, json_field_filter
from backend.models import Organization, Person, Production, ProductionMembership, Text, TextContribution, TextTitle
from backend.taxonomy import backfill_source_tags, set_production_tags, sync_vocabulary
from backend.user_management import get_session
from frontend.management import filters
from frontend.management.filters import field_value_options
from frontend.views import catalog
from frontend.views.helpers import theatre_label

VIEWS = Path(__file__).resolve().parents[1] / "frontend" / "views"


def _production_titles(app: AppTest) -> list[str]:
    return [
        unescape(title)
        for card in _production_cards(app)
        for title in re.findall(r"<h4><a\b[^>]*>(.*?)</a></h4>", card, flags=re.DOTALL)
    ]


def _production_cards(app: AppTest) -> list[str]:
    """Each card body plus its separately rendered tag row."""
    return "".join(element.proto.body for element in app.get("html")).split('<article class="production-card">')[1:]


@pytest.fixture
def catalog_db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'catalog.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("backend.user_management._get_engine", lambda: engine)
    theatre = Organization(name="Z Bühne", address_locality="Wien", address_country="Österreich", tags=["Oper"])
    person = Person(name="Z Person")
    text = Text(title="Z Text", genre="play")
    past = Production(name="Hamlet", premiere="2011-06-01", organization_id=theatre.id, text_id=text.id, tags=["Drama"])
    next_up = Production(name="Hamlet morgen", premiere="2026-11-21", organization_id=theatre.id, text_id=text.id)
    later = Production(
        name="Hamlet später",
        premiere="2026-11-30",
        organization_id=theatre.id,
        text_id=text.id,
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
                Production(name="Ungefähr", premiere="2027"),
                Production(name="Ohne Datum"),
                ProductionMembership(person_id=person.id, production_id=past.id, role_name="director"),
                ProductionMembership(person_id=person.id, production_id=past.id, role_name="actor"),
            ]
        )
        session.commit()
    field_value_options.clear()
    yield
    field_value_options.clear()
    engine.dispose()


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
    assert "Variante" in [element.value for element in app.text]
    assert any("Anmelden, damit" in element.value for element in app.caption)
    assert any(f"detail?kind=person&amp;id={person_id}" in element.value for element in app.markdown)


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
            f"detail?kind=production&amp;id={production.id}" in element.value and ">Hamlet morgen</a>" in element.value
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
    app.text_input(key="q").set_value("Wien").run()
    assert not app.exception
    assert app.pagination[0].value == 1


@pytest.mark.parametrize(
    ("name", "city", "label"),
    [
        ("Stadttheater Würzburg", " WÜRZBURG ", "Stadttheater Würzburg"),
        ("Thalia Theater", "Hamburg", "Thalia Theater · Hamburg"),
        ("Schauspielhaus Zürich", "Zu\u0308rich", "Schauspielhaus Zürich"),
        ("Burgtheater", None, "Burgtheater"),
    ],
)
def test_theatre_label_only_adds_missing_city(name, city, label):
    assert theatre_label(name, city) == label


@pytest.mark.parametrize("kind", ["organization", "production"])
def test_catalog_does_not_repeat_city_in_results(monkeypatch, kind):
    def entry(name: str, city: str) -> dict:
        theatre = {"id": "theatre", "name": name, "address_locality": city, "address_country": "Deutschland"}
        if kind == "production":
            return {"id": name, "name": "Hamlet", "premiere": "2022-01-01", "organization": theatre}
        return {"id": name, "production_count": 1, **theatre}

    rows = [entry("Stadttheater Würzburg", "Würzburg"), entry("Thalia Theater", "Hamburg")]
    monkeypatch.setattr(catalog, "catalog_page", lambda *args, **kwargs: (rows, len(rows)))
    monkeypatch.setattr(catalog, "catalog_suggestions", lambda *args: [])
    monkeypatch.setattr(catalog, "_summary", lambda *args: [])
    monkeypatch.setattr(filters, "get_unique_field_values", lambda *args, **kwargs: [])
    monkeypatch.setattr(catalog, "_facet_fields", list)
    file = "catalog_productions.py" if kind == "production" else "catalog_theater.py"
    app = AppTest.from_file(VIEWS / file)
    app.query_params["q"] = "test"
    app.run()
    assert not app.exception
    context = _production_cards(app) if kind == "production" else [item.value for item in [*app.text, *app.caption]]
    assert sum(line.count("Würzburg") for line in context) == (1 if kind == "production" else 0)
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
        f'detail?kind=text&amp;id={text_id}"' in element.value and ">Variante</a>" in element.value
        for element in app.markdown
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
    assert sum(title.startswith("Neue Premiere") for title in _production_titles(app)) == 6
    assert {"Heute", "Morgen", "In den nächsten Tagen"} <= {item.value for item in app.subheader}
    app.button(key="upcoming_more").click().run()
    assert not app.exception
    assert sum(title.startswith("Neue Premiere") for title in _production_titles(app)) == 12
    assert {"In den nächsten Wochen", "Später"} <= {item.value for item in app.subheader}
    app.button(key="upcoming_more").click().run()
    assert not app.exception
    assert sum(title.startswith("Neue Premiere") for title in _production_titles(app)) == 13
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
    "premiere": "invalid",
    "organization": {"id": "theatre", "name": "Bühne", "address_locality": "Wien"},
    "duration": 90,
    "suggested_min_age": 0,
    "description": "<img src=x onerror=alert(1)>",
    "critics": ["<script>alert('review')</script>"],
    "tags": ["<script>tag</script>"],
    "text": {"title": "<script>text</script>"},
    "memberships": [{"role_name": "director", "person": {"name": "<script>person</script>"}}],
}, compact=True)
""").run()
    assert not app.exception
    card = _production_cards(app)[0]
    assert '<h4><a href="detail?kind=production&amp;id=production"' in card
    assert "Produktion ansehen" not in card
    assert 'class="production-card-chevron" aria-hidden="true"' in card
    assert ">Bühne · Wien</a>" in card
    assert "90 Minuten · Ab 0 Jahren" in card
    assert '<p role="alert">Ungültiges Premierendatum: invalid</p>' in card
    assert "<summary>Beschreibung</summary>" in card and "<summary>Kritiken</summary>" in card
    assert "<script>" not in card and "<img" not in card
    assert "&lt;script&gt;" in card and "&lt;img" in card
