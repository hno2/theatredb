import sqlite3
import uuid

import pytest
from alembic import command
from sqlalchemy import event, inspect
from sqlalchemy import text as sql
from sqlmodel import Session, SQLModel, create_engine, select

from backend import user_management
from backend.models import (
    LineageRelation,
    Person,
    Production,
    ReconciliationCase,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
)
from backend.reconciliation import merge_entities, preview_entity_merge
from backend.text_identity import duplicate_text_groups, text_author_ids, text_title_keys
from backend.texts import (
    CreditPeople,
    add_lineage,
    add_title,
    credit_line,
    family_roots,
    inherited_text_authors,
    resolve_staged_text,
    resolve_text,
    resolve_text_case,
    text_family_view,
    work_family,
)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_title_sync_normalization_and_languages(session):
    root = Text.model_validate({"title": "Twelfth Night", "languages": ["EN", "de", "en"]})
    session.add(root)
    session.commit()
    assert root.languages == ["en", "de"]
    title = session.exec(select(TextTitle)).one()
    assert title.normalized == "twelfth night" and title.language == "en"
    assert add_title(session, root, "TWELFTH NIGHT!").id == title.id
    root.title = "What You Will"
    session.commit()
    assert len(session.exec(select(TextTitle)).all()) == 2
    root.languages = ["english"]
    with pytest.raises(ValueError, match="two-letter"):
        session.flush()


def test_unknown_and_multilingual_languages(session):
    row = Text.model_validate({"title": "Many", "languages": ["mul"]})
    session.add(row)
    session.commit()
    assert session.exec(select(TextTitle)).one().language is None


def test_display_title_batch_sees_pending_and_previously_flushed_titles(session):
    rows = [Text(title=f"Work {i}") for i in range(10)]
    session.add_all(rows)
    session.add(TextTitle(text=rows[0], title="WORK 0!", language="EN"))
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT") and "FROM texttitle" in statement:
            statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        session.flush()
        for row in rows:
            row.title = row.title.upper() + "!"
        session.flush()
        assert len(statements) == 2  # One lookup per flush, not per text.
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    titles = session.exec(select(TextTitle)).all()
    assert len(titles) == len(rows)
    assert next(title for title in titles if title.text_id == rows[0].id).language == "en"


def test_family_excludes_based_on_and_rejects_cycles(session):
    novel, musical, english, german = [Text(title=title) for title in ("Novel", "Musical", "English", "German")]
    session.add_all([novel, musical, english, german])
    session.flush()
    add_lineage(session, novel.id, musical.id, "based_on")
    add_lineage(session, musical.id, english.id, "adaptation")
    edge = add_lineage(session, english.id, german.id, "translation")
    assert add_lineage(session, english.id, german.id, "translation").id == edge.id
    assert {row.id for row in work_family(session, german.id)} == {musical.id, english.id, german.id}
    assert [row.id for row in family_roots(session, german.id)] == [musical.id]
    with pytest.raises(ValueError, match="cycle"):
        add_lineage(session, german.id, novel.id, "based_on")


def test_inherited_text_authors_follow_versions_but_not_based_on(session):
    source, root, translation, adaptation = (
        Text(title=title) for title in ("Source", "Hamlet", "Translation", "Version")
    )
    author, earlier = Person(name="Shakespeare"), Person(name="Earlier author")
    session.add_all([source, root, translation, adaptation, author, earlier])
    session.flush()
    session.add_all(
        [
            TextContribution(text_id=root.id, person_id=author.id, role="author"),
            TextContribution(text_id=source.id, person_id=earlier.id, role="author"),
        ]
    )
    add_lineage(session, source.id, root.id, LineageRelation.BASED_ON)
    add_lineage(session, root.id, translation.id, LineageRelation.TRANSLATION)
    add_lineage(session, translation.id, adaptation.id, LineageRelation.ADAPTATION)
    assert inherited_text_authors(session, adaptation.id) == [(author.id, author.name)]


