import json
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pyarrow as pa
import pytest
import streamlit as st
from sqlmodel import Session, SQLModel, create_engine
from streamlit.testing.v1 import AppTest

from backend import entity_management
from backend.config import role_label
from backend.models import (
    Organization,
    OrganizationName,
    Person,
    Production,
    ProductionMembership,
    Text,
    TextContribution,
)
from frontend.views import organization, person, production
from frontend.views.helpers import entity_link, production_people


@pytest.fixture(autouse=True)
def public_ratings(monkeypatch):
    monkeypatch.setattr("frontend.views.personal.library.rating_summary", lambda *_: None)


PRODUCTION_SCRIPT = """
import streamlit as st
from frontend.views.production import render_production
render_production(st.session_state.profile)
"""
PERSON_SCRIPT = """
import streamlit as st
from frontend.views.person import render_person
render_person(st.session_state.profile)
"""


@pytest.mark.parametrize("role", ["Vermittlung", "VERMITTLUNG", "theatre_educator"])
def test_educator_role_label(role: str) -> None:
    assert role_label(role) == "Theaterpädagogik"


def test_unknown_role_label_preserves_source_text() -> None:
    assert role_label("Example character") == "Example character"
    assert not role_label(None)


def test_music_theatre_direction_label_stays_distinct() -> None:
    assert role_label("musiktheaterregie") == "Musiktheaterregie"
    assert role_label("choreografie / direktion") == "Choreografie / Direktion"
    assert role_label("sopran") == "Sopran"
    assert role_label("assistenz musiktheaterregie") == "Assistenz Musiktheaterregie"


def test_existing_singing_and_music_theatre_credits_are_grouped() -> None:
    credits = [
        {"role_name": "gesang (weibliche solopartien)", "person": {"name": "Singer", "id": "1"}},
        {"role_name": "musiktheaterregie", "person": {"name": "Director", "id": "2"}},
    ]
    assert organization.production_credit_line({"memberships": credits}) == "Regie: **Director** · mit Singer"


def test_existing_person_types_are_classified_without_changing_stored_values() -> None:
    record = Person(
        name="Example", type=["gesang (weibliche solopartien)", "musiktheaterregie", "director", "other role"]
    )
    assert entity_management._public_snapshot(record)["type"] == ["singer", "director", "other role"]
    assert record.type == ["gesang (weibliche solopartien)", "musiktheaterregie", "director", "other role"]


class LinkParser(HTMLParser):
    """Read the rendered anchor without depending on attribute order."""

    def handle_starttag(self, tag, attrs) -> None:
        """Capture link attributes."""
        if tag == "a":
            self.attributes = dict(attrs)


def test_entity_link_replaces_query_and_escapes_source_text(monkeypatch) -> None:
    markdown = Mock()
    monkeypatch.setattr("frontend.views.helpers.st.markdown", markdown)
    entity_id = str(UUID(int=1))
    entity_link('<script>alert("name")</script> & Bühne', "production", entity_id)
    html = markdown.call_args.args[0]
    parser = LinkParser()
    parser.feed(html)
    assert parser.attributes["target"] == "_self"
    assert urlsplit(parser.attributes["href"]).path == f"produktion-script-alert-name-script-buehne-{entity_id}"
    assert parse_qs(urlsplit(parser.attributes["href"]).query) == {}
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


@pytest.fixture
def credits(monkeypatch) -> tuple[dict, dict, dict, Mock]:
    alice = {"id": "alice", "name": "Alex"}
    bob = {"id": "bob", "name": "Alex"}
    theatre: dict[str, str | list[dict[str, str]]] = {"id": "theatre", "name": "Theater"}
    current = {
        "id": "current",
        "name": "Heute",
        "organization_id": "theatre",
        "organization": theatre,
        "premiere": "2026-01-03T22:00:00+02:00",
        "duration": 90,
        "suggested_min_age": 0,
        "description": "Eine Produktion",
        "memberships": [
            {"person": alice, "role_name": "Regie"},
            {"person": alice, "role_name": "Schauspiel", "character_name": "Hamlet"},
            {"person": bob, "role_name": "Musik"},
            {"person": None},
        ],
    }
    other = {
        "id": "other",
        "name": "Gestern",
        "organization_id": "theatre",
        "organization": {"id": "theatre", "name": "Theater"},
        "memberships": [{"person": alice, "role_name": "director"}, {"person": bob}, {"person": bob}],
    }
    away = {
        "id": "away",
        "name": "Anderswo",
        "organization": {"id": "away-theatre", "name": "Anderes Theater"},
        "organization_id": "away-theatre",
        "memberships": [{"person": alice, "role_name": "Schauspiel"}],
    }
    theatre["productions"] = [
        {"id": "current", "name": "Heute"},
        {"id": "other", "name": "Gestern"},
        {"id": "no-cast", "name": "Ohne Besetzung"},
    ]
    fetch = Mock(return_value=[current, other, away])
    monkeypatch.setattr(production, "get_people_productions", fetch)
    monkeypatch.setattr(person, "get_people_productions", fetch)
    monkeypatch.setattr(person, "get_person_works", Mock(return_value=[]))
    monkeypatch.setattr(organization, "entities_by_ids", lambda model, ids: [])
    return current, other, away, fetch


