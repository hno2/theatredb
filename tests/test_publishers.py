import uuid
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import Session, SQLModel, col, create_engine, select

from backend.entity_management import _serialize_entity_graph
from backend.ingestion.publishers import (
    PUBLISHERS,
    ingest_text_metadata,
    normalize_metadata,
    resolve_publisher_observations,
    save_publisher_observation,
)
from backend.ingestion.staging import staging_schema, validate_records
from backend.models import (
    EntityRedirect,
    EntitySource,
    EntityType,
    IngestionRun,
    Person,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    TextLineage,
)
from backend.reconciliation import merge_entity_fields
from backend.reconciliation_recheck import recheck_text_case
from backend.texts import add_title, resolve_staged_text, resolve_text, resolve_text_case
from backend.writes import entity_snapshot
from frontend.management.uifactory import _build_fields


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_staging_accepts_recursive_text_metadata_and_rejects_bad_nested_values() -> None:
    record = {
        "title": "Production",
        "url": "https://theatre.example/show",
        "text": {
            "title": "Play",
            "language": "de",
            "published": "2020",
            "based_on": {"title": "Novel", "authors": ["Author"], "based_on": "Older story"},
        },
    }
    validator = Draft202012Validator(staging_schema(), format_checker=FormatChecker())
    validator.validate([record])
    validated = validate_records([record])
    assert validated[0]["text"]["published_precision"] == "year"
    assert validated[0]["text"]["based_on"]["based_on"] == "Older story"
    validator.validate(validated)
    record["text"]["based_on"]["authors"] = [""]
    with pytest.raises(ValidationError):
        validate_records([record])
    assert list(validator.iter_errors([record]))


def test_publisher_error_handler_rolls_back_record_and_resets_people_cache(session) -> None:
    records = [
        {"title": "First", "url": "https://example.org/first"},
        {
            "title": "---",
            "original_title": "Rolled back original",
            "authors": ["Shared Author"],
            "url": "https://example.org/bad",
        },
        {"title": "Last", "authors": ["Shared Author"], "url": "https://example.org/last"},
    ]
    errors = Mock()
    progress = Mock()
    results = ingest_text_metadata(session, "theatertexte.de", records, progress=progress, on_error=errors)
    session.commit()
    titles = []
    for result in results:
        assert isinstance(result, Text)
        titles.append(result.title)
    assert titles == ["First", "Last"]
    assert {text.title for text in session.exec(select(Text))} == {"First", "Last"}
    assert session.exec(select(Person)).one().name == "Shared Author"
    assert session.exec(select(TextContribution)).one().text_id == results[1].id
    assert len(session.exec(select(SourceRecord)).all()) == 2
    assert session.exec(select(IngestionRun)).one().stats["observations"] == 2
    assert errors.call_count == 1
    index, error = errors.call_args.args
    assert index == 1 and str(error) == "Text title must not be empty"
    assert progress.update.call_count == 3


def test_publisher_error_handler_preserves_caller_rollback(session) -> None:
    session.add(Source(name="theatertexte.de", base_url="https://www.theatertexte.de/"))
    session.commit()
    ingest_text_metadata(
        session,
        "theatertexte.de",
        [{"title": "Play", "url": "https://example.org/play"}],
        on_error=Mock(),
    )
    session.rollback()
    assert not session.exec(select(Text)).all()
    assert not session.exec(select(SourceRecord)).all()


