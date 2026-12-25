import json
import math
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlmodel import Session, SQLModel, create_engine
from streamlit.testing.v1 import AppTest

from backend import user_management
from backend.data_quality import apply_quality_action
from backend.models import Award, Organization, Person, Production, Source, Text
from frontend.views import overview

OVERVIEW_SCRIPT = "from frontend.views.overview import render_overview\nrender_overview()"
APP = Path(__file__).resolve().parents[1] / "frontend" / "app.py"
HomepageFixture = tuple[AppTest, list[Organization]]


def test_legal_page_is_available_from_public_navigation(homepage: HomepageFixture) -> None:
    app = AppTest.from_file(APP).run()
    assert not app.exception
    assert len(app.sidebar.get("page_link")) == 2
    app.switch_page("views/legal.py").run()
    assert not app.exception
    assert [header.value for header in app.header] == ["Impressum", "Datenschutzerklärung", "Nutzungsbedingungen"]
    assert not app.sidebar.get("link_button")
    assert len(app.main.get("link_button")) == 1


@pytest.mark.parametrize(
    ("lat", "lon", "expected"),
    [
        (0, 0, True),
        (48.2, 16.4, True),
        (-90, 180, True),
        (None, 16, False),
        (48, None, False),
        (math.nan, 16, False),
        (48, math.inf, False),
        (91, 16, False),
        (48, -181, False),
    ],
)
def test_coordinate_validation(lat: float | None, lon: float | None, expected: bool) -> None:
    assert overview.has_coordinates(lat, lon) is expected


def test_directory_preserves_missing_coordinates_and_links() -> None:
    org = Organization(name="Theater & Bühne", address_locality=" Wien ", address_country=" Österreich ")
    data = overview.organization_data(
        [
            {
                "id": str(org.id),
                "name": org.name,
                "address_locality": org.address_locality,
                "address_country": org.address_country,
                "latitude": org.latitude,
                "longitude": org.longitude,
            }
        ]
    )
    assert len(data) == 1
    row = data.iloc[0]
    assert row["city"] == "Wien"
    assert row["country"] == "Österreich"
    url = urlsplit(row["detail"])
    assert url.path == f"theater-theater-buehne-{org.id}"
    assert parse_qs(url.query) == {}


@pytest.mark.parametrize("positions", [[(0, 0)], [(48, 16), (48, 16)], [(48, 16), (52, 13)]])
def test_map_supports_single_shared_and_multiple_locations(positions: list[tuple[float, float]]) -> None:
    data = overview.organization_data(
        [
            {
                "id": str(i),
                "name": f"Theater {i}",
                "address_locality": None,
                "address_country": None,
                "latitude": lat,
                "longitude": lon,
            }
            for i, (lat, lon) in enumerate(positions)
        ]
    )
    points = data.drop(columns="detail").to_dict("records")
    app = AppTest.from_string(
        f"from frontend.views.catalog_map import theatre_map\ntheatre_map({points!r}, selectable=True)"
    ).run()
    assert not app.exception
    payload = json.loads(app.get("bidi_component")[0].proto.json)
    assert {row["id"] for row in payload["points"]} == set(data["id"])
    assert payload["selectable"] is True


def test_maps_use_maptoolkit_with_persistent_attribution() -> None:
    app = AppTest.from_string(
        "from frontend.views.catalog_map import theatre_map\n"
        "theatre_map([{'id': '1', 'name': 'Theater', 'lat': 0, 'lon': 0}])"
    ).run()
    component = app.get("bidi_component")[0].proto
    assert "https://styles.maptoolkit.org/light.json" in component.js_content
    assert "attributionControl: {compact: false}" in component.js_content
    assert "maptoolkit-attribution.png" not in component.html_content
    assert "carto" not in component.js_content.lower()
    assert "Array.isArray(point.color)" in component.js_content


def test_location_map_reuses_maptoolkit_component() -> None:
    app = AppTest.from_string(
        "from frontend.views.catalog_map import location_map\n"
        "location_map([{'name': 'Existing', 'lat': 48.2, 'lon': 16.4, 'color': '#1d5c4a'}])"
    ).run()
    component = app.get("bidi_component")[0].proto
    assert not app.exception
    assert "https://styles.maptoolkit.org/light.json" in component.js_content
    assert "carto" not in component.js_content.lower()


