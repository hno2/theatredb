import datetime as dt
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine

from backend.api import app
from backend.entity_management import update_entity
from backend.models import (
    EntityRedirect,
    EntitySource,
    EntityType,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    Source,
    Text,
    TextTitle,
)


@pytest.fixture
def api_db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'api.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("backend.user_management._get_engine", lambda: engine)
    theatre = Organization(
        name="Test Theatre",
        address_locality="Berlin",
        general_verified_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        general_verified_by="internal-reviewer",
        general_verification_evidence="https://example.org",
    )
    person = Person(name="Test Director")
    text = Text(title="Test Play")
    production = Production(
        name="Test Production",
        organization_id=theatre.id,
        premiere="2020",
        performance_dates=["2026-05-01", "2026-05-02T19:30"],
    )
    source = Source(name="Public source")
    old_id = uuid4()
    ids = {
        "organizations": theatre.id,
        "people": person.id,
        "texts": text.id,
        "productions": production.id,
        "old_person": old_id,
    }
    with Session(engine) as session:
        session.add_all(
            [
                theatre,
                Organization(name="Other Theatre"),
                person,
                Person(name="Other Person"),
                text,
                Text(title="Other Text"),
                TextTitle(text_id=text.id, title="Alternative"),
                production,
                Production(name="Other Production"),
                ProductionText(production_id=production.id, text_id=text.id),
                ProductionMembership(person_id=person.id, production_id=production.id, role_name="director"),
                source,
                EntitySource(source_id=source.id, entity_type=EntityType.PRODUCTION, entity_id=production.id),
                EntityRedirect(entity_type=EntityType.PERSON, old_id=old_id, target_id=person.id),
            ]
        )
        session.commit()
    yield ids
    engine.dispose()


@pytest.fixture
def client(api_db):
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(
    ("resource", "query"),
    [("organizations", "Berlin"), ("productions", "Berlin"), ("people", "Director"), ("texts", "Alternative")],
)
def test_list_search_and_get_reuse_public_catalog(client, api_db, resource, query):
    first = client.get(f"/api/{resource}", params={"limit": 1})
    assert first.status_code == 200
    assert first.headers["cache-control"] == "public, max-age=60, stale-while-revalidate=300"
    assert first.json()["total"] == 2
    assert len(first.json()["items"]) == 1
    assert first.json()["items"][0]["id"] == str(api_db[resource])
    second = client.get(f"/api/{resource}", params={"limit": 1, "offset": 1}).json()
    assert second["total"] == 2
    assert second["items"][0]["id"] != str(api_db[resource])

    search = client.get(f"/api/{resource}", params={"q": query})
    assert search.status_code == 200
    assert search.json()["total"] == 1
    assert search.json()["items"][0]["id"] == str(api_db[resource])
    assert client.get(f"/api/{resource}", params={"q": "no match"}).json() == {"items": [], "total": 0}
    assert client.get(f"/api/{resource}", params={"offset": 2}).json() == {"items": [], "total": 2}

    detail = client.get(f"/api/{resource}/{api_db[resource]}")
    assert detail.status_code == 200
    assert detail.json()["id"] == str(api_db[resource])
    assert client.get(f"/api/{resource}/{uuid4()}").status_code == 404
    assert client.get(f"/api/{resource}/not-a-uuid").status_code == 422
    assert client.post(f"/api/{resource}", json={}).status_code == 405
    assert client.delete(f"/api/{resource}/{api_db[resource]}").status_code == 405


def test_public_landing_and_privacy_pages_are_cacheable_html(client):
    homepage = client.get("/")
    assert homepage.status_code == 200
    assert homepage.headers["content-type"].startswith("text/html")
    assert homepage.headers["cache-control"] == (
        "public, max-age=300, s-maxage=300, stale-while-revalidate=60"
    )
    assert "<h1>Abendzettel</h1>" in homepage.text
    assert 'href="/app/"' in homepage.text
    assert 'href="/datenschutz"' in homepage.text

    privacy = client.get("/datenschutz")
    assert privacy.status_code == 200
    assert privacy.headers["content-type"].startswith("text/html")
    assert privacy.headers["cache-control"] == homepage.headers["cache-control"]
    assert "<h1>Datenschutzerklärung</h1>" in privacy.text
    assert "E-Mail-Adresse" in privacy.text
    assert "ausgewählte Listen" in privacy.text
    assert "Nutzungsanalyse" in privacy.text
    for path in ("/", "/datenschutz", "/datenschutz/"):
        head = client.head(path)
        assert head.status_code == 200
        assert head.headers["cache-control"] == homepage.headers["cache-control"]
        assert not head.content


def test_details_preserve_relationships_redaction_and_merged_ids(client, api_db):
    production = client.get(f"/api/productions/{api_db['productions']}").json()
    assert production["organization"]["name"] == "Test Theatre"
    assert "general_verified_by" not in production["organization"]
    assert production["memberships"][0]["person"]["name"] == "Test Director"
    assert production["texts"][0]["title"] == "Test Play"
    assert production["performance_dates"] == ["2026-05-01", "2026-05-02T19:30"]
    assert len(production["sources"]) == 1
    assert "general_verified_by" not in client.get("/api/organizations").json()["items"][0]
    assert "general_verified_by" not in client.get("/api/productions").json()["items"][0]["organization"]
    assert client.get(f"/api/people/{api_db['old_person']}").json()["id"] == str(api_db["people"])