@pytest.mark.parametrize("publisher", PUBLISHERS)
def test_publisher_import_is_idempotent_and_preserves_url_and_ua(session, publisher) -> None:
    metadata = {
        "Titel": "Translated play",
        "Originaltitel": "Original play",
        "Originalsprache": "en",
        "Sprache": "de",
        "Autor": "Original Author",
        "Übersetzung": ["Translator"],
        "UA": "20.10.2020, Example Theatre",
        "url": PUBLISHERS[publisher] + "play",
        "external_id": "play-1",
    }
    first = ingest_text_metadata(session, publisher, [metadata])[0]
    session.flush()
    second = ingest_text_metadata(session, publisher, [metadata])[0]
    assert isinstance(first, Text)
    assert first.id == second.id
    links = session.exec(select(EntitySource)).all()
    assert len(links) == 2
    version_link = next(link for link in links if link.entity_id == first.id)
    original_link = next(link for link in links if link.entity_id != first.id)
    assert version_link.external_url == original_link.external_url == metadata["url"]
    assert version_link.external_id == "play-1"
    assert original_link.external_id is None
    observation = session.exec(select(SourceRecord)).one()
    assert observation.entity_id == first.id
    assert observation.payload["world_premiere"] == metadata["UA"]
    assert first.published is None
    session.delete(original_link)
    session.flush()
    assert ingest_text_metadata(session, publisher, [metadata])[0].id == first.id
    assert len(session.exec(select(EntitySource)).all()) == 2
    assert session.exec(select(SourceRecord)).one().entity_id == first.id


def test_publisher_history_rolls_back_with_import(session) -> None:
    ingest_text_metadata(session, "Rowohlt", [{"title": "Play", "url": "https://example.org/play"}])
    session.flush()
    assert len(session.exec(select(IngestionRun)).all()) == 1
    session.rollback()
    assert not session.exec(select(IngestionRun)).all()
    assert not session.exec(select(SourceRecord)).all()


def test_new_adapter_evidence_on_existing_publisher_record_requires_review(session) -> None:
    record = {
        "title": "Hamlet",
        "original_title": "Hamlet",
        "authors": ["Shakespeare"],
        "translators": ["Schlegel"],
        "url": "https://example.org/hamlet",
    }
    original = ingest_text_metadata(session, "theatertexte.de", [record])[0]
    assert isinstance(original, Text)
    result = ingest_text_metadata(session, "theatertexte.de", [{**record, "adapters": ["Zadek"]}])[0]
    assert isinstance(result, ReconciliationCase) and "adapters" in result.reason
    assert result.context["candidate_ids"] == [str(original.id)]
    assert not session.exec(select(TextContribution).where(TextContribution.role == "adapter")).all()
    assert len(session.exec(select(TextLineage)).all()) == 1


def test_publisher_import_reuses_article_and_spacing_title_variants(session) -> None:
    results = ingest_text_metadata(
        session,
        "Rowohlt",
        [
            {"title": title, "authors": ["Same Author"], "url": f"https://example.org/play-{index}"}
            for index, title in enumerate(("A Summernights Dream", "the summernights dream", "summernightsdream"))
        ],
    )
    assert all(isinstance(result, Text) for result in results)
    assert len({result.id for result in results}) == 1
    assert len(session.exec(select(Text)).all()) == 1


def test_publisher_import_and_replay_reuse_source_record_lookup(session) -> None:
    metadata = {"title": "Play", "url": "https://www.theatertexte.de/play"}
    statements = []

    def capture_sql(connection, cursor, statement, parameters, context, executemany) -> None:
        normalized = statement.casefold()
        if normalized.lstrip().startswith("select") and SourceRecord.__tablename__.casefold() in normalized:
            statements.append(statement)

    event.listen(session.bind, "before_cursor_execute", capture_sql)
    try:
        ingest_text_metadata(session, "theatertexte.de", [metadata])
        first_import_selects = len(statements)
        statements.clear()
        ingest_text_metadata(session, "theatertexte.de", [metadata])
        replay_selects = len(statements)
    finally:
        event.remove(session.bind, "before_cursor_execute", capture_sql)

    assert (first_import_selects, replay_selects) == (1, 1)
    observation = session.exec(select(SourceRecord)).one()
    assert observation.payload["title"] == "Play"