def test_production_profile_shows_theatre_navigation_facts_and_cast_without_tabs(credits) -> None:
    current, _, _, fetch = credits
    current["organization"]["address_locality"] = "Wien"
    current["performance_dates"] = ["2099-12-01", "2099-12-02", "2099-12-03"]
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    fetch.assert_called_once_with(["alice"])
    assert app.title[0].value == "Heute"
    assert not app.tabs
    assert not any("weitere Produktion" in element.label for element in app.expander)
    back = app.markdown[0].value
    assert ">Theater · Wien</a>" in back
    assert 'title="Produzierende Organisation"' in back
    elements = list(app.main)
    assert elements.index(app.title[0]) < elements.index(app.markdown[0])
    assert "theater-theater-theatre?verified_only=0" in back
    html = "\n".join(element.value for element in app.markdown)
    assert (
        "Premiere: 03.01.2026 · Vorstellungen: 01.12.2099, 02.12.2099 (+1 weitere) · 90 Minuten · Ab 0 Jahren" in html
    )
    assert "<strong>Regie</strong>:" in html
    assert "<strong>Schauspiel</strong>:" in html and ">Alex</a> (Hamlet)" in html
    assert "Eine Produktion" in html
    assert "Gleiche Textgrundlage" not in html
    assert 'produktion-heute-current"' not in html
    assert 'produktion-anderswo-away"' not in html
    assert "produktion-ohne-besetzung-no-cast" in html
    assert "person-alex-alice" in html
    assert not app.json
    assert not app.get("download_button")
    app.session_state["production_technical_current"] = True
    app.run()
    assert not app.exception
    assert json.loads(app.json[0].value) == current
    assert app.get("download_button")[0].proto.label == "Open Repertoire (ORIF) herunterladen"


def test_production_displays_dated_historical_name(credits) -> None:
    current, *_ = credits
    current["premiere"] = "1800"
    current["premiere_precision"] = "year"
    current["organization"]["alternative_names"] = [
        {
            "name": "Landestheater",
            "kind": "historical",
            "start_date": "1747",
            "end_date": "1850",
            "start_date_precision": "year",
            "end_date_precision": "year",
        }
    ]
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    assert "Landestheater (heute: Theater)" in app.markdown[0].value
    current["premiere"] = "1850"
    app.run()
    assert "Landestheater" not in app.markdown[0].value


def test_production_graph_includes_organization_names(monkeypatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        theatre = Organization(name="Theater")
        entry = Production(name="Stück", organization=theatre)
        session.add_all([entry, OrganizationName(organization_id=theatre.id, name="BST", kind="alternative")])
        session.commit()
        entry_id = str(entry.id)
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    graph = entity_management.get_entity_graph(Production, entry_id)
    assert graph["organization"]["alternative_names"][0]["name"] == "BST"
    engine.dispose()


def test_empty_production_omits_empty_sections_but_flags_invalid_data(credits) -> None:
    *_, fetch = credits
    fetch.return_value = []
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = {
        "id": "empty",
        "name": "Leer",
        "premiere": "invalid",
        "url": "javascript:alert(1)",
    }
    app.run()
    assert not app.exception
    fetch.assert_not_called()
    assert not app.markdown
    assert not app.header and not app.subheader
    assert not app.metric
    assert any("Ungültiges Premierendatum" in element.value for element in app.warning)
    assert any("Kein gültiger HTTP(S)-Link" in element.value for element in app.warning)
    assert not app.get("link_button")


def test_performance_calendar_counts_distinct_times_and_keeps_unavailable_data_out_of_labels() -> None:
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from frontend.views.production import _render_performances\n"
        "_render_performances(st.session_state.data)"
    )
    app.session_state.data = {
        "performance_dates": ["2026-12-20T14:00", "2026-12-20T19:00", "2026-12-28", "2027-01-03", "invalid"],
        "performances": [{"date": "2026-12-20T14:00", "venue": None}],
    }
    app.run()
    assert not app.exception
    app.selectbox[0].set_value(date(2026, 12, 1)).run()
    chart = app.get("vega_lite_chart")[0].proto
    rows = pa.ipc.open_stream(chart.datasets[0].data.data).read_all().to_pylist()
    assert {row["day"]: row["count"] for row in rows if row["count"]} == {20: 2, 28: 1}
    assert json.loads(chart.spec)["layer"][0]["encoding"]["color"]["scale"]["domain"] == [0, 2]
    assert "Spielstätte nicht hinterlegt" not in " ".join(row.value for row in app.markdown)
    assert any(row.value == "invalid" for row in app.markdown)
    app.selectbox[0].set_value(date(2027, 1, 1)).run()
    rows = pa.ipc.open_stream(app.get("vega_lite_chart")[0].proto.datasets[0].data.data).read_all().to_pylist()
    assert {row["day"]: row["count"] for row in rows if row["count"]} == {3: 1}