def test_family_view_loads_lineage_and_production_data(session):
    source, original, translation, child = [
        Text(title=title) for title in ("Source", "Original", "Translation", "Child")
    ]
    session.add_all([source, original, translation, child, Production(name="Stage", text=translation)])
    session.flush()
    add_lineage(session, source.id, original.id, LineageRelation.BASED_ON)
    add_lineage(session, original.id, translation.id, LineageRelation.TRANSLATION)
    add_lineage(session, translation.id, child.id, LineageRelation.BASED_ON)

    view = text_family_view(session, translation.id)

    assert view.member_ids == {original.id, translation.id}
    assert not view.is_root
    assert view.ancestors == {source.id}
    assert view.descendants == {child.id}
    assert view.labels[str(source.id)] == "Source"
    assert view.labels[str(child.id)] == "Child"
    assert view.children == {original.id: [(translation.id, LineageRelation.TRANSLATION)]}
    assert view.productions == {translation.id: ["Stage"]}


def test_orm_lineage_relationships_are_validated_before_flush(session):
    root, child = Text(title="Root"), Text(title="Child")
    edge = TextLineage(source_text=root, derived_text=child, relation="translation")
    session.add(edge)
    session.flush()
    assert edge.source_text_id == root.id and edge.derived_text_id == child.id
    edge.source_text = child
    with pytest.raises(ValueError, match="itself"):
        session.flush()


def test_lineage_batch_sees_paths_from_prior_flushes(session):
    a, b, c, d = [Text(title=title) for title in ("A", "B", "C", "D")]
    first = TextLineage(source_text=a, derived_text=b, relation="translation")
    session.add_all([first, TextLineage(source_text=c, derived_text=d, relation="adaptation")])
    session.flush()

    # Neither pending edge alone closes the cycle. Rolling back the savepoint
    # must leave earlier flushed edges visible and discard the failed changes.
    savepoint = session.begin_nested()
    session.add_all(
        [
            TextLineage(source_text=b, derived_text=c, relation="based_on"),
            TextLineage(source_text=d, derived_text=a, relation="translation"),
        ]
    )
    with pytest.raises(ValueError, match="cycle"):
        session.flush()
    savepoint.rollback()

    session.delete(first)
    session.add_all(
        [
            TextLineage(source_text=b, derived_text=c, relation="based_on"),
            TextLineage(source_text=d, derived_text=a, relation="translation"),
        ]
    )
    session.flush()
    assert len(session.exec(select(TextLineage)).all()) == 3


def test_lineage_batch_does_not_keep_rolled_back_edges(session):
    first, second = Text(title="First"), Text(title="Second")
    session.add_all([first, second])
    session.flush()
    savepoint = session.begin_nested()
    session.add(TextLineage(source_text=first, derived_text=second, relation="adaptation"))
    session.flush()
    savepoint.rollback()

    session.add(TextLineage(source_text=second, derived_text=first, relation="based_on"))
    session.flush()
    assert session.exec(select(TextLineage)).one().source_text_id == second.id


def test_translation_resolver_matches_alias_and_translator_idempotently(session):
    root = resolve_text(session, "Twelfth Night", ["William Shakespeare"], language="en")
    assert isinstance(root, Text)
    add_title(session, root, "Was ihr wollt", "de")
    german = resolve_text(session, "Was ihr wollt", ["William Shakespeare"], ["Frank Günther"])
    assert isinstance(german, Text) and german.id != root.id and german.languages == ["de"]
    again = resolve_text(session, "Twelfth Night", ["William Shakespeare"], ["Frank Günther"])
    assert isinstance(again, Text) and again.id == german.id
    assert len(session.exec(select(Text)).all()) == 2
    assert session.exec(select(TextLineage)).one().relation == LineageRelation.TRANSLATION
    assert len(session.exec(select(TextContribution)).all()) == 2


def test_translation_credit_subset_needs_review(session):
    root = resolve_text(session, "Hamlet", ["Shakespeare"])
    assert isinstance(root, Text)
    version = resolve_text(session, "Hamlet", ["Shakespeare"], ["Schlegel", "Eschenburg"])
    assert isinstance(version, Text) and version.id != root.id
    result = resolve_text(session, "Hamlet", ["Shakespeare"], ["Schlegel"])
    assert isinstance(result, ReconciliationCase)
    assert result.status == "pending" and str(version.id) in result.context["candidate_ids"]