def test_publisher_shares_people_lookup_across_replay_and_nested_import(session) -> None:
    publisher = "theatertexte.de"
    blank = {"title": "Play", "url": "https://example.org/play"}
    existing = Person(name="Éva—Müller", type=["director"])
    session.add(existing)
    replay_target = ingest_text_metadata(session, publisher, [blank])[0]
    records = [
        {**blank, "authors": ["E\u0301VA MÜLLER"], "composers": ["New—Person"]},
        {
            "title": "New Play",
            "url": "https://example.org/new",
            "authors": ["NEW PERSON"],
            "translators": ["éva müller"],
            "based_on": {"title": "Novel", "authors": ["new person"]},
        },
    ]
    scans = []

    def capture_sql(connection, cursor, statement, parameters, context, executemany) -> None:
        if " ".join(statement.casefold().split()).endswith(" from person"):
            scans.append(statement)

    event.listen(session.bind, "before_cursor_execute", capture_sql)
    try:
        ingest_text_metadata(session, publisher, [blank])
        assert not scans
        replay, imported = ingest_text_metadata(session, publisher, records)
    finally:
        event.remove(session.bind, "before_cursor_execute", capture_sql)

    assert len(scans) == 1
    assert replay.id == replay_target.id
    created = session.exec(select(Person).where(Person.id != existing.id)).one()
    assert (created.name, created.type) == ("New—Person", ["composer"])
    assert existing.type == ["director"]
    novel = session.exec(select(Text).where(Text.title == "Novel")).one()
    credits = session.exec(select(TextContribution)).all()
    assert {(c.text_id, c.role, c.person_id) for c in credits} == {
        (replay.id, "author", existing.id),
        (replay.id, "composer", created.id),
        (imported.id, "author", created.id),
        (imported.id, "translator", existing.id),
        (novel.id, "author", created.id),
    }


@pytest.mark.parametrize("replay", [False, True])
def test_publisher_queues_ambiguous_people_without_losing_or_leaking_credits(session, replay) -> None:
    publisher = "theatertexte.de"
    original = {"title": "Original", "url": "https://example.org/original", "authors": ["Same Name"]}
    ingest_text_metadata(session, publisher, [original])
    target = {"title": "Target", "url": "https://example.org/target"}
    if replay:
        ingest_text_metadata(session, publisher, [target])
    session.add(Person(name="SAME—NAME", type=["translator"]))
    imported, unrelated = ingest_text_metadata(
        session,
        publisher,
        [
            {**target, "authors": ["Same Name"]},
            {"title": "Unrelated", "authors": ["Unique Author"], "url": "https://example.org/unrelated"},
        ],
    )
    assert isinstance(imported, Text) and isinstance(unrelated, Text)
    case = session.exec(select(ReconciliationCase)).one()
    assert case.entity_type.value == "person" and case.operation == "credit"
    assert case.context["credit_target"] == {
        "entity_type": "text",
        "entity_id": str(imported.id),
        "role": "author",
    }
    assert len(case.context["candidate_ids"]) == 2
    assert case.context["publisher_observations"][0]["url"] == target["url"]
    assert not session.exec(select(TextContribution).where(TextContribution.text_id == imported.id)).all()
    assert session.exec(select(TextContribution).where(TextContribution.text_id == unrelated.id)).one().role == "author"


def test_publisher_exact_full_author_match_is_automatic_but_partial_and_similar_matches_need_review(session) -> None:
    exact = resolve_text(session, "The long journey", ["Alice", "Bob"])
    assert isinstance(exact, Text)
    records = [
        {"title": "THE LONG JOURNEY", "authors": ["Bob", "ALICE"], "url": "https://example.org/exact"},
        {"title": "The long journey", "authors": ["Alice"], "url": "https://example.org/partial"},
        {"title": "The long journeys", "authors": ["Alice", "Bob"], "url": "https://example.org/similar"},
        {"title": "A genuinely new play", "authors": ["Alice"], "url": "https://example.org/new"},
    ]
    matched, partial, similar, created = ingest_text_metadata(session, "Rowohlt", records)
    assert isinstance(matched, Text) and matched.id == exact.id
    assert isinstance(partial, ReconciliationCase) and partial.context["candidate_ids"] == [str(exact.id)]
    assert isinstance(similar, ReconciliationCase) and similar.context["candidate_ids"] == [str(exact.id)]
    assert isinstance(created, Text) and created.id != exact.id
    assert len(session.exec(select(Text)).all()) == 2


