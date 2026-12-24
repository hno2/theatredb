import datetime as dt
import importlib
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from alembic import command
from alembic.config import CommandLine
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy import Engine, insert, inspect, text
from sqlalchemy.pool import NullPool
from sqlmodel import Session, col, create_engine, select

from backend import db, library, social, user_management
from backend.models import LibraryEntry, LibraryVisit, Person, Playlist, Production, Text, User
from backend.search_normalization import manual_search

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_legacy_profile_image_migration_is_safe_to_repeat() -> None:
    migration = importlib.import_module("backend.migrations.versions.0035_remove_external_profile_images")
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE "user" (image_url TEXT)'))
        connection.execute(
            text('INSERT INTO "user" VALUES (:url)'),
            [{"url": url} for url in ("https://old.example/image", "google:https://google.com/a", "upload:123")],
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()
        assert connection.execute(text('SELECT image_url FROM "user" ORDER BY rowid')).scalars().all() == [
            None,
            "google:https://google.com/a",
            "upload:123",
        ]
    engine.dispose()


def test_alembic_config_uses_pyproject_outside_project(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    config = user_management.alembic_config()
    assert Path(ScriptDirectory.from_config(config).dir) == PROJECT_ROOT / "backend" / "migrations"
    with create_engine("sqlite://", poolclass=NullPool).connect() as connection:
        assert user_management.alembic_config(connection).attributes["connection"] is connection


def test_alembic_cli_discovers_pyproject(monkeypatch) -> None:
    monkeypatch.chdir(PROJECT_ROOT)
    monkeypatch.delenv("ALEMBIC_CONFIG", raising=False)
    cli = CommandLine()
    run_cmd = Mock()
    monkeypatch.setattr(cli, "run_cmd", run_cmd)
    cli.main(["heads"])
    config = run_cmd.call_args.args[0]
    assert Path(ScriptDirectory.from_config(config).dir) == PROJECT_ROOT / "backend" / "migrations"


def test_migrate_reports_upgrade_versions(monkeypatch, capsys) -> None:
    engine = create_engine("sqlite://")
    config = user_management.alembic_config()
    scripts = ScriptDirectory.from_config(config)
    head = scripts.get_current_head()
    assert head is not None
    previous = scripts.get_revision(head).down_revision
    assert previous is not None
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        connection.exec_driver_sql("INSERT INTO alembic_version VALUES (?)", (previous,))
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    monkeypatch.setattr(user_management, "init_db", Mock())

    assert db.main(["migrate"]) == 0
    assert capsys.readouterr().out == f"Upgraded database from {previous} to {head}.\n"


def test_performance_dates_migration_round_trip_sqlite() -> None:
    with create_engine("sqlite://", poolclass=NullPool).begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0017")
        connection.execute(text("INSERT INTO production (id, name) VALUES (:id, 'Existing')"), {"id": uuid.uuid4().hex})
        command.upgrade(config, "2fbde2f2ab45")
        assert connection.execute(text("SELECT name, performance_dates FROM production")).one() == ("Existing", "[]")
        columns = {column["name"]: column for column in inspect(connection).get_columns("production")}
        assert not columns["performance_dates"]["nullable"]
        assert columns["performance_dates"]["default"] is None
        command.downgrade(config, "0017")
        assert connection.execute(text("SELECT name FROM production")).scalar_one() == "Existing"


def test_organization_name_migration_preserves_existing_organizations() -> None:
    with create_engine("sqlite://", poolclass=NullPool).begin() as connection:
        connection.execute(text("CREATE TABLE organization (id CHAR(32) PRIMARY KEY, name TEXT NOT NULL)"))
        identifier = uuid.uuid4().hex
        connection.execute(text("INSERT INTO organization VALUES (:id, 'Existing')"), {"id": identifier})
        config = user_management.alembic_config(connection)
        command.stamp(config, "0030")
        command.upgrade(config, "0031")
        assert "organizationname" in inspect(connection).get_table_names()
        connection.execute(
            text(
                "INSERT INTO organizationname (id, organization_id, name, kind) VALUES (:id, :org, 'BST', 'alternative')"
            ),
            {"id": uuid.uuid4().hex, "org": identifier},
        )
        command.downgrade(config, "0030")
        assert connection.execute(text("SELECT name FROM organization")).scalar_one() == "Existing"


@pytest.fixture
def fake_engine(monkeypatch) -> MagicMock:
    engine = MagicMock()
    engine.init_db = Mock()
    engine.dialect.name = "postgresql"
    engine.url = user_management.DATABASE_URL.set(database="theater")
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    monkeypatch.setattr(user_management, "init_db", engine.init_db)
    return engine


def test_reset_aborts_on_wrong_name(fake_engine, monkeypatch) -> None:
    monkeypatch.setattr("builtins.input", lambda _: "other")
    assert db.main(["reset"]) == 1
    fake_engine.begin.assert_not_called()
    fake_engine.init_db.assert_not_called()


@pytest.mark.parametrize(("argv", "answer"), [(["reset"], "theater"), (["reset", "--yes"], None)])
def test_reset_drops_schema_and_reinitializes(fake_engine, monkeypatch, argv, answer) -> None:
    monkeypatch.setattr("builtins.input", lambda _: answer)
    assert db.main(argv) == 0
    statements = [
        str(call.args[0]) for call in fake_engine.begin.return_value.__enter__.return_value.execute.mock_calls
    ]
    assert statements == ["DROP SCHEMA public CASCADE", "CREATE SCHEMA public"]
    fake_engine.init_db.assert_called_once()


def test_reset_refuses_non_postgres(fake_engine) -> None:
    fake_engine.dialect.name = "sqlite"
    assert db.main(["reset", "--yes"]) == 1
    fake_engine.begin.assert_not_called()


@pytest.fixture
def postgres(monkeypatch) -> Iterator[Engine]:
    if os.environ.get("THEATERDB_TEST_POSTGRES") != "1":
        pytest.skip("Set THEATERDB_TEST_POSTGRES=1 for disposable PostgreSQL migration integration")
    name = "theaterdb_migration_test_" + uuid.uuid4().hex
    url = user_management.DATABASE_URL.set(drivername="postgresql", database="postgres")
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        engine = create_engine(user_management.DATABASE_URL.set(database=name))
        monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
        try:
            yield engine
        finally:
            engine.dispose()
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _assert_at_head_without_drift(engine: Engine) -> None:
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() is not None
        assert connection.execute(text("SELECT to_regclass('procrastinate_jobs')")).scalar_one() is not None
        command.check(user_management.alembic_config(connection))


def test_dev_seed_command_on_postgres(postgres, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DATABASE_URL", postgres.url.set(drivername="postgresql").render_as_string(hide_password=False))
    monkeypatch.delenv("THEATERDB_DATABASE_URL", raising=False)
    monkeypatch.setenv("THEATERDB_ENV", "development")
    name = postgres.url.database
    assert db.main(["seed-dev", "--confirm-database", name]) == 1
    assert "not at migration head" in capsys.readouterr().err
    user_management.init_db()

    assert db.main(["seed-dev", "--confirm-database", name]) == 0
    monkeypatch.setenv("THEATERDB_DATABASE_URL", postgres.url.render_as_string(hide_password=False))
    assert db.main(["seed-dev", "--confirm-database", name]) == 0
    with Session(postgres) as session:
        dev = session.exec(select(User).where(User.username == "dev:local")).one()
        assert dev.is_admin
        assert len(social.friend_ids(session, dev.id)) == 3
        assert len([event for event in social.feed(session, dev.id) if event["kind"] == "watched"]) == 12


def test_migrations_match_models(postgres) -> None:
    user_management.init_db()
    _assert_at_head_without_drift(postgres)
    assert db.main(["status"]) == 0


def test_check_upgrade_accepts_current_revision(monkeypatch, capsys) -> None:
    engine = create_engine("sqlite://")
    scripts = ScriptDirectory.from_config(user_management.alembic_config())
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        connection.exec_driver_sql("INSERT INTO alembic_version VALUES (?)", (scripts.get_current_head(),))
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)

    assert db.main(["check-upgrade"]) == 0
    assert "can upgrade to image head" in capsys.readouterr().out


def test_check_upgrade_rejects_unknown_database_revision(monkeypatch, capsys) -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('unknown')")
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)

    assert db.main(["check-upgrade"]) == 1
    assert "Database revision unknown cannot upgrade to image head" in capsys.readouterr().err


def test_social_migration_preserves_dates_and_backfills_protected_lists(postgres) -> None:
    with postgres.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0033")
        owner_id = connection.execute(
            insert(User).values(username="oidc:migration", handle="owner").returning(col(User.id))
        ).scalar_one()
        productions = [uuid.uuid4() for _ in range(4)]
        connection.execute(
            insert(Production),
            [
                Production(id=identifier, name=name).model_dump()
                for identifier, name in zip(
                    productions, ("Rated", "Reviewed", "Previously watched", "Blank"), strict=True
                )
            ],
        )
        text_id = connection.execute(
            insert(Text).values(**Text(title="Text rating stays independent").model_dump()).returning(col(Text.id))
        ).scalar_one()
        entries = [uuid.uuid4() for _ in range(5)]
        connection.execute(
            insert(LibraryEntry),
            [
                {
                    "id": entry_id,
                    "user_id": owner_id,
                    "production_id": production_id,
                    "text_id": target_text,
                    "rating": rating,
                    "review": review,
                    "want_to_see": False,
                    "updated_at": dt.datetime(2020, 5, 1, tzinfo=dt.UTC),
                }
                for entry_id, production_id, target_text, rating, review in zip(
                    entries,
                    [*productions, None],
                    [None] * 4 + [text_id],
                    [4, None, 3, None, 5],
                    [None, "PRIVATE REVIEW", None, " ", None],
                    strict=True,
                )
            ],
        )
        connection.execute(
            insert(LibraryVisit),
            [
                {
                    "entry_id": entry_id,
                    "kind": "watched",
                    "visited_on": day,
                    "id": uuid.uuid4(),
                    "created_at": dt.datetime(2020, 5, 1, tzinfo=dt.UTC),
                }
                for entry_id, day in ((entries[2], dt.date(2020, 5, 1)), (entries[1], None))
            ],
        )
        rated_entry, blank_entry, text_entry = entries[0], entries[3], entries[4]
        custom_id = uuid.uuid4()
        for name, identifier in (("Angeschaut", custom_id), ("Angeschaut (eigene Liste)", uuid.uuid4())):
            connection.execute(
                text("INSERT INTO playlist (id, user_id, name) VALUES (:id, :owner, :name)"),
                {"id": identifier, "owner": owner_id, "name": name},
            )
        connection.execute(
            text("INSERT INTO playlistitem (id, playlist_id, entry_id, position) VALUES (:id, :playlist, :entry, 0)"),
            {"id": uuid.uuid4(), "playlist": custom_id, "entry": blank_entry},
        )
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        with Session(bind=connection) as session:
            visits = session.exec(select(LibraryVisit)).all()
            assert len(visits) == 3
            assert {visit.entry_id for visit in visits}.isdisjoint({blank_entry, text_entry})
            assert len([visit for visit in visits if visit.visited_on is None]) == 2
            [dated] = [visit for visit in visits if visit.visited_on]
            assert (dated.visited_on, dated.date_precision, dated.venue) == (
                dt.date(2020, 5, 1),
                "day",
                None,
            )
            assert all(visit.date_precision is None and visit.venue is None for visit in visits if not visit.visited_on)
            account = session.get(User, owner_id)
            assert account is not None and account.bio is None and account.image_url is None
            automatic = {row.system_kind: row for row in library.playlists(session, owner_id) if row.system_kind}
            assert set(automatic) == {"watched", "rated"} and all(row.show_on_profile for row in automatic.values())
            kept = session.get(Playlist, custom_id)
            assert kept is not None
            assert kept.name == "Angeschaut (eigene Liste 2)" and not kept.show_on_profile and not kept.system_kind
            assert session.exec(select(LibraryEntry.rated_at).where(LibraryEntry.id == rated_entry)).one() is None
            profile = social.public_profile(session, "owner")
            assert profile is not None
            public = {row["name"]: row["items"] for row in profile["lists"]}
            assert {item["title"] for item in public["Angeschaut"]} == {"Rated", "Reviewed", "Previously watched"}
            assert {item["title"] for item in public["Bewertet"]} == {"Rated", "Previously watched"}
            assert set(public) == {"Angeschaut", "Bewertet"}
        command.check(config)
        command.downgrade(config, "0033")
        assert connection.execute(text("SELECT count(*) FROM libraryvisit")).scalar_one() == 3
        assert connection.execute(
            text("SELECT visited_on FROM libraryvisit WHERE visited_on IS NOT NULL")
        ).scalar_one() == dt.date(2020, 5, 1)
        assert connection.execute(text("SELECT count(*) FROM playlist")).scalar_one() == 2
        assert connection.execute(text("SELECT playlist_id FROM playlistitem")).scalar_one() == custom_id
        command.upgrade(config, "0034")
        assert connection.execute(text("SELECT count(*) FROM libraryvisit")).scalar_one() == 3
        connection.execute(
            text('UPDATE "user" SET image_url = :url WHERE id = :id'),
            {"url": "https://example.org/old.png", "id": owner_id},
        )
        command.upgrade(config, "head")
        assert (
            connection.execute(text('SELECT image_url FROM "user" WHERE id = :id'), {"id": owner_id}).scalar_one()
            is None
        )
        command.check(config)


def test_merge_undo_timestamps_migration_preserves_utc(postgres) -> None:
    with postgres.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0032")
        connection.execute(
            text(
                "INSERT INTO mergeundo (id, entity_type, target_id, entity_ids, case_ids, before, "
                "after_revision, created_at, undone_at) VALUES "
                "(gen_random_uuid(), 'PERSON', gen_random_uuid(), '[]', '[]', '{}', 'revision', "
                "'2026-01-02 12:34:56', '2026-01-03 12:34:56'), "
                "(gen_random_uuid(), 'PERSON', gen_random_uuid(), '[]', '[]', '{}', 'revision', "
                "'2026-01-04 12:34:56', NULL)"
            )
        )
        connection.execute(text("SET LOCAL TIME ZONE 'Europe/Berlin'"))
        command.upgrade(config, "0033")
        rows = connection.execute(text("SELECT created_at, undone_at FROM mergeundo ORDER BY created_at")).all()
        assert rows == [
            (dt.datetime(2026, 1, 2, 12, 34, 56, tzinfo=dt.UTC), dt.datetime(2026, 1, 3, 12, 34, 56, tzinfo=dt.UTC)),
            (dt.datetime(2026, 1, 4, 12, 34, 56, tzinfo=dt.UTC), None),
        ]
        command.downgrade(config, "0032")
        rows = connection.execute(text("SELECT created_at, undone_at FROM mergeundo ORDER BY created_at")).all()
        assert rows == [
            (dt.datetime(2026, 1, 2, 12, 34, 56), dt.datetime(2026, 1, 3, 12, 34, 56)),
            (dt.datetime(2026, 1, 4, 12, 34, 56), None),
        ]


def test_search_migration_indexes_existing_and_updated_names(postgres) -> None:
    with postgres.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0023")
        connection.execute(text("INSERT INTO person (id, name, alt_names) VALUES (gen_random_uuid(), 'Brecht', '[]')"))
        connection.execute(
            text("""
                INSERT INTO person (id, name, alt_names)
                SELECT gen_random_uuid(), md5(i::text), '[]' FROM generate_series(1, 15000) AS i
            """)
        )
        command.upgrade(config, "0024")
        connection.execute(text("ANALYZE person"))
        connection.execute(text("SET LOCAL pg_trgm.word_similarity_threshold = 0.4"))
        plan = "\n".join(
            row[0]
            for row in connection.execute(text("EXPLAIN SELECT id FROM person WHERE search_fold(name) %> 'brcht'"))
        )
        assert "ix_person_search_name" in plan
        match, _ = manual_search(Person, col(Person.name), "Brecht")
        query = (
            select(Person.id).where(match).compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True})
        )
        manual_plan = "\n".join(row[0] for row in connection.exec_driver_sql("EXPLAIN " + str(query)))
        assert "ix_person_search_name" in manual_plan
        assert connection.execute(text("SELECT name FROM person WHERE search_fold(name) %> 'brcht'")).scalar_one() == (
            "Brecht"
        )
        connection.execute(text("UPDATE person SET name = 'Müller' WHERE name = 'Brecht'"))
        assert connection.execute(text("SELECT name FROM person WHERE search_fold(name) = 'muller'")).scalar_one() == (
            "Müller"
        )
        command.downgrade(config, "0023")
        assert connection.execute(text("SELECT to_regprocedure('search_fold(text)')")).scalar_one() is None
        command.upgrade(config, "0024")
        assert connection.execute(text("SELECT name FROM person WHERE search_fold(name) = 'muller'")).scalar_one() == (
            "Müller"
        )