def test_production_omits_blank_text_credit(credits) -> None:
    current, *_ = credits
    current["texts"] = [{"title": None}, {"title": ""}]
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    assert not any("Text:" in row.value or "Zum Text" in row.value for row in app.caption)


def test_production_keeps_authors_when_text_title_is_missing(credits) -> None:
    current, *_ = credits
    current["texts"] = [{"title": None, "contributions": [{"role": "author", "person": {"id": "a", "name": "Autor"}}]}]
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    assert any("Von " in row.value and ">Autor</a>" in row.value for row in app.caption)


def test_year_only_premiere_and_legacy_theapolis_links_are_not_official(credits) -> None:
    current, *_ = credits
    current.update(premiere=None, premiere_year=2026, url="https://www2.theapolis.de/de/produktionen/123")
    current["organization"]["url"] = "https://www.theapolis.de/de/organization/theater"
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    html = "\n".join(element.value for element in app.markdown)
    assert "Premiere: 2026" in html
    assert "01.01.2026" not in html
    assert html.count(">Theapolis-Quelle</a>") == 2
    assert not app.get("link_button")


def test_production_preserves_sources_tags_and_critics(credits) -> None:
    current, *_ = credits
    current["organization"]["url"] = "https://theatre.example"
    current.update(
        tags=["Drama"],
        critics=["Eine Kritik"],
        url="https://theatre.example/production",
        sources=[{"title": "Archiv", "external_url": "https://archive.example/production"}],
    )
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    assert any(element.value == ":gray-badge[Drama]" for element in app.markdown)
    assert any(element.value == "Eine Kritik" for element in app.markdown)
    assert list(app.main).index(next(element for element in app.subheader if element.value == "Kritiken")) < list(
        app.main
    ).index(next(element for element in app.header if element.value == "Weitere Produktionen"))
    assert app.subheader[-1].value == "Quellen & Nachweise"
    assert app.markdown[-1].value == (
        '<p><a href="https://archive.example/production" target="_blank" rel="noopener noreferrer">'
        "Archiv</a> · archive.example · Noch nicht geprüft</p>"
    )
    assert {button.proto.url for button in app.get("link_button")} == {
        "https://theatre.example",
        "https://theatre.example/production",
    }


def test_production_hides_form_but_keeps_other_taxonomy(credits) -> None:
    current, *_ = credits
    current["taxonomy"] = [
        {"facet": facet, "label": label, "status": "published", "origin": "manual", "evidence": None}
        for facet, label in (("form", "Musical"), ("premiere", "Uraufführung"))
    ]
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    assert not any(caption.value == "Sparte" for caption in app.caption)
    assert any(caption.value == "Premierenstatus" for caption in app.caption)


@pytest.mark.parametrize("status", ["published", "rejected"])
def test_migrated_production_keeps_keyword_pills_and_respects_taxonomy_decisions(credits, status) -> None:
    current, *_ = credits
    current.update(
        tags=["UA", "Drama"],
        taxonomy=[
            {
                "code": "premiere.ua",
                "label": "Uraufführung",
                "layer": "profile",
                "facet": "premiere",
                "status": status,
                "origin": "manual",
                "evidence": None,
            }
        ],
    )
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    badges = [element.value for element in app.markdown if "-badge[" in element.value]
    assert ":gray-badge[Drama]" in badges
    assert ":gray-badge[UA]" not in badges
    assert (":blue-badge[Uraufführung]" in badges) == (status == "published")