def test_authors_disambiguate_families_or_open_one_review_case(session):
    first = resolve_text(session, "Same", ["First"])
    second = resolve_text(session, "Same", ["Second"])
    assert isinstance(first, Text) and isinstance(second, Text) and first.id != second.id
    assert resolve_text(session, "Same", ["First"]).id == first.id
    case = resolve_text(session, "Same", [])
    assert isinstance(case, ReconciliationCase) and case.operation == "link_text"
    assert resolve_text(session, "Same", []).id == case.id
    production = Production(name="Show")
    session.add(production)
    session.flush()
    case.context = {**case.context, "production_id": str(production.id)}
    resolve_text_case(session, case.id, target_id=second.id, actor_id="test")
    session.commit()
    assert production.text_id == second.id and case.status == "approved"
    assert resolve_text(session, "Same", []).id == second.id


@pytest.mark.parametrize(
    ("original", "variant"),
    [
        ("Ein Sommernachtstraum", "Sommernachtstraum"),
        ("Die Möwe", "Möwe"),
        ("Die Möwe", "Mowe"),
        ("Der Sturm", "Sturm!"),
        ("Die Lücke", "Luecke"),
        ("DIE.LÜ-CKE.;!*", "lu ecke!"),
        ("Die Äpfel", "Aepfel.*"),
        ("Das Öl", "Oel;!"),
        ("Die Straße", "Strasse!*"),
        ("Die Strasse", "Straße!"),
        ('"Der Sturm"', "Sturm!"),
        ("„Die Lücke“", "“Luecke!”"),
        ("»Die Straße«", '"Strasse!"'),
        ("«Die Straße»", "„Strasse!“"),
        ("\u201aDie Lücke\u2018", "'Luecke!*'"),
        ("\u2018Die Straße\u2019", "“STRASSE!”"),
        ("A Summernights Dream", "The summernights dream"),
        ("The Summernights Dream", "summernights dream"),
        ("Ein Sommer-Nachts Traum", "Sommernachtstraum"),
        ("An Ideal Husband", "idealhusband"),
    ],
)
def test_greedy_title_matching_reuses_author_and_preserves_titles(session, original, variant):
    first = resolve_text(session, original, ["Author"])
    again = resolve_text(session, variant, ["Author"])
    assert isinstance(first, Text) and isinstance(again, Text)
    assert again.id == first.id
    assert len(session.exec(select(Text)).all()) == 1
    assert {row.title for row in session.exec(select(TextTitle))} == {original, variant}


@pytest.mark.parametrize("authors", [[], ["Other Author"], ["Author", "Coauthor"]])
@pytest.mark.parametrize(
    ("original", "variant"), [("Ein Sommernachtstraum", "Sommernachtstraum"), ("Die Lücke", "Luecke!*")]
)
def test_greedy_title_matching_requires_complete_nonempty_author_set(session, authors, original, variant):
    first = resolve_text(session, original, ["Author"])
    other = resolve_text(session, variant, authors)
    assert isinstance(first, Text) and isinstance(other, Text)
    assert first.id != other.id


def test_greedy_title_matching_keeps_translators_distinct(session):
    original = resolve_text(session, "A Summernights Dream", ["Author"], language="en")
    first = resolve_text(session, "The Summernights Dream", ["Author"], ["First Translator"])
    second = resolve_text(session, "summernights dream", ["Author"], ["Second Translator"])
    again = resolve_text(session, "Summernights-Dream", ["Author"], ["First Translator"])
    assert all(isinstance(result, Text) for result in (original, first, second, again))
    assert len({original.id, first.id, second.id}) == 3
    assert again.id == first.id


def test_greedy_title_matching_honors_stored_author_role_aliases(session):
    first = resolve_text(session, "Ein Sommernachtstraum", ["Author"])
    credit = session.exec(select(TextContribution)).one()
    credit.role = "Autor"
    session.flush()
    again = resolve_text(session, "Sommernachtstraum", ["Author"], people=CreditPeople(session, review_nonexact=True))
    assert isinstance(again, Text) and again.id == first.id