def test_performance_dates_migration_preserves_existing_productions(postgres) -> None:
    with postgres.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0017")
        connection.execute(text("INSERT INTO production (id, name) VALUES (gen_random_uuid(), 'Existing')"))
        command.upgrade(config, "head")
        assert (
            connection.execute(text("SELECT performance_dates FROM production WHERE name = 'Existing'")).scalar_one()
            == []
        )
        command.downgrade(config, "0017")
        assert connection.execute(text("SELECT name FROM production")).scalar_one() == "Existing"


def test_orif_migration_rewrites_postgres_enum_payloads_and_downgrades(postgres) -> None:
    with postgres.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0011")
        connection.execute(text("INSERT INTO source (id, name) VALUES (gen_random_uuid(), 'source')"))
        for kind, payload in (
            ("ORGANIZATION", '{"city":"Wien"}'),
            ("PRODUCTION", '{"age_rating":12}'),
            ("PERSON", '{"city":"unchanged"}'),
        ):
            connection.execute(
                text(
                    "INSERT INTO reconciliationcase (id, key, entity_type, operation, status, reason, created_at, incoming) "
                    "VALUES (gen_random_uuid(), :key, CAST(:kind AS entitytype), 'import', 'open', '', now(), "
                    "CAST(:payload AS json))"
                ),
                {"key": kind, "kind": kind, "payload": payload},
            )
            connection.execute(
                text(
                    "INSERT INTO sourcerecord (id, source_id, entity_type, record_key, entity_id, payload) "
                    "SELECT gen_random_uuid(), id, CAST(:kind AS entitytype), :key, gen_random_uuid(), "
                    "json_build_object('incoming', CAST(:payload AS json)) FROM source"
                ),
                {"key": kind, "kind": kind, "payload": payload},
            )

        def payloads(query: str) -> dict:
            return dict(connection.execute(text(query)).all())

        cases = "SELECT CAST(entity_type AS text), incoming FROM reconciliationcase"
        records = "SELECT CAST(entity_type AS text), payload FROM sourcerecord"
        before_cases = payloads(cases)
        before_records = payloads(records)
        command.upgrade(config, "0012")
        assert payloads(cases) == {
            "ORGANIZATION": {"address_locality": "Wien"},
            "PRODUCTION": {"suggested_min_age": 12},
            "PERSON": {"city": "unchanged"},
        }
        assert payloads(records) == {
            "ORGANIZATION": {"incoming": {"address_locality": "Wien"}},
            "PRODUCTION": {"incoming": {"suggested_min_age": 12}},
            "PERSON": {"incoming": {"city": "unchanged"}},
        }
        command.downgrade(config, "0011")
        assert payloads(cases) == before_cases
        assert payloads(records) == before_records