def test_related_production_previews_are_distinct_sorted_and_limited(credits) -> None:
    current, _, away, fetch = credits
    entries = [
        {
            "id": f"entry-{year}",
            "name": f"Stück {year}",
            "premiere": str(year) if year % 2 else None,
            "premiere_year": year if year % 2 == 0 else None,
            "organization": {"address_locality": "Wien", "name": "Bühne am Fluss"},
            "memberships": [{"person_id": "alice", "role_name": " Regie "}],
        }
        for year in (2018, *range(2020, 2026))
    ]
    candidates = [*entries, entries[-1], {"id": "current", "name": "Heute"}, {"id": "undated", "name": "Unbekannt"}]
    current["text"] = {"title": "Die Vorlage", "productions": candidates}
    current["organization"]["productions"] = candidates
    fetch.return_value = [*candidates, current, away]
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    overflow = next(element for element in app.expander if element.label == "3 weitere Produktionen")
    assert not overflow.proto.expanded
    overflow_rows = overflow.markdown[0].value
    assert overflow_rows.count('target="_self"') == 3
    assert [overflow_rows.index(f'-{entry}"') for entry in ("entry-2020", "entry-2018", "undated")] == sorted(
        overflow_rows.index(f'-{entry}"') for entry in ("entry-2020", "entry-2018", "undated")
    )
    rows = [element.value for element in app.markdown if "-entry-" in element.value and element.value != overflow_rows]
    assert len(rows) == 3
    for row in rows:
        assert row.count('target="_self"') == 5
        indices = [row.index(f'-entry-{year}"') for year in range(2025, 2020, -1)]
        assert indices == sorted(indices)
    assert ">Stück 2025 · Wien · 2025</a>" in rows[0]
    assert ">Stück 2025 · 2025</a>" in rows[1]
    assert ">Stück 2025 · Bühne am Fluss · Wien · 2025</a>" in rows[2]
    footers = "\n".join(element.value for element in app.caption)
    assert '-theatre?verified_only=0" target="_self">Mehr vom Theater →</a>' in footers
    assert 'person-alex-alice" target="_self">Mehr von Alex →</a>' in footers
    assert sum(caption.value == "8 erfasste Premieren" for caption in app.caption) == 2
    assert not any(heading.value == "Premieren im Zeitverlauf" for heading in app.subheader)
    charts = app.get("vega_lite_chart")
    assert len(charts) == 2
    for chart in charts:
        spec = json.loads(chart.proto.spec)
        encoding = spec["encoding"]
        assert (encoding["x"]["field"], encoding["x"]["title"]) == ("year", "Premierenjahr")
        assert (encoding["y"]["field"], encoding["y"]["title"]) == ("count", "Premieren")
        assert [tooltip["field"] for tooltip in encoding["tooltip"]] == ["year", "count", "titles"]
        dataset = next(dataset for dataset in chart.proto.datasets if dataset.name == spec["data"]["name"])
        assert pa.ipc.open_stream(dataset.data.data).read_all().to_pylist() == [
            {
                "year": year,
                "count": int(year != 2019),
                "titles": "—" if year == 2019 else ("Heute" if year == 2026 else f"Stück {year}"),
            }
            for year in range(2018, 2027)
        ]


def test_related_text_chart_groups_publications_and_lists_titles(credits) -> None:
    current, *_ = credits
    version = {"id": "version", "title": "Bearbeitung", "published": "2021"}
    current["text"] = {
        "title": "Vorlage",
        "lineages_as_source": [
            {"relation": "adaptation", "derived_text": version},
            {"relation": "translation", "derived_text": version},
            {"relation": "translation", "derived_text": {"id": "undated", "title": "Ohne Datum"}},
            {"relation": "based_on", "derived_text": {"id": "excluded", "title": "Nicht enthalten"}},
        ],
        "lineages_as_derived": [
            {"relation": "translation", "source_text": {"id": "source", "title": "Original", "published": "2021"}},
        ],
    }
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    chart = app.get("vega_lite_chart")[-1]
    spec = json.loads(chart.proto.spec)
    assert spec["encoding"]["x"]["title"] == "Erscheinungsjahr"
    dataset = next(dataset for dataset in chart.proto.datasets if dataset.name == spec["data"]["name"])
    assert pa.ipc.open_stream(dataset.data.data).read_all().to_pylist() == [
        {"year": 2021, "count": 2, "titles": "Bearbeitung · Original"}
    ]
    html = "\n".join(element.value for element in app.markdown)
    assert "Ohne Datum · Erscheinungsjahr unbekannt" in html
    assert "Nicht enthalten" not in html