@pytest.mark.parametrize(
    "scenario",
    ["safe", "metadata_conflict", "multiple_titles", "different_translator", "ambiguous_translator", "partial_author"],
)
def test_publisher_links_unique_existing_translation_without_creating_duplicate(session, scenario) -> None:
    source = resolve_text(session, "Original", ["Author"], genre="play")
    target = resolve_text(session, "Translation", ["Author"])
    assert isinstance(source, Text) and isinstance(target, Text)
    if scenario == "metadata_conflict":
        target.description = "Existing description"
    elif scenario == "multiple_titles":
        other = Text(title="Translation")
        session.add(other)
        session.flush()
        add_title(session, other, "Translation")
    elif scenario == "different_translator":
        other = Person(name="Other translator")
        session.add(other)
        session.flush()
        session.add(TextContribution(text_id=target.id, person_id=other.id, role="translator"))
    elif scenario == "ambiguous_translator":
        session.add_all([Person(name="Translator"), Person(name="TRANSLATOR")])
    elif scenario == "partial_author":
        other = Person(name="Coauthor")
        session.add(other)
        session.flush()
        session.add(TextContribution(text_id=target.id, person_id=other.id, role="author"))
    record = {
        "title": "Translation",
        "original_title": "Original",
        "authors": ["Author"],
        "translators": ["Translator"],
        "language": "de",
        "genre": "play",
        "description": "New description",
        "url": "https://example.org/translation",
    }
    result = ingest_text_metadata(session, "Rowohlt", [record])[0]
    if scenario != "safe":
        assert isinstance(result, ReconciliationCase) and result.status == "pending"
        assert not session.exec(select(TextLineage)).all()
        return
    assert isinstance(result, Text) and result.id == target.id
    assert len(session.exec(select(Text)).all()) == 2
    edge = session.exec(select(TextLineage)).one()
    assert (edge.source_text_id, edge.derived_text_id, edge.relation) == (source.id, target.id, "translation")
    translator = session.exec(
        select(Person)
        .join(TextContribution, col(TextContribution.person_id) == col(Person.id))
        .where(TextContribution.text_id == target.id, TextContribution.role == "translator")
    ).one()
    assert translator.name == "Translator"
    assert target.description == "New description" and target.languages == ["de"]
    assert session.exec(select(SourceRecord)).one().entity_id == target.id
    assert ingest_text_metadata(session, "Rowohlt", [record])[0].id == target.id
    assert len(session.exec(select(TextLineage)).all()) == 1


def test_existing_translation_review_can_be_rechecked_and_remains_atomic(session, monkeypatch) -> None:
    source = resolve_text(session, "Original", ["Author"], genre="play")
    target = resolve_text(session, "Translation", ["Author"])
    assert isinstance(source, Text) and isinstance(target, Text)
    record = {
        "title": "Translation",
        "original_title": "Original",
        "authors": ["Author"],
        "translators": ["Translator"],
        "language": "de",
        "url": "https://example.org/translation",
    }
    with monkeypatch.context() as patch:
        patch.setattr("backend.reconciliation_recheck.recheck_text_case", lambda *_: False)
        case = ingest_text_metadata(session, "Rowohlt", [record])[0]
    assert isinstance(case, ReconciliationCase) and case.status == "pending"
    session.flush()
    with session.begin_nested() as probe:
        assert recheck_text_case(session, case.id)
        assert session.get(Text, target.id) is not None
        assert case.status == "approved" and case.target_id == target.id
        probe.rollback()
    session.refresh(case)
    assert case.status == "pending"
    assert not session.exec(select(TextLineage)).all()
    assert not session.exec(select(SourceRecord)).all()
    assert recheck_text_case(session, case.id)
    assert case.status == "approved" and case.target_id == target.id
    assert not recheck_text_case(session, case.id)
    assert session.exec(select(TextLineage)).one().derived_text_id == target.id