def test_greedy_title_matching_uses_attested_title_variants(session):
    first = resolve_text(session, "Original title", ["Author"])
    assert isinstance(first, Text)
    add_title(session, first, "Ein Sommernachtstraum")
    again = resolve_text(session, "Sommer-Nachts Traum", ["Author"])
    assert isinstance(again, Text) and again.id == first.id


def test_text_identity_queries_stay_within_database_parameter_limits(session):
    texts = [Text(id=uuid.UUID(int=index), title=f"Work {index}") for index in range(1, 1003)]
    first, last = texts[0], texts[-1]
    first.title, last.title = "The Dream", "Dream"
    author, translator = Person(name="Author"), Person(name="Translator")
    session.add_all([first, last, author, translator])
    session.flush()
    session.add_all(
        [
            TextContribution(text_id=first.id, person_id=author.id, role="Autor"),
            TextContribution(text_id=last.id, person_id=author.id, role="author"),
            TextContribution(text_id=first.id, person_id=translator.id, role="translator"),
        ]
    )
    add_title(session, first, "Ein Traum")
    add_title(session, last, "Traum")
    session.flush()
    connection = session.connection().connection.driver_connection
    assert isinstance(connection, sqlite3.Connection)
    original_limit = connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
    try:
        assert duplicate_text_groups(session, texts) == [{first.id, last.id}]
        keys = text_title_keys(session, texts)
        assert len(keys) == len(texts)
        assert keys[first.id] == keys[last.id] == {"dream", "traum"}
        assert text_author_ids(session) == {first.id: {author.id}, last.id: {author.id}}
        assert text_author_ids(session, set()) == {}
        assert text_title_keys(session, []) == {}
    finally:
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, original_limit)


@pytest.mark.parametrize(
    ("title", "different"), [("Dream", "Theaterdream"), ("Life of the Dream", "Life of Dream"), ("A", "The")]
)
def test_greedy_title_matching_preserves_significant_words(session, title, different):
    first = resolve_text(session, title, ["Author"])
    second = resolve_text(session, different, ["Author"])
    assert isinstance(first, Text) and isinstance(second, Text)
    assert first.id != second.id


def test_original_metadata_and_based_on_credit_line(session):
    result = resolve_staged_text(
        session,
        {
            "title": "Die Elenden",
            "original_title": "Les Misérables",
            "original_language": "fr",
            "language": "de",
            "authors": ["Victor Hugo"],
            "translators": ["Translator"],
            "genre": "novel",
            "published": "1862",
        },
    )
    assert isinstance(result, Text)
    assert result.languages == ["de"] and result.published_precision == "year"
    roots = family_roots(session, result.id)
    assert len(roots) == 1 and roots[0].languages == ["fr"]
    musical = resolve_staged_text(
        session,
        {
            "title": "Musical",
            "genre": "musical",
            "authors": ["Boublil"],
            "composers": ["Schönberg"],
            "based_on": roots[0],
        },
    )
    assert isinstance(musical, Text)
    assert credit_line(session, musical.id) == "Musik Schönberg · Buch Boublil · nach Victor Hugo"
    english = resolve_text(session, "Musical", ["Boublil"], ["Translator"], language="en")
    assert isinstance(english, Text)
    assert (
        credit_line(session, english.id) == "Musik Schönberg · Buch Boublil · Übersetzung Translator · nach Victor Hugo"
    )


def test_credit_line_batches_ancestors_and_only_shows_contributors(session):
    root = resolve_text(session, "Work", ["Author"], language="en")
    assert isinstance(root, Text)
    translation = resolve_text(session, "Work", ["Author"], ["Translator"])
    assert isinstance(translation, Text)
    session.add(Person(name="AUTHOR"))
    session.flush()
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert credit_line(session, translation.id) == "Text Author · Übersetzung Translator"
        assert len(statements) <= 5
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_text_merge_keeps_aliases_and_coalesces_edge_notes(session, monkeypatch):
    engine = session.get_bind()
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    first, second, child = [Text(title=title) for title in ("Root", "Alias", "Child")]
    session.add_all([first, second, child])
    session.flush()
    add_lineage(session, first.id, child.id, "adaptation", "First")
    add_lineage(session, second.id, child.id, "adaptation", "Second")
    session.commit()
    ids = [first.id, second.id]
    preview = preview_entity_merge("text", ids, target_id=first.id)
    merge_entities(
        "text", ids, target_id=first.id, revision=preview["revision"], actor_id="test", choices={"title": str(first.id)}
    )
    session.expire_all()
    assert {title.title for title in session.exec(select(TextTitle).where(TextTitle.text_id == first.id))} == {
        "Root",
        "Alias",
    }
    assert session.exec(select(TextLineage)).one().notes == "First\nSecond"