def test_library_migration_keeps_passwords_and_allows_sso(postgres) -> None:
    legacy_id, sso_id = uuid.uuid4(), uuid.uuid4()
    with postgres.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0010")
        connection.execute(
            text(
                'INSERT INTO "user" (id, username, password_hash, is_active, is_admin) '
                "VALUES (:id, 'legacy', 'old-hash', true, false)"
            ),
            {"id": legacy_id},
        )
        command.upgrade(config, "head")
        connection.execute(
            text(
                'INSERT INTO "user" (id, username, password_hash, is_active, is_admin) '
                "VALUES (:id, 'oidc:issuer|subject', NULL, true, false)"
            ),
            {"id": sso_id},
        )
        assert (
            connection.execute(text('SELECT password_hash FROM "user" WHERE id = :id'), {"id": legacy_id}).scalar_one()
            == "old-hash"
        )
        assert (
            connection.execute(text('SELECT password_hash FROM "user" WHERE id = :id'), {"id": sso_id}).scalar_one()
            is None
        )


def test_baseline_upgrade_preserves_data_and_indexes_round_trip(postgres) -> None:
    with postgres.begin() as connection:
        command.upgrade(user_management.alembic_config(connection), "0001")
        connection.execute(text("INSERT INTO award (id, name) VALUES (gen_random_uuid(), 'kept')"))
        connection.execute(text("INSERT INTO organization (id, name) VALUES (gen_random_uuid(), 'kept theatre')"))
        connection.execute(text("INSERT INTO person (id, name) VALUES (gen_random_uuid(), 'kept person')"))
    user_management.init_db()
    _assert_at_head_without_drift(postgres)
    with postgres.begin() as connection:
        assert connection.execute(text("SELECT name FROM award")).scalar_one() == "kept"
        assert connection.execute(text("SELECT name, tags FROM organization")).one() == ("kept theatre", [])
        assert connection.execute(text("SELECT name, alt_names FROM person")).one() == ("kept person", [])
        config = user_management.alembic_config(connection)
        command.downgrade(config, "0001")
        command.upgrade(config, "head")
    _assert_at_head_without_drift(postgres)


def test_unversioned_schema_is_stamped_and_keeps_data(postgres) -> None:
    with postgres.begin() as connection:
        command.upgrade(user_management.alembic_config(connection), "0001")
        connection.execute(text("DROP TABLE alembic_version"))
        connection.execute(text("INSERT INTO award (id, name) VALUES (gen_random_uuid(), 'kept')"))
    user_management.init_db()
    _assert_at_head_without_drift(postgres)
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT name FROM award")).scalar_one() == "kept"


def test_reset_clears_data(postgres) -> None:
    user_management.init_db()
    with postgres.begin() as connection:
        connection.execute(text("INSERT INTO award (id, name) VALUES (gen_random_uuid(), 'gone')"))
    assert db.main(["reset", "--yes"]) == 0
    _assert_at_head_without_drift(postgres)
    with postgres.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM award")).scalar_one() == 0