def test_open_repertoire_exports_use_orif_documents(client, api_db):
    organization = client.get(f"/api/organizations/{api_db['organizations']}/orif")
    assert organization.headers["content-type"] == "application/ld+json"
    assert organization.headers["cache-control"] == "public, max-age=60, stale-while-revalidate=300"
    document = organization.json()
    assert (document["version"], document["organization"]["name"]) == ("v2", "Test Theatre")
    [production] = document["productions"]
    assert (production["identifier"], production["name"]) == (str(api_db["productions"]), "Test Production")
    assert "dateModified" not in document["organization"]
    assert "dateModified" not in production
    assert production["creator"][0]["creator"][0]["name"] == "Test Director"
    assert production["isBasedOn"] == [{"@type": "CreativeWork", "name": "Test Play"}]
    assert [event["startDate"] for event in production["events"]] == ["2026-05-02T19:30:00+02:00"]
    assert client.get(f"/api/productions/{api_db['productions']}/orif").json() == document
    assert client.get(f"/api/people/{api_db['old_person']}/orif").json() == [document]
    other = client.get("/api/productions", params={"q": "Other"}).json()["items"][0]["id"]
    assert client.get(f"/api/productions/{other}/orif").status_code == 404
    for resource in ("organizations", "productions", "people"):
        missing = client.get(f"/api/{resource}/{uuid4()}/orif")
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"


def test_orif_exports_use_current_audit_timestamps_only(client, api_db):
    update_entity(
        Organization,
        entity_id=str(api_db["organizations"]),
        payload={"description": "Updated theatre"},
        actor_id="test",
    )
    update_entity(
        Production,
        entity_id=str(api_db["productions"]),
        payload={"name": "Updated Production"},
        actor_id="test",
    )
    update_entity(
        Text,
        entity_id=str(api_db["texts"]),
        payload={"description": "Updated work"},
        actor_id="test",
    )
    document = client.get(f"/api/productions/{api_db['productions']}/orif").json()
    production = document["productions"][0]
    assert document["organization"]["dateModified"].endswith("+00:00")
    assert production["dateModified"].endswith("+00:00")
    assert production["isBasedOn"][0]["dateModified"].endswith("+00:00")


def test_open_repertoire_bulk_feed_is_bounded_and_keyset_paginated(client):
    first = client.get("/api/orif/organizations", params={"limit": 1})
    assert first.status_code == 200
    assert first.headers["content-type"] == "application/json"
    first_page = first.json()
    assert len(first_page["items"]) == 1
    assert first_page["next_cursor"]
    assert "general_verified_by" not in first_page["items"][0]["organization"]

    second = client.get("/api/orif/organizations", params={"limit": 1, "after": first_page["next_cursor"]}).json()
    assert len(second["items"]) == 1
    assert second["next_cursor"] is None
    assert first_page["items"][0]["organization"]["identifier"] != second["items"][0]["organization"]["identifier"]

    empty = client.get(
        "/api/orif/organizations",
        params={"after": "ffffffff-ffff-ffff-ffff-ffffffffffff"},
    ).json()
    assert empty == {"items": [], "next_cursor": None}


def test_open_repertoire_bulk_feed_exports_current_entity_changes(client, api_db):
    update_entity(
        Production,
        entity_id=str(api_db["productions"]),
        payload={"name": "Updated Production"},
        actor_id="test",
    )

    response = client.get("/api/orif/organizations").json()
    document = next(
        item for item in response["items"] if item["organization"]["identifier"] == str(api_db["organizations"])
    )
    assert document["productions"][0]["name"] == "Updated Production"


@pytest.mark.parametrize(
    ("params", "status"),
    [({"limit": 100}, 200), ({"limit": 0}, 422), ({"limit": 101}, 422), ({"limit": "bad"}, 422), ({"offset": -1}, 422)],
)
def test_pagination_validates_bounds(client, params, status):
    assert client.get("/api/texts", params=params).status_code == status


def test_unexpected_errors_are_not_reported_as_missing_entities(client, api_db, monkeypatch):
    def broken_graph(*args: object, **kwargs: object) -> dict:
        raise ValueError("Entity redirect cycle")

    monkeypatch.setattr("backend.api.get_entity_graph", broken_graph)
    with pytest.raises(ValueError, match="Entity redirect cycle"):
        client.get(f"/api/people/{api_db['people']}")


def test_openapi_exposes_only_get_routes_and_parameter_bounds():
    with TestClient(app) as client:
        schema = client.get("/openapi.json").json()
    assert len(schema["paths"]) == 12
    assert all(set(operations) == {"get"} for operations in schema["paths"].values())
    parameters = {parameter["name"]: parameter for parameter in schema["paths"]["/api/texts"]["get"]["parameters"]}
    assert parameters["limit"]["schema"]["minimum"] == 1
    assert parameters["limit"]["schema"]["maximum"] == 100
    assert parameters["offset"]["schema"]["minimum"] == 0
    orif_parameters = {
        parameter["name"]: parameter for parameter in schema["paths"]["/api/orif/organizations"]["get"]["parameters"]
    }
    assert orif_parameters["limit"]["schema"]["maximum"] == 25
    assert client.get("/api/orif/organizations", params={"after": "not-a-uuid"}).status_code == 422
    assert schema["paths"]["/api/orif/organizations"]["get"]["responses"]["429"]["description"]
    standard = next(tag for tag in schema["tags"] if tag["name"] == "open-repertoire")
    assert standard["externalDocs"]["url"] == "https://buehnenverein.github.io/open-repertoire/"
