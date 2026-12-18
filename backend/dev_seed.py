"""Explicit fixtures for a disposable local development database."""

import datetime as dt
import os
import uuid

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import or_, text
from sqlalchemy.engine import make_url
from sqlmodel import Session, col, create_engine, select

from backend import library, user_management
from backend.models import (
    Friendship,
    Organization,
    Production,
    ProductionTag,
    ProductionText,
    Tag,
    TagOrigin,
    TagStatus,
    Text,
    User,
)


def _id(name: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"theaterdb:dev-seed:{name}")


def _fixtures_exist(roots: list[Organization | Text | Production | User | None], dev: User | None) -> bool:
    if all(roots) and dev:
        return True
    if any(roots):
        raise ValueError("Some dev fixtures already exist; use a fresh disposable database.")
    if dev and not dev.is_active:
        raise ValueError("The dev:local account is inactive.")
    return False


def _seed_ratings(session: Session, users: list[User], productions: list[Production]) -> None:
    reviews = (
        "Lorem ipsum dolor sit amet, consectetur adipiscing elit.",
        "Lorem ipsum dolor sit amet, sed do eiusmod tempor incididunt.",
        "Ut enim ad minim veniam, quis nostrud exercitation ullamco.",
        "Duis aute irure dolor in reprehenderit in voluptate velit esse.",
    )
    for user, rating, review in zip(users, (3, 3, 4, 5), reviews, strict=True):
        for production in productions:
            library.set_opinion(session, user.id, "production", production.id, rating, review)


def _seed(session: Session) -> bool:
    organizations = [
        Organization(id=_id("org:nord"), name="Theater am Nordplatz", address_locality="Berlin"),
        Organization(id=_id("org:fluss"), name="Bühne am Fluss", address_locality="Leipzig"),
    ]
    works = [
        Text(id=_id("text:lichter"), title="Drei Lichter", languages=["de"], genre="play"),
        Text(id=_id("text:meer"), title="Stimmen des Meeres", languages=["de"], genre="opera"),
        Text(id=_id("text:reise"), title="Die kleine Reise", languages=["de"], genre="musical"),
    ]
    today = dt.datetime.now(dt.UTC).date()
    details = [
        ("lichter", "Drei Lichter", 0, 0, "form.schauspiel"),
        ("meer", "Stimmen des Meeres", 0, 1, "form.oper"),
        ("tanz", "Tanz im Garten", 1, 0, "form.tanz"),
        ("reise", "Die kleine Reise", 1, 2, "form.musical"),
    ]
    productions = [
        Production(
            id=_id(f"production:{key}"),
            name=name,
            organization_id=organizations[org].id,
            description="Lorem ipsum dolor sit amet, consectetur adipiscing elit. Eine Geschichte für die Bühne.",
            critics=[
                "Lorem ipsum dolor sit amet, consectetur adipiscing elit.",
                "Sed do eiusmod tempor incididunt ut labore et dolore magna aliqua.",
            ],
            performance_dates=[
                (today - dt.timedelta(days=10 + index)).isoformat(),
                (today + dt.timedelta(days=7 + index * 3)).isoformat(),
            ],
        )
        for index, (key, name, org, _, _) in enumerate(details)
    ]
    friends = [
        User(
            id=_id(f"user:{name.lower()}"),
            username=f"dev:seed:{name.lower()}",
            handle=f"dev_seed_{name.lower()}",
            display_name=name,
            bio="Theater entdecken, Eindrücke sammeln und gemeinsam Vorstellungen besuchen.",
            share_with_friends=True,
        )
        for name in ("Mara", "Noah", "Alex")
    ]
    dev = session.exec(select(User).where(User.username == "dev:local")).one_or_none()
    roots = [
        *(session.get(Organization, row.id) for row in organizations),
        *(session.get(Text, row.id) for row in works),
        *(session.get(Production, row.id) for row in productions),
        *(session.get(User, row.id) for row in friends),
    ]
    if _fixtures_exist(roots, dev):
        return False
    if session.exec(
        select(User.id).where(
            or_(
                col(User.username).in_([friend.username for friend in friends]),
                col(User.handle).in_([friend.handle for friend in friends]),
            )
        )
    ).first():
        raise ValueError("A dev fixture username or handle is already in use.")
    if any(session.get(Tag, tag) is None for *_, tag in details):
        raise ValueError("Development fixtures require the synced taxonomy; run database migrations first.")
    if dev is None:
        if session.get(User, _id("user:local")):
            raise ValueError("The dev:local fixture ID is already in use.")
        dev = User(id=_id("user:local"), username="dev:local", display_name="Dev", is_admin=True)
        session.add(dev)

    session.add_all([*organizations, *works, *productions, *friends])
    session.flush()
    for production, (_, _, _, work, tag) in zip(productions, details, strict=True):
        session.add(ProductionText(production_id=production.id, text_id=works[work].id))
        session.add(
            ProductionTag(
                production_id=production.id, tag_code=tag, status=TagStatus.PUBLISHED, origin=TagOrigin.MANUAL
            )
        )
    for index, friend in enumerate(friends):
        session.add(Friendship(requester_id=dev.id, addressee_id=friend.id, accepted_at=dt.datetime.now(dt.UTC)))
        for production_index in (index, index + 1):
            library.add_visit(
                session,
                friend.id,
                "production",
                productions[production_index].id,
                "watched",
                today - dt.timedelta(days=10 + production_index),
                today=today,
            )
    _seed_ratings(session, [dev, *friends], productions)
    return True


def seed_dev_database(confirm_database: str) -> bool:
    """Seed an explicitly selected local database, or leave existing fixtures unchanged."""
    database_url = os.getenv("DATABASE_URL")
    if not database_url or os.getenv("THEATERDB_ENV") != "development":
        raise ValueError("Set DATABASE_URL and THEATERDB_ENV=development.")
    url = make_url(database_url)
    if (
        url.get_backend_name() not in {"postgres", "postgresql"}
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.query
        or not url.database
        or url.database in {"postgres", "template0", "template1"}
        or url.database != confirm_database
    ):
        raise ValueError("Use a local disposable PostgreSQL database and confirm its exact database name.")
    if url.drivername in {"postgres", "postgresql", "postgresql+psycopg2"}:
        url = url.set(drivername="postgresql+psycopg")
    override = os.getenv("THEATERDB_DATABASE_URL")
    if override:
        app_url = make_url(override)
        if app_url.drivername in {"postgres", "postgresql", "postgresql+psycopg2"}:
            app_url = app_url.set(drivername="postgresql+psycopg")
        if app_url != url:
            raise ValueError("THEATERDB_DATABASE_URL overrides DATABASE_URL; ensure both select the same database.")
    engine = create_engine(url)
    try:
        with Session(engine) as session, session.begin():
            connection = session.connection()
            connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(current_database()), hashtext('theaterdb.migrations'))")
            )
            if connection.execute(text("SELECT current_database()")).scalar_one() != confirm_database:
                raise ValueError("Connected database does not match the confirmed name.")
            current = MigrationContext.configure(connection).get_current_revision()
            head = ScriptDirectory.from_config(user_management.alembic_config(connection)).get_current_head()
            if current != head:
                raise ValueError("Database is not at migration head; migrate the disposable database first.")
            return _seed(session)
    finally:
        engine.dispose()