def test_collaborations_count_unique_productions_and_people_not_roles(credits) -> None:
    current, other, away, _ = credits
    theatres, collaborators = person.collaboration_groups([current, other, other, away], "alice")
    assert len(theatres["theatre"]["productions"]) == 2
    assert len(theatres["away-theatre"]["productions"]) == 1
    assert set(collaborators) == {"bob"}
    assert len(collaborators["bob"]["productions"]) == 2
    assert set(production_people(current)) == {"alice", "bob"}


def test_person_profile_has_linked_collaborations_and_biography(credits) -> None:
    current, *_ = credits
    current["tags"] = ["Drama"]
    current["critics"] = ["Kritik"]
    current["text"] = {"title": "Vorlage"}
    director = {"id": "director", "name": "<Alex & Co>"}
    current["memberships"].extend(
        [{"person": director, "role_name": "director"}, {"person": director, "role_name": "Regie"}]
    )
    app = AppTest.from_string(PERSON_SCRIPT)
    app.session_state.profile = {
        "id": "alice",
        "name": "Alex",
        "born": "1980-03-02",
        "type": ["actor", "director", "Eigene Rolle"],
        "nationality": "Österreich",
        "urls": ["https://person.example"],
    }
    app.run()
    assert not app.exception
    assert not app.metric
    assert [tab.label for tab in app.tabs] == [
        "Produktionen :grey-badge[3]",
        "Zusammenarbeit :grey-badge[2]",
        "Quellen & Nachweise :grey-badge[0]",
    ]
    assert "Schauspiel · Regie · Eigene Rolle · Österreich" in [item.value for item in app.caption]
    assert any(element.value == "Geboren: 02.03.1980" for element in app.caption)
    cards = [
        element.proto.body for element in app.get("html") if '<article class="production-card">' in element.proto.body
    ]
    current_card = next(card for card in cards if 'produktion-heute-current"' in card)
    assert "Heute" in current_card and ">Theater</a>" in current_card
    assert "Regie: Alex, &lt;Alex &amp; Co&gt;" in current_card
    assert current_card.count("&lt;Alex &amp; Co&gt;") == 1
    assert "Premiere: 03.01.2026" in current_card
    assert all(value not in current_card for value in ("90 Minuten", "Vorlage", "Schauspiel", "Musik", "Kritik"))
    assert any("<span>Drama</span>" in element.proto.body for element in app.get("html"))
    assert "Mit Theatern :grey-badge[2]" not in [item.value for item in app.subheader]
    app.session_state["person_tabs_alice"] = "Zusammenarbeit :grey-badge[2]"
    app.run()
    assert not app.exception
    assert "Mit Theatern :grey-badge[2]" in [item.value for item in app.subheader]
    assert "Mit Personen :grey-badge[2]" in [item.value for item in app.subheader]
    assert sum("Gemeinsame Produktionen: :grey-badge[2]" in element.value for element in app.caption) == 2
    app.session_state["collaboration_alice_person_bob"] = True
    app.run()
    assert not app.exception
    html = "\n".join(element.value for element in app.markdown)
    assert "person-alex-bob" in html
    assert "person-alex-alice" not in html
    assert "produktion-gestern-other" in html


@pytest.mark.parametrize("role", ["author", "composer"])
def test_author_and_composer_profiles_start_with_numbered_works(credits, monkeypatch, role: str) -> None:
    monkeypatch.setattr(
        person,
        "get_person_works",
        Mock(return_value=[{"id": "text-1", "title": "Ein Werk"}, {"id": "text-2", "title": "Zweites Werk"}]),
    )
    app = AppTest.from_string(PERSON_SCRIPT)
    app.session_state.profile = {"id": "alice", "name": "Alex", "type": [role]}

    app.run()

    assert not app.exception
    assert [tab.label for tab in app.tabs][:2] == ["Werke :grey-badge[2]", "Produktionen :grey-badge[3]"]
    assert "Werke" in [item.value for item in app.subheader]
    html = "\n".join(element.value for element in app.markdown)
    assert "text-ein-werk-text-1" in html
    assert "text-zweites-werk-text-2" in html