def test_manual_translation_review_enriches_selected_record(session, monkeypatch) -> None:
    source = resolve_text(session, "Original", ["Author"])
    target = resolve_text(session, "Translation", ["Author"])
    assert isinstance(source, Text) and isinstance(target, Text)
    with monkeypatch.context() as patch:
        patch.setattr("backend.reconciliation_recheck.recheck_text_case", lambda *_: False)
        case = ingest_text_metadata(
            session,
            "Rowohlt",
            [
                {
                    "title": "Translation",
                    "original_title": "Original",
                    "authors": ["Author"],
                    "translators": ["Translator"],
                    "url": "https://example.org/translation",
                }
            ],
        )[0]
    assert isinstance(case, ReconciliationCase)
    result = resolve_text_case(session, case.id, target_id=target.id, actor_id="test")
    assert result.id == target.id
    assert len(session.exec(select(Text)).all()) == 2
    assert session.exec(select(TextLineage)).one().derived_text_id == target.id


def test_translation_automerge_refreshes_person_lookup_for_later_records(session) -> None:
    for title in ("One", "Two"):
        assert isinstance(resolve_text(session, f"Original {title}", ["Author"]), Text)
        assert isinstance(resolve_text(session, f"Translation {title}", ["Author"]), Text)
    records = [
        {
            "title": f"Translation {title}",
            "original_title": f"Original {title}",
            "authors": ["Author"],
            "translators": ["Translator"],
            "url": f"https://example.org/{title}",
        }
        for title in ("One", "Two")
    ]
    results = ingest_text_metadata(session, "Rowohlt", records)
    assert all(isinstance(result, Text) for result in results)
    assert len(session.exec(select(Person).where(Person.name == "Translator")).all()) == 1
    assert len(session.exec(select(Text)).all()) == 4
    assert len(session.exec(select(TextLineage)).all()) == 2


def test_repeated_translation_observation_in_batch_returns_same_text(session) -> None:
    source = resolve_text(session, "Original", ["Author"])
    target = resolve_text(session, "Translation", ["Author"])
    assert isinstance(source, Text) and isinstance(target, Text)
    record = {
        "title": "Translation",
        "original_title": "Original",
        "authors": ["Author"],
        "translators": ["Translator"],
        "url": "https://example.org/translation",
    }
    results = ingest_text_metadata(session, "Rowohlt", [record, record])
    assert all(isinstance(result, Text) and result.id == target.id for result in results)
    assert len(session.exec(select(SourceRecord)).all()) == 1
    assert len(session.exec(select(TextLineage)).all()) == 1


def test_competing_translations_in_same_batch_stay_open(session) -> None:
    source = resolve_text(session, "Original", ["Author"])
    target = resolve_text(session, "Translation", ["Author"])
    assert isinstance(source, Text) and isinstance(target, Text)
    records = [
        {
            "title": "Translation",
            "original_title": "Original",
            "authors": ["Author"],
            "translators": [translator],
            "url": f"https://example.org/{translator}",
        }
        for translator in ("First", "Second")
    ]
    results = ingest_text_metadata(session, "Rowohlt", records)
    assert all(isinstance(result, ReconciliationCase) and result.status == "pending" for result in results)
    assert not session.exec(select(TextLineage)).all()
    assert not session.exec(select(SourceRecord)).all()
    assert len(session.exec(select(Text)).all()) == 2