def test_lineage_case_requires_pending_valid_graph(session):
    first, second = Text(title="First"), Text(title="Second")
    session.add_all([first, second])
    session.flush()
    case = ReconciliationCase(
        key="lineage:1",
        entity_type="text",
        operation="text_lineage",
        target_id=second.id,
        incoming={"source_candidate_id": str(first.id), "relation": "based_on"},
        reason="Review",
    )
    session.add(case)
    session.flush()
    resolve_text_case(session, case.id, actor_id="test")
    assert session.exec(select(TextLineage)).one().source_text_id == first.id
    with pytest.raises(ValueError, match="Pending"):
        resolve_text_case(session, case.id)


def test_ambiguous_source_review_creates_derived_text_not_source_link(session):
    sources = [Text(title="Source"), Text(title="Source")]
    session.add_all(sources)
    session.flush()
    case = resolve_text(session, "Musical", ["Book author"], based_on="Source")
    assert isinstance(case, ReconciliationCase) and case.context["pending_derived"]["title"] == "Musical"
    production = Production(name="Stage")
    session.add(production)
    session.flush()
    case.context = {**case.context, "production_id": str(production.id)}
    resolved = resolve_text_case(session, case.id, target_id=sources[1].id, actor_id="test")
    assert resolved.title == "Musical"
    assert production.text_id == resolved.id
    edge = session.exec(select(TextLineage)).one()
    assert (edge.source_text_id, edge.derived_text_id) == (sources[1].id, resolved.id)


def test_ambiguous_translator_review_selects_family_then_creates_translation(session):
    roots = [Text(title="Shared"), Text(title="Shared")]
    session.add_all(roots)
    session.flush()
    case = resolve_text(session, "Shared", ["Author"], ["Translator"])
    assert isinstance(case, ReconciliationCase)
    resolved = resolve_text_case(session, case.id, target_id=roots[1].id, actor_id="test")
    assert resolved.id not in {root.id for root in roots}
    assert family_roots(session, resolved.id)[0].id == roots[1].id
    assert credit_line(session, resolved.id) == "Text Author · Übersetzung Translator"


def test_migration_backfills_titles_languages_relations_and_source_authors(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    first, second, person = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    with engine.begin() as connection:
        config = user_management.alembic_config(connection)
        command.upgrade(config, "0003")
        connection.execute(
            sql("INSERT INTO text (id,title,language) VALUES (:id,'Original','en'),(:other,'Derived',NULL)"),
            {"id": first, "other": second},
        )
        connection.execute(sql("INSERT INTO person (id,name) VALUES (:id,'Author')"), {"id": person})
        connection.execute(
            sql(
                "INSERT INTO textlineage (id,source_text_id,derived_text_id,relation,notes) VALUES (:id,:source,:derived,'unmapped','Keep')"
            ),
            {"id": uuid.uuid4().hex, "source": first, "derived": second},
        )
        connection.execute(
            sql("INSERT INTO textcontribution (id,text_id,person_id,role) VALUES (:id,:text,:person,'source author')"),
            {"id": uuid.uuid4().hex, "text": first, "person": person},
        )
        command.upgrade(config, "0023")
        assert "language" not in {column["name"] for column in inspect(connection).get_columns("text")}
    with Session(engine) as migrated:
        assert len(migrated.exec(select(Text)).all()) == 3
        assert len(migrated.exec(select(TextTitle)).all()) == 3
        original = migrated.get(Text, uuid.UUID(first))
        assert original is not None and original.languages == ["en"]
        rows = migrated.exec(select(TextLineage)).all()
        assert all(row.relation == "based_on" for row in rows)
        assert any(row.notes == "Keep\nOriginal relation: unmapped" for row in rows)
        assert migrated.exec(select(TextContribution)).one().role == "author"
    engine.dispose()