def test_person_collaborations_are_lazy_and_paged(credits) -> None:
    current, _, _, fetch = credits
    fetch.return_value = [
        {
            **current,
            "id": f"production-{index}",
            "organization": {"id": f"theatre-{index}", "name": f"Theatre {index:02}"},
            "memberships": [{"person": {"id": f"collaborator-{index}", "name": f"Person {index:02}"}}],
        }
        for index in range(30)
    ]
    app = AppTest.from_string(PERSON_SCRIPT)
    app.session_state.profile = {"id": "alice", "name": "Alex"}
    app.run()
    assert not app.exception
    assert "collaborator-" not in "\n".join(element.value for element in app.markdown)

    def cards() -> list[str]:
        return [item.proto.body for item in app.get("html") if '<article class="production-card">' in item.proto.body]

    assert len(cards()) == 12
    assert any('-production-0"' in card for card in cards())
    app.pagination[0].set_value(2).run()
    assert not app.exception
    assert any('-production-12"' in card for card in cards())
    assert not any('-production-0"' in card for card in cards())
    app.session_state["person_tabs_alice"] = "Zusammenarbeit :grey-badge[30]"
    app.run()
    assert not app.exception
    html = "\n".join(element.value for element in app.markdown)
    assert '-collaborator-0"' in html
    assert '-collaborator-12"' not in html
    app.pagination(key="collaborations_alice_person").set_value(2).run()
    assert not app.exception
    html = "\n".join(element.value for element in app.markdown)
    assert '-collaborator-12"' in html
    assert '-collaborator-0"' not in html


def test_person_productions_search_filter_sort_and_keep_missing_dates_last(credits) -> None:
    current, other, away, _ = credits
    current["tags"] = ["Drama"]
    other.update(premiere=None, premiere_year=2023, tags=["Komödie"])
    away.update(premiere="invalid", tags=["Drama"])
    app = AppTest.from_string(PERSON_SCRIPT)
    app.session_state.profile = {"id": "alice", "name": "Alex"}

    def card_names() -> list[str]:
        return [
            next(name for name in ("Heute", "Gestern", "Anderswo") if f">{name}</a>" in html.proto.body)
            for html in app.get("html")
            if '<article class="production-card">' in html.proto.body
        ]

    app.run()
    assert not app.exception
    assert card_names() == ["Heute", "Gestern", "Anderswo"]
    assert any("Ungültiges Premierendatum: invalid" in html.proto.body for html in app.get("html"))
    app.button(key="production_order_person_alice_direction").click().run()
    assert card_names() == ["Gestern", "Heute", "Anderswo"]
    app.multiselect(key="production_tags_person_alice").set_value(["Drama"]).run()
    assert card_names() == ["Heute", "Anderswo"]
    app.text_input(key="production_search_person_alice").set_value("Anders").run()
    assert card_names() == ["Anderswo"]
    app.button(key="production_filters_person_alice__reset").click().run()
    assert card_names() == ["Gestern", "Heute", "Anderswo"]
    app.date_input(key="production_dates_person_alice").set_value((date(2023, 1, 1), date(2023, 12, 31))).run()
    assert card_names() == ["Gestern"]
    assert any("Premiere: 2023" in html.proto.body for html in app.get("html"))
    assert not app.exception


@pytest.mark.parametrize("tags", [None, ["Drama"]])
def test_card_ratings_follow_content_and_actions_share_tags_row(monkeypatch, tags) -> None:
    def actions(production_id: str) -> None:
        st.button("Action", key=production_id)

    monkeypatch.setattr(organization, "render_card_actions", actions)
    monkeypatch.setattr(organization, "render_rating_summary", lambda *args: st.caption("Rating metadata"))
    app = AppTest.from_string("""
import streamlit as st
from frontend.views.organization import render_production_card_content
render_production_card_content("test", "<article>Content</article>", st.session_state.tags)
""")
    app.session_state.tags = tags
    app.run()
    assert not app.exception
    assert "<article>Content</article>" in app.main[0][0].proto.body
    assert app.caption[0].value == "Rating metadata"
    row = app.main[0][2]
    assert row.proto.flex_container.direction == row.proto.flex_container.HORIZONTAL
    assert len(row.get("button")) == 1
    html = [element.proto.body for element in row.get("html")]
    assert any("<span>Drama</span>" in value for value in html) == bool(tags)


def test_empty_person_profile(credits) -> None:
    *_, fetch = credits
    fetch.return_value = []
    app = AppTest.from_string(PERSON_SCRIPT)
    app.session_state.profile = {"id": "alice", "name": "Alex", "born": "bad-date"}
    app.run()
    assert not app.exception
    assert not app.metric
    assert [tab.label for tab in app.tabs][:2] == ["Produktionen :grey-badge[0]", "Zusammenarbeit :grey-badge[0]"]
    assert any("keine Produktionen" in element.value for element in app.info)
    assert any("Ungültiges Datum" in element.value for element in app.warning)
    app.session_state["person_tabs_alice"] = "Zusammenarbeit :grey-badge[0]"
    app.run()
    assert not app.exception
    assert "Mit Theatern :grey-badge[0]" in [item.value for item in app.subheader]
    assert "Mit Personen :grey-badge[0]" in [item.value for item in app.subheader]