def test_competing_translation_with_redirected_candidate_stays_open(session) -> None:
    source = resolve_text(session, "Original", ["Author"])
    target = resolve_text(session, "Translation", ["Author"])
    assert isinstance(source, Text) and isinstance(target, Text)
    old_id = uuid.uuid4()
    session.add(EntityRedirect(entity_type=EntityType.TEXT, old_id=old_id, target_id=target.id))
    session.add(
        ReconciliationCase(
            key="competing-translation",
            entity_type=EntityType.TEXT,
            operation="link_text",
            reason="Another proposed translation",
            incoming={"title": "Alternative title", "authors": ["Author"], "translators": ["Other"]},
            context={"candidate_ids": [str(old_id)]},
        )
    )
    result = ingest_text_metadata(
        session,
        "Rowohlt",
        [
            {
                "title": "Translation",
                "original_title": "Original",
                "authors": ["Author"],
                "translators": ["Translator"],
                "url": "https://example.org/translation",
            }
        ],
    )[0]
    assert isinstance(result, ReconciliationCase) and result.status == "pending"
    assert not session.exec(select(TextLineage)).all()


@pytest.mark.parametrize("title", ["Hamllet", "Damlet"])
def test_publisher_single_word_typo_with_same_author_needs_review(session, title) -> None:
    original = resolve_text(session, "Hamlet", ["Shakespeare"])
    assert isinstance(original, Text)
    case = ingest_text_metadata(
        session, "Rowohlt", [{"title": title, "authors": ["SHAKESPEARE"], "url": "https://example.org/typo"}]
    )[0]
    assert isinstance(case, ReconciliationCase)
    assert case.context["candidate_ids"] == [str(original.id)]
    assert len(session.exec(select(Text)).all()) == 1


def test_publisher_validates_entire_batch_before_writing(session) -> None:
    with pytest.raises(ValidationError):
        ingest_text_metadata(
            session,
            "VdA",
            [
                {"title": "Valid", "url": "https://example.org/play"},
                {"title": "Invalid", "url": "javascript:alert(1)"},
            ],
        )
    assert not session.exec(select(Source)).all()
    assert not session.exec(select(Text)).all()
    with pytest.raises(ValueError, match="Unknown publisher"):
        ingest_text_metadata(session, "Unknown", [])


def test_publisher_ambiguity_retains_observation_without_attaching_source(session) -> None:
    for _ in range(2):
        add_title(session, Text(title="Shared title"), "Shared title")
    metadata = {"title": "Shared title", "url": "https://www.theatertexte.de/shared"}
    case = ingest_text_metadata(session, "theatertexte.de", [metadata])[0]
    repeated = ingest_text_metadata(session, "theatertexte.de", [metadata])[0]
    assert isinstance(case, ReconciliationCase)
    assert repeated.id == case.id
    assert case.source_id is not None
    assert len(case.context["publisher_observations"]) == 1
    assert case.context["publisher_observations"][0]["url"] == metadata["url"]
    assert not session.exec(select(EntitySource)).all()


def test_approved_publisher_observation_saves_sources_and_replays_identity(session) -> None:
    texts = [Text(title="Shared title"), Text(title="Shared title")]
    for text in texts:
        add_title(session, text, text.title)
    metadata = {"title": "Shared title", "url": "https://www.theatertexte.de/shared", "external_id": "shared"}
    case = ingest_text_metadata(session, "theatertexte.de", [metadata])[0]
    assert isinstance(case, ReconciliationCase)
    resolve_text_case(session, case.id, target_id=texts[1].id, actor_id="test")
    assert session.exec(select(EntitySource)).one().entity_id == texts[1].id
    assert session.exec(select(SourceRecord)).one().entity_id == texts[1].id
    replay = ingest_text_metadata(session, "theatertexte.de", [metadata])[0]
    assert replay.id == texts[1].id
    assert len(session.exec(select(Text)).all()) == 2


