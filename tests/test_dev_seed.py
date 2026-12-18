import datetime as dt

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend import dev_seed, library, social, taxonomy
from backend.models import LibraryVisit, Organization, Production, ProductionText, Text, User


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        taxonomy.sync_vocabulary(session)
        session.commit()
        yield session
    engine.dispose()


def test_seed_creates_linked_catalogue_and_friends_without_overwriting_edits(session):
    dev = User(username="dev:local", display_name="Existing", handle="existing", is_admin=True)
    session.add(dev)
    session.commit()

    assert dev_seed._seed(session)
    session.commit()
    assert len(session.exec(select(Organization)).all()) == 2
    assert len(session.exec(select(Text)).all()) == 3
    assert len(session.exec(select(Production)).all()) == 4
    assert len(session.exec(select(ProductionText)).all()) == 4
    assert len(session.exec(select(LibraryVisit)).all()) == 16
    friends = social.friend_ids(session, dev.id)
    assert len(friends) == 3
    for production in session.exec(select(Production)).all():
        assert library.rating_summary(session, "production", production.id) == (3.75, 4)
        assert production.description and len(production.critics) == 2
        assert library.status(session, dev.id, "production", production.id)["review"]
    assert all(session.get(User, friend).share_with_friends for friend in friends)
    assert len([event for event in social.feed(session, dev.id) if event["kind"] == "watched"]) == 12
    today = dt.date.today()
    assert all(
        social.future_dates(production, today, today + dt.timedelta(days=60))
        for production in session.exec(select(Production)).all()
    )

    production = session.exec(select(Production).where(Production.name == "Drei Lichter")).one()
    production.name = "Edited"
    session.commit()
    assert not dev_seed._seed(session)
    session.commit()
    assert session.get(Production, production.id).name == "Edited"
    assert session.get(User, dev.id).handle == "existing"
    assert len(session.exec(select(LibraryVisit)).all()) == 16


def test_seed_refuses_partial_fixtures_and_handle_collisions(session):
    session.add(Organization(id=dev_seed._id("org:nord"), name="Existing"))
    session.commit()
    with pytest.raises(ValueError, match="Some dev fixtures"):
        dev_seed._seed(session)
    assert len(session.exec(select(Organization)).all()) == 1
    assert not session.exec(select(Production)).all()


def test_seed_refuses_existing_fixture_handle(session):
    session.add(User(username="other", handle="dev_seed_mara"))
    session.commit()
    with pytest.raises(ValueError, match="already in use"):
        dev_seed._seed(session)
    assert not session.exec(select(Organization)).all()


def test_seed_failure_rolls_back_all_fixtures(session, monkeypatch):
    def fail_visit(*args: object, **kwargs: object) -> None:
        raise ValueError("visit failed")

    monkeypatch.setattr(dev_seed.library, "add_visit", fail_visit)
    with pytest.raises(ValueError, match="visit failed"), session.begin():
        dev_seed._seed(session)
    assert not session.exec(select(Organization)).all()
    assert not session.exec(select(User)).all()


@pytest.mark.parametrize(
    ("url", "environment", "confirmation"),
    [
        ("postgresql://localhost/theaterdb_dev", "production", "theaterdb_dev"),
        ("postgresql://remote.example/theaterdb_dev", "development", "theaterdb_dev"),
        ("postgresql://localhost/theaterdb_dev?host=remote.example", "development", "theaterdb_dev"),
        ("postgresql://localhost/theaterdb_dev", "development", "wrong"),
        ("postgresql://localhost/postgres", "development", "postgres"),
        ("sqlite:///dev.db", "development", "dev.db"),
    ],
)
def test_seed_rejects_unsafe_targets_before_connecting(monkeypatch, url, environment, confirmation):
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.delenv("THEATERDB_DATABASE_URL", raising=False)
    monkeypatch.setenv("THEATERDB_ENV", environment)
    monkeypatch.setattr(dev_seed, "create_engine", lambda _: pytest.fail("Must not connect"))
    with pytest.raises(ValueError):
        dev_seed.seed_dev_database(confirmation)


def test_seed_requires_explicit_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("THEATERDB_DATABASE_URL", "postgresql://localhost/theaterdb_dev")
    monkeypatch.setenv("THEATERDB_ENV", "development")
    with pytest.raises(ValueError, match="Set DATABASE_URL"):
        dev_seed.seed_dev_database("theaterdb_dev")


def test_seed_requires_explicit_development_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/theaterdb_dev")
    monkeypatch.delenv("THEATERDB_ENV", raising=False)
    monkeypatch.setattr(dev_seed, "create_engine", lambda _: pytest.fail("Must not connect"))
    with pytest.raises(ValueError, match="THEATERDB_ENV=development"):
        dev_seed.seed_dev_database("theaterdb_dev")


def test_seed_refuses_database_url_that_differs_from_app_override(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/theaterdb_dev")
    monkeypatch.setenv("THEATERDB_DATABASE_URL", "postgresql://localhost/other")
    monkeypatch.setenv("THEATERDB_ENV", "development")
    monkeypatch.setattr(dev_seed, "create_engine", lambda _: pytest.fail("Must not connect"))
    with pytest.raises(ValueError, match="THEATERDB_DATABASE_URL overrides DATABASE_URL"):
        dev_seed.seed_dev_database("theaterdb_dev")