def test_people_productions_query_is_scoped_distinct_and_detached(monkeypatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    alice, bob = Person(name="Alex"), Person(name="Alex")
    theatre = Organization(name="Theater")
    first = Production(name="Erste", organization=theatre)
    second = Production(name="Zweite")
    unrelated = Production(name="Unbeteiligt")
    with Session(engine) as session:
        session.add_all([alice, bob, first, second, unrelated])
        session.add_all(
            [
                ProductionMembership(person=alice, production=first, role_name="Regie"),
                ProductionMembership(person=alice, production=first, role_name="Schauspiel"),
                ProductionMembership(person=bob, production=first),
                ProductionMembership(person=bob, production=second),
            ]
        )
        session.commit()
        alice_id, bob_id = str(alice.id), str(bob.id)
        first_id, second_id = str(first.id), str(second.id)
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    rows = entity_management.get_people_productions([alice_id, bob_id, alice_id])
    assert [row["id"] for row in rows] == [first_id, second_id]
    assert rows[0]["organization"]["name"] == "Theater"
    assert set(production_people(rows[0])) == {alice_id, bob_id}
    assert len(rows[0]["memberships"]) == 3
    assert rows[1]["organization"] is None
    assert [row["id"] for row in entity_management.get_people_productions([alice_id])] == [first_id]
    assert entity_management.get_people_productions([str(UUID(int=0))]) == []
    assert entity_management.get_people_productions([]) == []
    assert entity_management.get_entity_graph(Production, first_id, max_depth=0)["id"] == first_id
    with pytest.raises(ValueError):
        entity_management.get_people_productions(["not-a-uuid"])
    with pytest.raises(ValueError):
        entity_management.get_entity_graph(Production, "not-a-uuid")
    engine.dispose()


def test_person_works_query_includes_only_unique_author_and_composer_texts(monkeypatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    person_record = Person(name="Alex")
    authored, composed, translated, unrelated = (
        Text(title=title) for title in ("Autorwerk", "Komposition", "Übersetzung", "Fremdes Werk")
    )
    with Session(engine) as session:
        session.add_all([person_record, authored, composed, translated, unrelated])
        session.add_all(
            [
                TextContribution(person=person_record, text=authored, role="author"),
                TextContribution(person=person_record, text=authored, role="author"),
                TextContribution(person=person_record, text=composed, role="composer"),
                TextContribution(person=person_record, text=translated, role="translator"),
                TextContribution(person=Person(name="Other"), text=unrelated, role="author"),
            ]
        )
        session.commit()
        person_id = str(person_record.id)
        expected = {str(authored.id), str(composed.id)}
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))

    works = entity_management.get_person_works(person_id)

    assert [work["title"] for work in works] == ["Autorwerk", "Komposition"]
    assert {work["id"] for work in works} == expected
    engine.dispose()


def test_missing_detail_stops_before_render(monkeypatch) -> None:
    monkeypatch.setattr(entity_management, "get_entity_graph", Mock(side_effect=ValueError("not found")))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "frontend" / "views" / "detail.py")
    app.query_params.update(kind="production", id=str(UUID(int=1)))
    app.run()
    assert not app.exception
    assert app.error[0].value == "Not found"
    assert not app.title


@pytest.mark.parametrize(("title", "lead"), [("Die Vorlage", "Nach „Die Vorlage“ von"), ("Heute", "Text: „Heute“ von")])
def test_production_shows_text_credits_inline(credits, title: str, lead: str) -> None:
    current, *_ = credits
    current["memberships"][0]["role_name"] = "director"
    current["text"] = {
        "title": title,
        "language": "de",
        "published_year": 1920,
        "contributions": [
            {"person": {"id": "author", "name": "Autorin"}, "role": "author"},
            {"person": {"id": "translator", "name": "Übersetzer"}, "role": "translator"},
            {"person": None, "role": "adapter"},
        ],
    }
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    assert not any(element.value == "Textgrundlage" for element in app.subheader)
    credit = next(row for row in app.caption if f">{lead} <a" in row.value)
    assert f">{lead} <a" in credit.value
    assert "Übersetzung:" in credit.value
    assert "person-autorin-author" in credit.value
    assert "person-uebersetzer-translator" in credit.value
    assert 'title="Sprache: de\n\nErschienen: 1920\n\nBearbeitung: Person nicht verknüpft"' in credit.value
    assert not credit.proto.help


def test_production_text_credit_links_to_personal_text_page(credits) -> None:
    current, *_ = credits
    current["text"] = {
        "id": "text-id",
        "title": "Heute",
        "contributions": [{"person": {"id": "author", "name": "Autorin"}, "role": "author"}],
    }
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    credit = next(row.value for row in app.caption if "text-heute-text-id" in row.value)
    assert ">Heute</a>" in credit and "von <a" in credit
    assert "Zum Text" not in credit
    assert "text-heute-text-id" in credit