@pytest.mark.parametrize("changes", [{"title": "New title"}, {"authors": ["New author"]}])
def test_publisher_identity_changed_metadata_queues_review_without_duplicate(session, changes) -> None:
    metadata = {
        "title": "Original title",
        "authors": ["Original author"],
        "url": "https://www.theatertexte.de/original",
        "external_id": "stable-id",
    }
    original = ingest_text_metadata(session, "theatertexte.de", [metadata])[0]
    assert isinstance(original, Text)
    incoming = {**metadata, **changes, "url": "https://www.theatertexte.de/new"}
    case = ingest_text_metadata(session, "theatertexte.de", [incoming])[0]
    assert isinstance(case, ReconciliationCase)
    assert case.status == "pending"
    assert case.context["candidate_ids"] == [str(original.id)]
    assert len(session.exec(select(Text)).all()) == 1
    assert original.title == "Original title"
    assert session.exec(select(SourceRecord)).one().payload["title"] == "Original title"
    resolve_publisher_observations(session, original, case.context["publisher_observations"])
    case.status, case.target_id = "approved", original.id
    session.add(case)
    session.flush()
    assert ingest_text_metadata(session, "theatertexte.de", [incoming])[0].id == original.id
    assert len(session.exec(select(Text)).all()) == 1
    assert original.title == "Original title"


def test_publisher_replay_url_identity_can_fill_blanks_without_overwriting(session) -> None:
    metadata = {"title": "Play", "url": "https://www.theatertexte.de/play"}
    text = ingest_text_metadata(session, "theatertexte.de", [metadata])[0]
    assert isinstance(text, Text)
    replay = ingest_text_metadata(
        session, "theatertexte.de", [{**metadata, "external_id": "new-id", "genre": "play", "language": "de"}]
    )[0]
    assert replay.id == text.id
    assert text.genre == "play"
    assert text.languages == ["de"]
    assert len(session.exec(select(Text)).all()) == 1
    source_record = session.exec(select(SourceRecord)).one()
    other = Text(title="Other")
    add_title(session, other, other.title)
    with pytest.raises(ValueError, match="already links another text"):
        save_publisher_observation(session, other, {"source_id": str(source_record.source_id), **metadata})


def test_publisher_metadata_rejects_conflicting_aliases() -> None:
    with pytest.raises(ValueError, match="Conflicting metadata"):
        normalize_metadata({"title": "One", "Titel": "Two", "url": "https://www.theatertexte.de/play"})