@pytest.fixture
def homepage(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[HomepageFixture]:
    organizations = [
        Organization(
            name="Bühne [Mitte]",
            address_locality="Berlin",
            address_country="Deutschland",
            latitude=52.5,
            longitude=13.4,
        ),
        Organization(
            name="Burgtheater", address_locality="Wien", address_country="Österreich", latitude=48.2, longitude=16.4
        ),
        Organization(name="Ohne Position", address_locality="Berlin", address_country="Deutschland"),
    ]

    engine = create_engine(f"sqlite:///{tmp_path / 'homepage.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add_all(organizations)
        session.commit()
    monkeypatch.setattr(
        overview,
        "homepage_entity_counts",
        lambda: {Production: 1234, Person: 27, Text: 0, Award: 0, Source: 0},
    )
    app = AppTest.from_string(OVERVIEW_SCRIPT)
    app.query_params["verified_only"] = "0"
    yield app, organizations
    engine.dispose()


def test_homepage_metrics_and_literal_search(homepage: HomepageFixture) -> None:
    app, _ = homepage
    app.run()
    assert not app.exception
    assert app.text_input[0].proto.live_debounce_ms == 500
    elements = list(app.main)
    assert next(index for index, item in enumerate(elements) if item.type == "text_input") < next(
        index for index, item in enumerate(elements) if item.key == "_map_verified_only"
    )
    assert app.title[0].value == "Wer spielte was, wann, wo."
    assert [(metric.label, metric.value) for metric in app.metric] == [
        ("Theater & Organisationen", "3"),
        ("Orte", "2"),
        ("Produktionen", "1.234"),
        ("Personen", "27"),
    ]
    assert len(app.dataframe[0].value) == 3
    app.text_input[0].set_value("[Mitte]").run()
    assert not app.exception
    assert list(app.dataframe[0].value["name"]) == ["Bühne [Mitte]"]
    app.text_input[0].set_value("ÖSTERREICH").run()
    assert list(app.dataframe[0].value["name"]) == ["Burgtheater"]
    app.text_input[0].set_value("Berlin").run()
    assert len(app.dataframe[0].value) == 2
    app.text_input[0].set_value("Ohne Position").run()
    assert not app.exception
    assert len(app.dataframe[0].value) == 1
    assert any("Koordinaten" in message.value for message in app.info)
    app.text_input[0].set_value("unbekannt").run()
    assert not app.exception
    assert not app.dataframe
    assert any("Keine Theater gefunden" in message.value for message in app.info)


def test_selected_marker_has_internal_detail_link(homepage: HomepageFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    app, organizations = homepage
    selected_id = str(organizations[0].id)
    chart = Mock(return_value=selected_id)
    link = Mock()
    monkeypatch.setattr(overview, "theatre_map", chart)
    monkeypatch.setattr(overview, "entity_anchor", link)
    app.run()
    assert not app.exception
    link.assert_called_once_with(
        "Theater ansehen",
        "organization",
        selected_id,
        name=organizations[0].name,
    )
    assert chart.call_args.kwargs["selectable"] is True
    link.reset_mock()
    app.text_input[0].set_value("Wien").run()
    assert not app.exception
    link.assert_not_called()


def test_empty_homepage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(overview, "homepage_organization_records", lambda *args, **kwargs: [])
    monkeypatch.setattr(overview, "homepage_organization_coverage", lambda _: (0, 0, 0, []))
    monkeypatch.setattr(
        overview,
        "homepage_entity_counts",
        lambda: dict.fromkeys((Production, Person, Text, Award, Source), 0),
    )
    app = AppTest.from_string(OVERVIEW_SCRIPT).run()
    assert not app.exception
    assert all(metric.value == "0" for metric in app.metric)
    assert not app.dataframe
    assert any("Keine geprüften Theater gefunden" in message.value for message in app.info)


def test_homepage_map_and_directory_are_unpaginated(monkeypatch, tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'overview.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    with Session(engine) as session:
        session.add_all(
            [
                Organization(name=f"Alpha {i:03}", address_locality="Berlin", latitude=52.5, longitude=13.4)
                for i in range(60)
            ]
            + [
                Organization(name="Ohne Position", address_locality="Berlin"),
                Organization(name="Zeta", address_locality="Wien [AT]", latitude=48.2, longitude=16.4),
            ]
        )
        session.commit()
    app = AppTest.from_string(OVERVIEW_SCRIPT)
    app.query_params["verified_only"] = "0"
    app.run()
    assert not app.exception
    assert not app.pagination
    names = list(app.dataframe[0].value["name"])
    assert len(names) == 62
    assert app.metric[0].value == "62"
    assert app.metric[1].value == "2"
    points = json.loads(app.get("bidi_component")[0].proto.json)["points"]
    assert {row["name"] for row in points} == set(names) - {"Ohne Position"}
    app.text_input[0].set_value("[at]").run()
    assert not app.exception
    assert list(app.dataframe[0].value["name"]) == ["Zeta"]
    points = json.loads(app.get("bidi_component")[0].proto.json)["points"]
    assert [row["name"] for row in points] == ["Zeta"]
    engine.dispose()


def test_shared_map_position_links_every_theater(homepage: HomepageFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    app, organizations = homepage
    with user_management.get_session() as session:
        theatre = session.get(Organization, organizations[1].id)
        assert theatre is not None
        theatre.latitude, theatre.longitude = organizations[0].latitude, organizations[0].longitude
        session.commit()
    monkeypatch.setattr(
        overview,
        "theatre_map",
        Mock(return_value=str(organizations[0].id)),
    )
    link = Mock()
    monkeypatch.setattr(overview, "entity_anchor", link)
    app.run()
    assert not app.exception
    assert {call.args[2] for call in link.call_args_list} == {
        str(organizations[0].id),
        str(organizations[1].id),
    }


def test_quality_filter_keeps_map_directory_and_missing_positions_consistent(
    homepage: HomepageFixture,
) -> None:
    _, organizations = homepage
    for index in (0, 2):
        apply_quality_action(organizations[index].id, "verify_general", actor_id="editor", evidence="Source")
    app = AppTest.from_file(APP).run()
    assert not app.exception
    assert app.toggle(key="_map_verified_only").value
    assert not app.sidebar.toggle
    assert app.metric[0].value == "2"
    assert set(app.dataframe[0].value["name"]) == {"Bühne [Mitte]", "Ohne Position"}
    assert list(app.dataframe[0].value.columns) == ["name", "city", "country", "detail"]
    assert not app.get("badge")
    map_component = next(
        element for element in app.get("bidi_component") if element.key and element.key.startswith("theater_map_")
    )
    points = json.loads(map_component.proto.json)["points"]
    assert [row["name"] for row in points] == ["Bühne [Mitte]"]
    app.text_input[0].set_value("Wien").run()
    assert not app.exception
    assert not app.dataframe


def test_toggles_sync_and_carry_filter_to_public_directory(homepage: HomepageFixture) -> None:
    app = AppTest.from_file(APP).run()
    assert not app.exception
    assert app.toggle(key="_map_verified_only").value
    assert not app.sidebar.toggle
    assert not app.dataframe
    app.toggle(key="_map_verified_only").set_value(False).run()
    assert not app.exception
    assert len(app.dataframe[0].value) == 3
    assert all("verified_only=0" in link for link in app.dataframe[0].value["detail"])
    app.switch_page("views/detail.py").run()
    assert not app.exception
    assert any("Burgtheater" in element.value for element in app.markdown)
    app.switch_page("views/profile.py").run()
    assert not app.toggle(key="_profile_verified_only").value
    app.toggle(key="_profile_verified_only").set_value(True).run()
    app.switch_page("views/detail.py").run()
    assert any("Keine geprüften Theater" in message.value for message in app.info)
    app.switch_page("views/overview.py").run()
    assert not app.exception
    assert app.toggle(key="_map_verified_only").value
    assert not app.dataframe
    app.switch_page("views/profile.py").run()
    assert app.toggle(key="_profile_verified_only").value
    app.toggle(key="_profile_verified_only").set_value(False).run()
    app.switch_page("views/overview.py").run()
    assert not app.toggle(key="_map_verified_only").value