def test_production_combines_text_and_cast_credits_by_task(credits) -> None:
    current, *_ = credits
    alice = current["memberships"][0]["person"]
    current["memberships"].append({"person": alice, "role_name": "Regie"})
    current["text"] = {
        "title": "Die Vorlage",
        "contributions": [
            {"person": alice, "role": "author"},
            {"person": {"id": "translator", "name": "Alex"}, "role": "translator"},
        ],
    }
    app = AppTest.from_string(PRODUCTION_SCRIPT)
    app.session_state.profile = current
    app.run()
    assert not app.exception
    cast = next(element.value for element in app.markdown if "<strong>Text</strong>" in element.value)
    assert all(f"<strong>{role}</strong>:" in cast for role in ("Text", "Regie", "Schauspiel"))
    assert cast.count("person-alex-alice") == 3
    assert "<strong>Musik</strong>:" in cast and "person-alex-bob" in cast
    credit = next(row.value for row in app.caption if "Nach „Die Vorlage“" in row.value)
    assert "person-alex-alice" not in credit
    assert "-translator" in credit


@pytest.mark.parametrize(
    ("characters", "expected"),
    [
        (("Hamlet", "Ophelia"), ("(Hamlet)", "(Ophelia)")),
        (("Spiel", "Spiel"), ()),
        (("Hamlet", None), ("(Hamlet)",)),
        (("<Hamlet>", "Ophelia & more"), ("(&lt;Hamlet&gt;)", "(Ophelia &amp; more)")),
    ],
)
def test_cast_groups_people_by_task_and_omits_shared_characters(monkeypatch, characters, expected) -> None:
    markdown = Mock()
    monkeypatch.setattr(production.st, "markdown", markdown)
    monkeypatch.setattr(production.st, "subheader", Mock())
    memberships = [
        {"person": {"id": "simon", "name": "Simon Klug"}, "role_name": "actor", "character_name": characters[0]},
        {
            "person": {"id": "annabel", "name": "Annabel Lauter"},
            "role_name": "Schauspiel",
            "character_name": characters[1],
        },
        {"person": {"id": "simon", "name": "Simon Klug"}, "role_name": "Musik"},
        {"person": {"id": "annabel", "name": "Annabel Lauter"}, "role_name": "Musik"},
    ]
    production._render_cast([*memberships, memberships[0]], [])
    html = markdown.call_args.args[0]
    assert html.count("<p>") == 2
    assert html.count("<strong>Schauspiel</strong>:") == 1
    assert html.count("<strong>Musik</strong>:") == 1
    assert html.count("person-simon-klug-simon") == html.count("person-annabel-lauter-annabel") == 2
    for character in expected:
        assert html.count(character) == 1
    if not expected:
        assert "(" not in html


def test_production_graph_includes_text_contributor_names(monkeypatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        author = Person(name="Autorin")
        text = Text(title="Vorlage", contributions=[TextContribution(person=author, role="author")])
        entry = Production(name="Produktion", texts=[text])
        session.add(entry)
        session.commit()
        entry_id = str(entry.id)
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    graph = entity_management.get_entity_graph(Production, entry_id)
    assert graph["texts"][0]["contributions"][0]["person"]["name"] == "Autorin"
    engine.dispose()


def test_production_with_multiple_texts_renders_all_credits(monkeypatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        first_author, second_author = Person(name="Autor Eins"), Person(name="Autor Zwei")
        first = Text(title="Erster Text", contributions=[TextContribution(person=first_author, role="author")])
        second = Text(title="Zweiter Text", contributions=[TextContribution(person=second_author, role="author")])
        entry = Production(name="Doppelabend", texts=[first, second])
        session.add(entry)
        session.commit()
        entry_id = str(entry.id)
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    graph = entity_management.get_entity_graph(Production, entry_id)
    assert {text["title"] for text in graph["texts"]} == {"Erster Text", "Zweiter Text"}
    captions: list[str] = []
    monkeypatch.setattr(production.st, "caption", lambda text, **_: captions.append(text))
    monkeypatch.setattr(production, "render_entity_title", lambda *_, **__: None)
    monkeypatch.setattr(production, "_render_taxonomy", lambda *_: None)
    production._render_heading(graph, {}, [])
    joined = "\n".join(captions)
    assert "Erster Text" in joined and "Autor Eins" in joined
    assert "Zweiter Text" in joined and "Autor Zwei" in joined
    engine.dispose()
