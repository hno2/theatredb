import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select

from backend.ingestion.publishers import (
    PUBLISHERS,
    ingest_text_metadata,
    normalize_metadata,
    resolve_publisher_observations,
    save_publisher_observation,
)
from backend.ingestion.staging import staging_schema, validate_records
from backend.models import (
    EntitySource,
    IngestionRun,
    Person,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
)
from backend.texts import add_title, resolve_text, resolve_text_case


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
    assert len(links) == 1
    assert links[0].external_url == metadata["url"]
    assert links[0].external_id == "play-1"
    observation = session.exec(select(SourceRecord)).one()
    assert observation.payload["world_premiere"] == metadata["UA"]
    assert first.published is None


def test_publisher_history_rolls_back_with_import(session) -> None:
    ingest_text_metadata(session, "Rowohlt", [{"title": "Play", "url": "https://example.org/play"}])
    session.flush()
    assert len(session.exec(select(IngestionRun)).all()) == 1
    session.rollback()
    assert not session.exec(select(IngestionRun)).all()
    assert not session.exec(select(SourceRecord)).all()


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