def test_staged_and_publisher_metadata_round_trip_with_three_letter_languages(session) -> None:
    staged_record = {
        "title": "Translation",
        "url": "https://theatre.example/translation",
        "text": {
            "title": "Translation",
            "original_title": "Original",
            "language": "de",
            "languages": ["de", "gsw"],
            "original_language": "grc",
            "original_languages": ["grc", "nds"],
            "duration_minutes": 95,
            "duration_note": "90\u2013100 minutes, incl. pause",
            "scenery_note": "Two rooms",
            "instrumentation": "Violin and continuo",
            "work_note": "Based on a surviving fragment",
            "publication_note": "First published in 1890",
            "rights_note": "Contact publisher",
            "publisher_catalogue_number": "K-42 / edition B",
            "additional_note": "Sidebar detail",
        },
    }
    Draft202012Validator(staging_schema(), format_checker=FormatChecker()).validate([staged_record])
    staged = validate_records([staged_record])[0]["text"]
    assert staged["language"] == "de" and staged["languages"] == ["de", "gsw"]
    assert staged["original_language"] == "grc" and staged["original_languages"] == ["grc", "nds"]

    publisher_record = {
        **staged,
        "url": "https://www.theatertexte.de/translation",
        "authors": ["Author"],
        "translators": ["Translator"],
    }
    first = ingest_text_metadata(session, "Rowohlt", [publisher_record])[0]
    assert isinstance(first, Text)
    root = session.exec(select(Text).where(Text.title == "Original")).one()
    assert root.languages == ["grc", "nds"]
    assert first.languages == ["de", "gsw"]
    assert first.duration_minutes == 95
    assert first.duration_note == "90\u2013100 minutes, incl. pause"
    assert first.scenery_note == "Two rooms"
    assert first.instrumentation == "Violin and continuo"
    assert first.work_note == "Based on a surviving fragment"
    assert first.publication_note == "First published in 1890"
    assert first.rights_note == "Contact publisher"
    assert first.publisher_catalogue_number == "K-42 / edition B"
    assert first.additional_note == "Sidebar detail"
    expected_metadata = {
        field: staged[field]
        for field in (
            "duration_minutes",
            "duration_note",
            "scenery_note",
            "instrumentation",
            "work_note",
            "publication_note",
            "rights_note",
            "publisher_catalogue_number",
            "additional_note",
        )
    }
    for snapshot in (entity_snapshot(first), _serialize_entity_graph(first, max_depth=0)):
        assert {field: snapshot[field] for field in expected_metadata} == expected_metadata
    replay = ingest_text_metadata(session, "Rowohlt", [publisher_record])[0]
    assert isinstance(replay, Text) and replay.id == first.id
    stored = session.exec(select(SourceRecord)).one()
    assert stored.payload["publisher_catalogue_number"] == "K-42 / edition B"
    merged, fields = merge_entity_fields(
        EntityType.TEXT,
        [
            {"record": entity_snapshot(Text(title="Merge", languages=["grc"], duration_note="90\u2013100 minutes"))},
            {"record": entity_snapshot(Text(title="Merge", languages=["nds"], duration_note="About 95 minutes"))},
        ],
    )
    assert merged["languages"] == ["grc", "nds"]
    duration = next(field for field in fields if field["field"] == "duration_note")
    assert duration["conflict"]


def test_reviewed_staged_text_keeps_new_metadata(session) -> None:
    candidates = [Text(title="Review work"), Text(title="Review work")]
    session.add_all(candidates)
    session.flush()
    metadata = {
        "title": "Review work",
        "languages": ["gsw", "de"],
        "duration_minutes": 75,
        "duration_note": "About 75 minutes",
        "additional_note": "Retain this note",
    }
    case = resolve_staged_text(session, metadata)
    assert isinstance(case, ReconciliationCase)
    assert case.incoming["languages"] == ["gsw", "de"]
    result = resolve_text_case(session, case.id, target_id=candidates[0].id, actor_id="test")
    assert result.languages == ["gsw", "de"]
    assert result.duration_minutes == 75
    assert result.duration_note == "About 75 minutes"
    assert result.additional_note == "Retain this note"


def test_missing_translation_language_is_not_inferred_as_german(session) -> None:
    result = ingest_text_metadata(
        session,
        "Rowohlt",
        [
            {
                "title": "Unknown-language translation",
                "original_title": "Original",
                "authors": ["Author"],
                "translators": ["Translator"],
                "url": "https://www.rowohlt-theaterverlag.de/translation",
            }
        ],
    )[0]
    assert isinstance(result, Text)
    assert result.languages == []


def test_text_admin_form_exposes_all_new_metadata_fields() -> None:
    fields = {field.name: field for field in _build_fields(Text)}
    assert {
        "duration_minutes",
        "duration_note",
        "scenery_note",
        "instrumentation",
        "work_note",
        "publication_note",
        "rights_note",
        "publisher_catalogue_number",
        "additional_note",
    } <= fields.keys()
    assert fields["duration_minutes"].kind == "int"


@pytest.mark.parametrize("duration", [-1, 1.5, True])
def test_text_duration_requires_a_nonnegative_integer(duration) -> None:
    with pytest.raises(ValidationError):
        Text.model_validate({"title": "Invalid duration", "duration_minutes": duration})


def test_text_metadata_notes_reject_blank_values() -> None:
    with pytest.raises(ValidationError):
        Text.model_validate({"title": "Blank note", "rights_note": "  "})
