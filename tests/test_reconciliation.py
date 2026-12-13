import datetime as dt
import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, event, insert, update
from sqlmodel import Session, SQLModel, col, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import library, user_management
from backend.db import main as db_main
from backend.entity_management import get_entity_graph
from backend.ingestion.publishers import ingest_text_metadata
from backend.models import (
    Award,
    AwardNomination,
    AwardResult,
    EntityRedirect,
    EntitySource,
    EntityType,
    LibraryEntry,
    LibraryVisit,
    LineageRelation,
    MergeUndo,
    Organization,
    OrganizationMembership,
    OrganizationName,
    Person,
    Playlist,
    PlaylistItem,
    Production,
    ProductionMembership,
    ProductionTag,
    ProductionText,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
    User,
)
from backend.reconciliation import (
    ENTITY_MODELS,
    add_reviewed_organization_name,
    approve_case,
    approve_case_in_session,
    approve_quick_text_merges,
    canonical_role,
    count_cases,
    decide_case,
    discover_duplicates,
    find_candidates,
    latest_merge_undo,
    list_cases,
    list_mergeable_cases,
    merge_entities,
    merge_entities_in_session,
    merge_people,
    normalize_people,
    normalize_texts,
    preview_case,
    preview_entity_merge,
    preview_people_merge,
    propose_record,
    queue_credit,
    queue_duplicate,
    quick_text_merge_cases,
    resolve_id,
    search_entities,
    search_people_for_merge,
    split_all_credit_cases,
    undo_merge,
    undo_merge_batch,
    union_values,
)
from backend.reconciliation_jobs import execute_keep_both
from backend.reconciliation_recheck import REASON, recheck_text_case
from backend.scd2 import SCD2History
from backend.taxonomy import set_production_tags, sync_vocabulary
from backend.writes import EntityWriter
from frontend.management import reconciliation as review_ui

CAPTURE = dt.datetime(2026, 6, 7, tzinfo=dt.UTC)
REVIEW_APP = Path(__file__).resolve().parents[1] / "frontend" / "management" / "reconciliation.py"


@pytest.fixture
def db(monkeypatch, tmp_path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{tmp_path / 'reconciliation.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    yield engine
    engine.dispose()


def save[*Entities](db, *entities: *Entities) -> tuple[*Entities]:
    with Session(db) as session:
        for entity in entities:
            session.add(entity)
            session.flush()
        session.commit()
        for entity in entities:
            session.refresh(entity)
    return entities


def count(db, model) -> int:
    with Session(db) as session:
        return len(session.exec(select(model)).all())


@pytest.mark.parametrize(
    "scenario",
    ["safe", "partial_author", "same_author", "metadata_conflict", "dependent", "namesake", "source_conflict"],
)
def test_recheck_text_identity_requires_unique_conflict_free_match(db, source, scenario) -> None:
    author, other_author = save(db, Person(name="Author"), Person(name="Other"))
    target, other = save(
        db,
        Text(title="Work", description="Existing" if scenario == "metadata_conflict" else None),
        Text(title="Work"),
    )
    credits = [
        TextContribution(text_id=target.id, person_id=author.id, role="author"),
        TextContribution(
            text_id=other.id,
            person_id=author.id if scenario in {"partial_author", "same_author"} else other_author.id,
            role="author",
        ),
    ]
    if scenario == "partial_author":
        credits.append(TextContribution(text_id=other.id, person_id=other_author.id, role="author"))
    save(db, *credits)
    if scenario == "namesake":
        save(db, Person(name="Author"))
    if scenario == "source_conflict":
        save(
            db,
            SourceRecord(
                source_id=source.id,
                entity_type=EntityType.TEXT,
                entity_id=other.id,
                record_key="https://example.org/work",
                external_url="https://example.org/work",
            ),
        )
    incoming = {"title": "Work", "authors": ["Author"], "translators": [], "language": "de", "genre": "other"}
    observation = {
        **incoming,
        "url": "https://example.org/work",
        "source_id": str(source.id),
        "description": "New",
        "genre_labels": ["Drama"],
    }
    context: dict[str, object] = {
        "candidate_ids": [str(target.id), str(other.id)],
        "publisher_observations": [observation],
    }
    if scenario == "dependent":
        context["pending_derived"] = {"title": "Translation"}
    case = save(
        db,
        ReconciliationCase(
            key=f"recheck:{scenario}",
            entity_type=EntityType.TEXT,
            operation="link_text",
            reason=REASON,
            source_id=source.id,
            incoming=incoming,
            context=context,
        ),
    )[0]
    with Session(db) as session:
        assert recheck_text_case(session, case.id) is (scenario == "safe")
        if scenario == "safe":
            session.rollback()
            original = session.get(ReconciliationCase, case.id)
            assert original is not None and original.status == "pending"
            assert recheck_text_case(session, case.id)
        session.commit()
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        text = session.get(Text, target.id)
        assert stored is not None and text is not None
        if scenario == "safe":
            assert stored.status == "approved" and stored.target_id == target.id
            assert text.description == "New" and text.genre_labels == ["Drama"] and text.languages == ["de"]
            assert session.exec(select(SourceRecord)).one().entity_id == target.id
            credit = session.exec(select(TextContribution).where(TextContribution.text_id == target.id)).one()
            assert credit.person_id == author.id
            assert recheck_text_case(session, case.id) is False
        else:
            assert stored.status == "pending"
            assert text.genre_labels == []
            assert count(db, SourceRecord) == (1 if scenario == "source_conflict" else 0)


def approve(
    case: ReconciliationCase,
    target: uuid.UUID | str | None = None,
    *,
    fields: list[str] | None = None,
    allow_create: bool = False,
) -> uuid.UUID:
    preview = preview_case(case.id, target_id=target)
    return approve_case(
        case.id,
        revision=preview["revision"],
        target_id=target,
        actor_id="test",
        fields=fields,
        allow_create=allow_create,
    )


@pytest.fixture
def source(db) -> Source:
    return save(db, Source(name="theatre.example"))[0]


def test_production_matching_requires_org_and_directors(db) -> None:
    org, other_org, director, wrong_director = save(
        db,
        Organization(name="Theatre"),
        Organization(name="Other Theatre"),
        Person(name="Adrian Figueroa"),
        Person(name="Someone Else"),
    )
    one, two, foreign = save(
        db,
        Production(name="Hamlet", organization_id=org.id),
        Production(name="Hamlet", organization_id=org.id),
        Production(name="Hamlet", organization_id=other_org.id),
    )
    save(
        db,
        ProductionMembership(production_id=one.id, person_id=director.id, role_name="director"),
        ProductionMembership(production_id=two.id, person_id=wrong_director.id, role_name="Regie"),
    )
    candidates = find_candidates(
        "production",
        {"name": "Hamlet", "organization_id": str(org.id)},
        context={"directors": ["Adrian Figueroa"]},
    )
    by_id = {c["id"]: c for c in candidates}
    assert str(foreign.id) not in by_id
    assert by_id[str(one.id)]["recommendation"] == "strong"
    assert "Abweichende Regie" in by_id[str(two.id)]["conflicts"]
    assert by_id[str(two.id)]["recommendation"] == "review"
    assert all(c["recommendation"] == "review" for c in find_candidates("production", {"name": "Hamlet"}))


def test_premiere_conflict_and_missing_dates(db) -> None:
    org, director = save(db, Organization(name="Theatre"), Person(name="Director"))
    prod = save(db, Production(name="Hamlet", organization_id=org.id, premiere=dt.datetime(2020, 1, 1, tzinfo=dt.UTC)))[
        0
    ]
    save(db, ProductionMembership(production_id=prod.id, person_id=director.id, role_name="Regie"))
    incoming = {"name": "Hamlet", "organization_id": str(org.id), "premiere": "2026-01-01"}
    candidate = find_candidates("production", incoming, context={"directors": ["Director"]})[0]
    assert "Abweichende Premiere" in candidate["conflicts"]
    incoming.pop("premiere")
    assert find_candidates("production", incoming, context={"directors": ["Director"]})[0]["recommendation"] == "strong"


def test_update_preserves_conflicts_empty_fields_and_unions_lists(db, source) -> None:
    person = save(db, Person(name="Person", description="Manual biography", type=["director"]))[0]
    case = propose_record(
        "person",
        {"name": "Person", "description": "New biography", "type": ["author"], "nationality": None},
        source_id=source.id,
        external_id="1",
        captured_at=CAPTURE,
    )
    approve(case, person.id)
    with Session(db) as session:
        current = session.get(Person, person.id)
        assert current is not None
        assert current.description == "Manual biography"
        assert current.type == ["director", "author"]
    assert count(db, Person) == 1
    assert count(db, SourceRecord) == 1
    assert count(db, SCD2History) == 1
    later = propose_record(
        "person",
        {"name": "Person", "description": None, "type": ["author"]},
        source_id=source.id,
        external_id="1",
        captured_at=CAPTURE + dt.timedelta(days=1),
    )
    approve(later, person.id)
    assert count(db, SCD2History) == 1


def test_explicit_overwrite_and_invalid_field_selection(db, source) -> None:
    person = save(db, Person(name="Person", description="Old"))[0]
    case = propose_record("person", {"name": "Person", "description": "New"}, source_id=source.id, external_id="1")
    with pytest.raises(ValueError, match="Selected fields"):
        approve(case, person.id, fields=["id"])
    approve(case, person.id, fields=["description"])
    assert get_entity_graph(Person, str(person.id))["description"] == "New"


def test_no_implicit_creation_and_source_cannot_be_reassigned(db, source) -> None:
    case = propose_record("person", {"name": "One"}, source_id=source.id, external_id="1")
    with pytest.raises(ValueError, match="explicit approval"):
        approve(case)
    first_id = approve(case, allow_create=True)
    other = save(db, Person(name="Other"))[0]
    next_case = propose_record(
        "person",
        {"name": "Renamed"},
        source_id=source.id,
        external_id="1",
        captured_at=CAPTURE,
    )
    assert preview_case(next_case.id)["candidates"][0]["id"] == str(first_id)
    with pytest.raises(ValueError, match="Quellidentität"):
        approve(next_case, other.id)
    with pytest.raises(ValueError, match="Quellidentität"):
        approve(next_case, allow_create=True)


def test_stale_preview_and_rejection_reopening(db, source) -> None:
    person = save(db, Person(name="Person"))[0]
    case = propose_record("person", {"name": "Person", "description": "New"}, source_id=source.id, external_id="1")
    preview = preview_case(case.id, target_id=person.id)
    with Session(db) as session:
        current = session.get(Person, person.id)
        assert current is not None
        current.description = "Other editor"
        session.add(current)
        session.commit()
    with pytest.raises(ValueError, match="Data changed"):
        approve_case(case.id, revision=preview["revision"], target_id=person.id, actor_id="test")
    decide_case(case.id, status="rejected", actor_id="test", note="Not the same person")
    assert len(list_cases(status="rejected")) == 1
    decide_case(case.id, status="pending", actor_id="test", note="Additional evidence")
    assert len(list_cases()) == 1


def test_older_source_snapshot_is_blocked(db, source) -> None:
    case = propose_record("person", {"name": "Person"}, source_id=source.id, external_id="1", captured_at=CAPTURE)
    identity = approve(case, allow_create=True)
    old = propose_record(
        "person", {"name": "Old"}, source_id=source.id, external_id="1", captured_at=CAPTURE - dt.timedelta(days=1)
    )
    with pytest.raises(ValueError, match="Quellstand"):
        approve(old, identity, fields=["name"])
    undated = propose_record("person", {"name": "Undated"}, source_id=source.id, external_id="1")
    preview = preview_case(undated.id, target_id=identity)
    assert preview["blocked"]
    assert all(str(case.id) not in detail["message"] for detail in preview["blocked_details"] for case in [undated])


def test_mergeable_production_filter_excludes_pending_dependencies(db, source) -> None:
    org_case = propose_record("organization", {"name": "New Theatre"}, source_id=source.id, external_id="organization")
    person_case = propose_record("person", {"name": "Actor"}, source_id=source.id, external_id="person")
    blocked = propose_record(
        "production",
        {"name": "Blocked"},
        source_id=source.id,
        external_id="blocked",
        context={
            "dependencies": [{"case_id": str(org_case.id), "field": "organization_id"}],
            "credits": [{"case_id": str(person_case.id), "role": "actor"}],
        },
    )
    ready = propose_record("production", {"name": "Ready"}, source_id=source.id, external_id="ready")

    preview = preview_case(blocked.id)
    assert {detail["case_id"] for detail in preview["blocked_details"]} == {
        str(org_case.id),
        str(person_case.id),
    }
    assert {detail["entity_type"] for detail in preview["blocked_details"]} == {"organization", "person"}
    assert all(detail["case_id"] not in detail["message"] for detail in preview["blocked_details"])
    assert [case["id"] for case in list_mergeable_cases(kind="production")] == [str(ready.id)]


@pytest.mark.parametrize("kind", list(ENTITY_MODELS))
def test_all_entity_kinds_merge_and_redirect(db, kind) -> None:
    model = ENTITY_MODELS[kind]
    label = "title" if kind == EntityType.TEXT else "name"
    left, right = save(db, model.model_validate({label: "Same"}), model.model_validate({label: "Same"}))
    case = queue_duplicate(kind, left.id, right.id, reason="Manual")
    assert queue_duplicate(kind, right.id, left.id, reason="Programmatic").id == case.id
    approve(case)
    with Session(db) as session:
        assert session.get(model, right.id) is None
        assert resolve_id(session, kind, right.id) == left.id
    assert count(db, model) == 1
    assert get_entity_graph(model, str(right.id))["id"] == str(left.id)


def test_production_merge_preserves_taxonomy_and_library_entries(db) -> None:
    left, right = save(db, Production(name="Same", tags=["Tanz"]), Production(name="Same"))
    with Session(db) as session:
        sync_vocabulary(session)
        set_production_tags(session, right.id, {"form.tanz"}, "editor")
        user = library.find_or_create_user(session, "reader", "Reader")
        library.set_want(session, user.id, "production", right.id, True)
        session.commit()

    approve(queue_duplicate("production", left.id, right.id, reason="Manual"))
    with Session(db) as session:
        tag = session.exec(select(ProductionTag)).one()
        entry = session.exec(select(LibraryEntry)).one()
        assert (tag.production_id, tag.origin.value) == (left.id, "manual")
        assert (entry.production_id, entry.want_to_see) == (left.id, True)


def test_person_merge_rewires_all_links_and_deduplicates_roles(db, source) -> None:
    left, right, org, text, prod, award = save(
        db,
        Person(name="Same"),
        Person(name="Same"),
        Organization(name="Theatre"),
        Text(title="Work"),
        Production(name="Staging"),
        Award(name="Award"),
    )
    save(
        db,
        ProductionMembership(production_id=prod.id, person_id=left.id, role_name="director"),
        ProductionMembership(production_id=prod.id, person_id=right.id, role_name="Regie"),
        TextContribution(text_id=text.id, person_id=right.id, role="author"),
        OrganizationMembership(organization_id=org.id, person_id=right.id, role="actor"),
        AwardNomination(
            award_id=award.id,
            person_id=right.id,
            category="Actor",
            date=dt.datetime(2026, 1, 1),
            date_precision="year",
            result=AwardResult.WON,
        ),
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=left.id, external_id="1"),
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=right.id, external_id="2"),
    )
    approve(queue_duplicate("person", left.id, right.id, reason="Same identity"))
    with Session(db) as session:
        assert session.exec(select(ProductionMembership)).one().person_id == left.id
        assert session.exec(select(TextContribution)).one().person_id == left.id
        assert session.exec(select(OrganizationMembership)).one().person_id == left.id
        assert session.exec(select(AwardNomination)).one().person_id == left.id
        mappings = session.exec(select(SourceRecord)).all()
        assert {r.external_id for r in mappings} == {"1", "2"}
        assert all(r.entity_id == left.id for r in mappings)
        assert len(session.exec(select(EntitySource)).all()) == 1
    assert find_candidates("person", {"name": "Renamed"}, source_id=source.id, context={"external_id": "2"})[0][
        "id"
    ] == str(left.id)


@pytest.mark.parametrize("merge_path", ["case", "people", "entities"])
@pytest.mark.parametrize("title", ["Helges Leben", "Das Helges-Leben"])
def test_person_merge_also_merges_matching_author_texts(db, source, merge_path, title) -> None:
    author, typo, coauthor, composer, first, second = save(
        db,
        Person(name="Sibylle Berg"),
        Person(name="Sybille Berg"),
        Person(name="Coauthor"),
        Person(name="Composer"),
        Text(id=uuid.UUID(int=1), title="helges leben"),
        Text(id=uuid.UUID(int=2), title=title, languages=["de"]),
    )
    production = save(db, Production(name="Staging"))[0]
    save(
        db,
        ProductionText(production_id=production.id, text_id=second.id),
        TextContribution(text_id=first.id, person_id=author.id, role="author"),
        TextContribution(text_id=second.id, person_id=typo.id, role="Autor"),
        TextContribution(text_id=first.id, person_id=coauthor.id, role="author"),
        TextContribution(text_id=second.id, person_id=coauthor.id, role="author"),
        TextContribution(text_id=second.id, person_id=composer.id, role="composer"),
        SourceRecord(source_id=source.id, entity_type=EntityType.TEXT, entity_id=second.id, record_key="work:2"),
    )
    ids = [author.id, typo.id]
    if merge_path == "case":
        approve(queue_duplicate("person", *ids, reason="Spelling correction"), author.id, fields=[])
    else:
        preview = preview_people_merge(ids, target_id=author.id)
        if merge_path == "people":
            merge_people(ids, target_id=author.id, revision=preview["revision"], actor_id="test")
        else:
            merge_entities(
                "person",
                ids,
                target_id=author.id,
                revision=preview["revision"],
                actor_id="test",
                choices={"name": str(author.id)},
            )
    with Session(db) as session:
        survivor = session.exec(select(Text)).one()
        assert survivor.title == title and survivor.languages == ["de"]
        assert resolve_id(session, "text", second.id) == survivor.id
        assert session.exec(
            select(ProductionText.text_id).where(ProductionText.production_id == production.id)
        ).all() == [survivor.id]
        assert session.exec(select(SourceRecord)).one().entity_id == survivor.id
        assert {(row.person_id, canonical_role(row.role)) for row in session.exec(select(TextContribution))} == {
            (author.id, "author"),
            (coauthor.id, "author"),
            (composer.id, "composer"),
        }
        case = session.exec(select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.TEXT)).one()
        assert case.status == "approved" and case.actor_id == "test"
        assert case.decision_note is not None and "automatisch" in case.decision_note
        assert session.exec(
            select(SCD2History).where(
                SCD2History.entity_name == "text",
                SCD2History.operation == "delete",
            )
        ).one().entity_id == str(second.id)
        models = {
            "person": Person,
            "text": Text,
            "texttitle": TextTitle,
            "textcontribution": TextContribution,
            "production": Production,
            "productiontext": ProductionText,
        }
        for history in session.exec(select(SCD2History).where(SCD2History.is_current)):
            row = session.get(models[history.entity_name], uuid.UUID(history.entity_id))
            assert row is not None
            assert history.snapshot == row.model_dump(mode="json")


@pytest.mark.parametrize("difference", ["coauthor", "role", "title", "metadata", "unaffected"])
def test_person_merge_keeps_nonmatching_or_conflicting_texts(db, difference, caplog) -> None:
    author, typo, other, first, second = save(
        db,
        Person(name="Author"),
        Person(name="Typo"),
        Person(name="Other"),
        Text(title="Work", genre="play"),
        Text(
            title="Different" if difference == "title" else "Work",
            genre="novel" if difference == "metadata" else "play",
        ),
    )
    save(
        db,
        TextContribution(
            text_id=first.id, person_id=other.id if difference == "unaffected" else author.id, role="author"
        ),
        TextContribution(
            text_id=second.id,
            person_id=other.id if difference == "unaffected" else typo.id,
            role="composer" if difference == "role" else "author",
        ),
    )
    if difference == "coauthor":
        save(db, TextContribution(text_id=second.id, person_id=other.id, role="author"))
    approve(queue_duplicate("person", author.id, typo.id, reason="Same identity"), author.id, fields=[])
    assert count(db, Text) == 2
    if difference == "metadata":
        assert "still have conflicting fields" in caplog.text


def test_cascaded_text_merge_failure_rolls_back_person_merge(db, source) -> None:
    author, typo, first, second, unrelated = save(
        db,
        Person(name="Author"),
        Person(name="Typo"),
        Text(id=uuid.UUID(int=1), title="Work"),
        Text(id=uuid.UUID(int=2), title="Work"),
        Text(title="Other"),
    )
    save(
        db,
        TextContribution(text_id=first.id, person_id=author.id, role="author"),
        TextContribution(text_id=second.id, person_id=typo.id, role="author"),
        EntitySource(source_id=source.id, entity_type=EntityType.TEXT, entity_id=second.id, external_id="2"),
        SourceRecord(
            source_id=source.id, entity_type=EntityType.TEXT, entity_id=unrelated.id, record_key="id:2", external_id="2"
        ),
    )
    case = queue_duplicate("person", author.id, typo.id, reason="Same identity")
    with pytest.raises(ValueError, match="third entity"):
        approve(case, author.id, fields=[])
    assert count(db, Person) == 2
    assert count(db, Text) == 3
    assert count(db, EntityRedirect) == 0
    assert count(db, SCD2History) == 0
    with Session(db) as session:
        pending = session.get(ReconciliationCase, case.id)
        assert pending is not None and pending.status == "pending"
        assert {row.person_id for row in session.exec(select(TextContribution))} == {author.id, typo.id}


def test_merge_survivor_can_be_swapped(db) -> None:
    left, right = save(db, Person(name="Left"), Person(name="Right"))
    case = queue_duplicate("person", left.id, right.id, reason="Manual")
    approve(case, right.id)
    with Session(db) as session:
        assert session.get(Person, left.id) is None
        assert resolve_id(session, "person", left.id) == right.id


def test_text_merge_rewires_productions_and_both_lineage_directions(db) -> None:
    left, right, third, parent = save(
        db, Text(title="Work"), Text(title="Work"), Text(title="Derived"), Text(title="Source")
    )
    prod = save(db, Production(name="Staging"))[0]
    save(
        db,
        ProductionText(production_id=prod.id, text_id=right.id),
        TextLineage(source_text_id=right.id, derived_text_id=third.id, relation="adaptation"),
        TextLineage(source_text_id=parent.id, derived_text_id=right.id, relation="translation"),
        TextLineage(source_text_id=left.id, derived_text_id=right.id, relation="adaptation"),
    )
    approve(queue_duplicate("text", left.id, right.id, reason="Manual"))
    with Session(db) as session:
        assert session.exec(select(ProductionText.text_id).where(ProductionText.production_id == prod.id)).all() == [
            left.id
        ]
        lineages = session.exec(select(TextLineage)).all()
        assert len(lineages) == 2
        assert all(right.id not in {r.source_text_id, r.derived_text_id} for r in lineages)


def test_merge_failure_rolls_back_everything(db, source) -> None:
    left, right, third = save(db, Person(name="Same"), Person(name="Same"), Person(name="Third"))
    save(
        db,
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=right.id, external_id="2"),
        SourceRecord(
            source_id=source.id, entity_type=EntityType.PERSON, entity_id=third.id, record_key="id:2", external_id="2"
        ),
    )
    case = queue_duplicate("person", left.id, right.id, reason="Manual")
    with pytest.raises(ValueError, match="third entity"):
        approve(case)
    assert count(db, Person) == 3
    assert count(db, EntityRedirect) == 0
    assert count(db, SCD2History) == 0
    assert list_cases()[0]["status"] == "pending"


def test_person_and_text_title_only_matches_remain_review(db) -> None:
    author, work, person = save(db, Person(name="Author"), Text(title="Hamlet"), Person(name="Namesake"))
    save(db, TextContribution(text_id=work.id, person_id=author.id, role="author"))
    assert find_candidates("person", {"name": person.name})[0]["recommendation"] == "review"
    assert find_candidates("text", {"title": "Hamlet"})[0]["recommendation"] == "review"
    assert (
        find_candidates("text", {"title": "Hamlet"}, context={"authors": ["Author"]})[0]["recommendation"] == "strong"
    )
    assert find_candidates("text", {"title": "Hamlet"}, context={"authors": ["Other"]})[0]["conflicts"]


def test_text_candidate_author_evidence_is_batched_and_keeps_conflicts(db) -> None:
    author, other, translator = save(db, Person(name="Author"), Person(name="Other"), Person(name="Translator"))
    works = save(db, *(Text(title="Hamlet") for _ in range(40)))
    save(
        db,
        *(
            TextContribution(text_id=work.id, person_id=author.id if index % 2 else other.id, role="Autor")
            for index, work in enumerate(works)
        ),
        *(TextContribution(text_id=work.id, person_id=translator.id, role="translator") for work in works),
    )
    queries = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().startswith("SELECT") and "JOIN person" in statement and "textcontribution" in statement:
            queries.append(statement)

    event.listen(db, "before_cursor_execute", capture)
    try:
        candidates = find_candidates("text", {"title": "Hamlet"}, context={"authors": ["Author"]})
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert len(candidates) == 40
    assert sum(candidate["recommendation"] == "strong" for candidate in candidates) == 20
    assert sum(candidate["conflicts"] == ["Abweichende Autoren"] for candidate in candidates) == 20
    assert len(queries) == 1


def test_search_manual_pair_with_different_names_and_discovery(db) -> None:
    left, right = save(
        db, Organization(name="Same", address_locality="Berlin"), Organization(name="Same", address_locality="Hamburg")
    )
    assert len(search_entities("organization", "Same")) == 2
    assert search_entities("organization", str(left.id))[0]["id"] == str(left.id)
    assert search_entities("organization", "%") == []
    pairs = discover_duplicates("organization", "Same")
    assert len(pairs) == 1
    assert "Abweichend: address_locality" in pairs[0]["right"]["conflicts"]
    case = queue_duplicate("organization", left.id, right.id, reason="Manual investigation")
    assert case.status == "pending"


def test_organization_discovery_and_import_candidates_consider_both_sides_names(db) -> None:
    first, second, unrelated = save(
        db, Organization(name="Modern One"), Organization(name="Modern Two"), Organization(name="Unrelated")
    )
    save(
        db,
        OrganizationName(organization_id=first.id, name="Landestheater", kind="historical"),
        OrganizationName(organization_id=second.id, name="Landestheater", kind="alternative"),
    )
    candidates = find_candidates("organization", {"name": "Landestheater"})
    assert {candidate["id"] for candidate in candidates} >= {str(first.id), str(second.id)}
    assert all(not candidate["safe_to_confirm"] for candidate in candidates)
    pairs = discover_duplicates("organization", "Modern One")
    pair = next(pair for pair in pairs if pair["right"]["id"] == str(second.id))
    assert pair["right"]["similarity"] == 1
    assert any("Weiterer Name" in evidence for evidence in pair["right"]["evidence"])
    assert all(pair["right"]["id"] != str(unrelated.id) for pair in pairs)
    assert discover_duplicates("organization", "Modern Two")[0]["right"]["id"] == str(first.id)


def test_organization_merge_comparison_displays_recorded_names(db) -> None:
    first, second = save(db, Organization(name="Modern One"), Organization(name="Modern Two"))
    save(
        db,
        OrganizationName.model_validate(
            {
                "organization_id": first.id,
                "name": "Old One",
                "kind": "historical",
                "start_date": "1747",
                "end_date": "1850",
                "evidence": "Archiv",
            }
        ),
        OrganizationName(organization_id=second.id, name="M2", kind="alternative"),
    )
    case = queue_duplicate("organization", first.id, second.id, reason="Manual")
    preview = preview_case(case.id, target_id=first.id)
    rows, _ = review_ui._comparison_rows(preview["case"], preview)
    names = next(row for row in rows if row["Feld"] == "Weitere Namen")
    assert "Old One" in names["Links"] and "ab 1747" in names["Links"] and "Archiv" in names["Links"]
    assert "M2" in names["Rechts"] and "alternativ" in names["Rechts"]
    merge_preview = preview_entity_merge("organization", [first.id, second.id], target_id=first.id)
    app = AppTest.from_string(
        "import streamlit as st\nfrom frontend.management.merge import _comparison, _labels\n"
        "_comparison(st.session_state.preview, {}, _labels(st.session_state.preview))"
    )
    app.session_state.preview = merge_preview
    app.run()
    assert not app.exception
    result = app.dataframe[0].value.set_index("Feld").loc["Weitere Namen", "Ergebnis"]
    assert isinstance(result, str)
    assert "Old One" in result and "M2" in result


def test_import_review_can_record_dated_source_name_atomically(db, source) -> None:
    target = save(db, Organization(name="Heutiges Theater"))[0]
    case = propose_record("organization", {"name": "Altes Theater"}, source_id=source.id, external_id="old")
    preview = preview_case(case.id, target_id=target.id)
    details = {"kind": "historical", "start_date": "1747", "end_date": "1850", "evidence": "Archiv"}
    with pytest.raises(ValueError, match="Hauptname"):
        approve_case(
            case.id,
            revision=preview["revision"],
            target_id=target.id,
            fields=["name"],
            actor_id="editor",
            organization_name=details,
        )
    with pytest.raises(ValueError):
        approve_case(
            case.id,
            revision=preview["revision"],
            target_id=target.id,
            fields=[],
            actor_id="editor",
            organization_name={**details, "start_date": "1900"},
        )
    with Session(db) as session:
        pending = session.get(ReconciliationCase, case.id)
        assert pending is not None
        assert pending.status == "pending"
        assert not session.exec(select(OrganizationName)).all()
    approve_case(
        case.id,
        revision=preview["revision"],
        target_id=target.id,
        fields=[],
        actor_id="editor",
        organization_name=details,
    )
    with Session(db) as session:
        name = session.exec(select(OrganizationName)).one()
        assert name.organization_id == target.id and name.name == "Altes Theater"
        assert name.start_date_precision == name.end_date_precision == "year"
        assert name.evidence == "Archiv"
        saved_target = session.get(Organization, target.id)
        saved_case = session.get(ReconciliationCase, case.id)
        assert saved_target is not None
        assert saved_case is not None
        assert saved_target.name == "Heutiges Theater"
        assert saved_case.context["decision"]["organization_name_id"] == str(name.id)
        assert (
            session.exec(select(SCD2History).where(SCD2History.entity_name == "organizationname")).one().actor_id
            == "editor"
        )


def test_reviewed_name_reuses_exact_duplicate_but_keeps_distinct_evidence(db) -> None:
    target = save(db, Organization(name="Theater"))[0]
    with Session(db) as session:
        org = session.get(Organization, target.id)
        assert org is not None
        writes = EntityWriter(session, "editor")
        first = add_reviewed_organization_name(writes, org, "Landestheater", {"kind": "historical", "evidence": "A"})
        same = add_reviewed_organization_name(writes, org, "Landestheater", {"kind": "historical", "evidence": "A"})
        other = add_reviewed_organization_name(writes, org, "Landestheater", {"kind": "historical", "evidence": "B"})
        writes.finish()
        session.commit()
        assert first.id == same.id and first.id != other.id
        assert len(session.exec(select(OrganizationName)).all()) == 2
        assert len(session.exec(select(SCD2History).where(SCD2History.entity_name == "organizationname")).all()) == 2


def test_general_organization_review_ui_saves_selected_source_name(db, source) -> None:
    target = save(db, Organization(name="Modern"))[0]
    case = propose_record("organization", {"name": "Historical"}, source_id=source.id, external_id="old")
    app = AppTest.from_file(str(REVIEW_APP), default_timeout=10)
    app.session_state["reconciliation_tab"] = "Organisationen (1)"
    app.run()
    assert not app.exception
    app.text_input(key=f"target_query_{case.id}").set_value("Modern").run()
    app.selectbox(key=f"target_{case.id}").set_value(str(target.id)).run()
    key = f"review_{case.id}_{target.id}"
    app.checkbox(key=f"name_capture_{key}").check().run()
    app.text_input(key=f"name_start_{key}").set_value("1750")
    app.text_input(key=f"name_end_{key}").set_value("1850")
    app.text_input(key=f"name_evidence_{key}").set_value("Archiv")
    app.button(key=f"right_{case.id}").click().run()
    assert not app.exception and not app.error
    with Session(db) as session:
        name = session.exec(select(OrganizationName)).one()
        assert name.name == "Historical" and name.kind == "historical" and name.evidence == "Archiv"
        assert name.start_date_precision == name.end_date_precision == "year"
        saved_target = session.get(Organization, target.id)
        assert saved_target is not None
        assert saved_target.name == "Modern"


def test_person_discovery_and_merge_retain_spelling_variants(db) -> None:
    left, right = save(db, Person(name="Jean-Paul Béard"), Person(name="JeanPaulBeard"))
    pairs = discover_duplicates("person")
    assert len(pairs) == 1
    assert pairs[0]["right"]["similarity"] == pytest.approx(1.0)
    preview = preview_people_merge([left.id, right.id], target_id=left.id)
    assert not next(field for field in preview["fields"] if field["field"] == "name")["conflict"]
    merge_entities("person", [left.id, right.id], target_id=left.id, revision=preview["revision"], actor_id="test")
    with Session(db) as session:
        person = session.get(Person, left.id)
        assert person is not None
        assert person.alt_names == ["JeanPaulBeard"]


def test_person_discovery_explains_same_production_initial_match(db) -> None:
    first, second, production = save(
        db, Person(name="Simon J. Klug"), Person(name="Simon Klug"), Production(name="Play")
    )
    save(
        db,
        ProductionMembership(person_id=first.id, production_id=production.id, role_name="actor"),
        ProductionMembership(person_id=second.id, production_id=production.id, role_name="actor"),
    )
    pair = discover_duplicates("person")[0]
    assert "Passende mittlere Initialen in derselben Produktion" in pair["right"]["evidence"]
    assert pair["right"]["recommendation"] == "review"


def test_bulk_people_cleanup_is_dry_by_default_and_preserves_links(db, capsys) -> None:
    _person, variant, production = save(
        db, Person(name="Johann W. Goethe"), Person(name="Other"), Production(name="Play")
    )
    save(db, ProductionMembership(production_id=production.id, person_id=variant.id, role_name="author"))
    with db.begin() as connection:
        connection.execute(
            update(Person).where(col(Person.id) == variant.id).values(name="frei nach dem Buch von Johann W. Goethe")
        )
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        statements.append(statement)

    event.listen(db, "before_cursor_execute", capture)
    try:
        assert db_main(["normalize-people"]) == 0
        report = json.loads(capsys.readouterr().out)
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert (report["normalized"], report["merged"], report["skipped"]) == (1, 1, [])
    assert not any(statement.startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements)
    assert count(db, Person) == 2
    assert db_main(["normalize-people", "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert {**applied, "applied": False} == report
    with Session(db) as session:
        survivor = session.exec(select(Person)).one()
        assert survivor.name == "Johann W. Goethe"
        assert session.exec(select(ProductionMembership)).one().person_id == survivor.id
        assert session.exec(select(EntityRedirect)).one().target_id == survivor.id
        assert session.exec(select(SCD2History)).all()
    assert normalize_people(apply=True) == {"normalized": 0, "merged": 0, "groups": [], "skipped": [], "removed": []}


@pytest.mark.parametrize("placeholder_name", ["Frei nach", "  FREI \t NACH  "])
def test_bulk_cleanup_removes_frei_nach_placeholder_without_deleting_works(db, source, placeholder_name) -> None:
    person, real_person, production, work, award = save(
        db,
        Person(name="Placeholder"),
        Person(name="Real Author"),
        Production(name="Play"),
        Text(title="Book"),
        Award(name="Award"),
    )
    save(
        db,
        ProductionMembership(person_id=person.id, production_id=production.id, role_name="author"),
        TextContribution(person_id=person.id, text_id=work.id, role="author"),
        TextContribution(person_id=real_person.id, text_id=work.id, role="author"),
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id),
        SourceRecord(source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id, record_key="placeholder"),
        EntityRedirect(entity_type=EntityType.PERSON, old_id=uuid.uuid4(), target_id=person.id),
        AwardNomination(
            person_id=person.id,
            production_id=production.id,
            award_id=award.id,
            category="Play",
            date=dt.datetime(2026, 1, 1),
            date_precision="year",
            result=AwardResult.WON,
        ),
    )
    case = queue_duplicate("person", real_person.id, person.id, reason="Placeholder")
    with db.begin() as connection:
        connection.execute(update(Person).where(col(Person.id) == person.id).values(name=placeholder_name))
    report = normalize_people()
    assert report["removed"] == [{"id": str(person.id), "name": placeholder_name}]
    assert count(db, Person) == 2
    assert count(db, ProductionMembership) == 1
    assert normalize_people(apply=True) == report
    with Session(db) as session:
        assert session.get(Person, person.id) is None
        assert session.get(Person, real_person.id) is not None
        assert session.get(Production, production.id) is not None
        assert session.get(Text, work.id) is not None
        assert not session.exec(select(ProductionMembership)).all()
        assert session.exec(select(TextContribution)).one().person_id == real_person.id
        assert not session.exec(select(SourceRecord)).all()
        assert not session.exec(select(EntitySource)).all()
        assert not session.exec(select(EntityRedirect)).all()
        nomination = session.exec(select(AwardNomination)).one()
        assert nomination.person_id is None and nomination.production_id == production.id
        stored_case = session.get(ReconciliationCase, case.id)
        assert stored_case is not None and stored_case.status == "rejected"
        history = session.exec(
            select(SCD2History).where(SCD2History.entity_name == "person", SCD2History.entity_id == str(person.id))
        ).one()
        assert history.operation == "delete"
    assert normalize_people(apply=True)["removed"] == []


@pytest.mark.parametrize("ambiguous", [False, True])
def test_bulk_people_only_merge_unique_same_production_initials(db, ambiguous) -> None:
    names = ["Simon J. Klug", "Simon Klug", "Other Person"]
    if ambiguous:
        names.append("Simon K. Klug")
    people = save(db, *(Person(name=name) for name in names))
    production = save(db, Production(name="Play"))[0]
    save(
        db,
        *(
            ProductionMembership(production_id=production.id, person_id=person.id, role_name="actor")
            for person in people
        ),
        Person(name="Simon Klug Jr."),
    )
    report = normalize_people(apply=True)
    assert report["merged"] == (0 if ambiguous else 1)
    assert count(db, Person) == len(names) + (1 if ambiguous else 0)


def test_bulk_people_skips_conflicting_metadata_and_source_ids(db, source) -> None:
    _a, _b, c, d = save(
        db,
        Person(name="Jane Doe", gender="f"),
        Person(name="Jane-Doe", gender="m"),
        Person(name="Simon Klug"),
        Person(name="simonklug"),
    )
    save(
        db,
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=c.id, external_id="profile:1"),
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=d.id, external_id="profile:2"),
    )
    report = normalize_people(apply=True)
    assert report["merged"] == 0
    assert {conflict for group in report["skipped"] for conflict in group["conflicts"]} == {"gender", "source identity"}
    assert count(db, Person) == 4


@pytest.mark.parametrize(
    ("original", "variant"),
    [
        ("Ein Sommernachtstraum", "Sommer-Nachts Traum"),
        ("Der Sturm", "Sturm!"),
        ("Die Lücke", "LU ECKE.;!*"),
    ],
)
def test_bulk_text_cli_is_read_only_until_apply_and_keeps_authors_and_titles(
    db, source, capsys, original, variant
) -> None:
    author, other_author, first, second, unrelated, anonymous, production = save(
        db,
        Person(name="Author"),
        Person(name="Other Author"),
        Text(title=original),
        Text(title=variant),
        Text(title=variant),
        Text(title=original),
        Production(name="Stage"),
    )
    save(
        db,
        TextContribution(text_id=first.id, person_id=author.id, role="author"),
        TextContribution(text_id=second.id, person_id=author.id, role="author"),
        TextContribution(text_id=unrelated.id, person_id=other_author.id, role="author"),
        SourceRecord(source_id=source.id, entity_type=EntityType.TEXT, entity_id=second.id, record_key="work:second"),
    )
    with Session(db) as session:
        session.add(ProductionText(production_id=production.id, text_id=second.id))
        session.commit()
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        statements.append(statement)

    event.listen(db, "before_cursor_execute", capture)
    try:
        assert db_main(["normalize-texts"]) == 0
        report = json.loads(capsys.readouterr().out)
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert report["merged"] == 1 and not report["skipped"]
    assert not any(statement.startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements)
    assert count(db, Text) == 4
    assert db_main(["normalize-texts", "--apply"]) == 0
    assert {**json.loads(capsys.readouterr().out), "applied": False} == report
    with Session(db) as session:
        target_id = session.exec(
            select(ProductionText.text_id).where(ProductionText.production_id == production.id)
        ).one()
        assert session.get(Text, unrelated.id) is not None
        assert session.get(Text, anonymous.id) is not None
        assert session.exec(select(SourceRecord)).one().entity_id == target_id
        assert session.exec(select(EntityRedirect)).one().target_id == target_id
        assert {row.title for row in session.exec(select(TextTitle).where(TextTitle.text_id == target_id))} == {
            original,
            variant,
        }
    assert normalize_texts(apply=True) == {"merged": 0, "groups": [], "skipped": []}


@pytest.mark.parametrize(
    "difference", ["coauthor", "translator", "languages", "metadata", "lineage", "source identity"]
)
def test_bulk_text_matching_does_not_merge_conflicting_identities(db, source, difference) -> None:
    author, extra, first, second = save(
        db, Person(name="Author"), Person(name="Extra"), Text(title="The Dream"), Text(title="Dream")
    )
    save(
        db,
        TextContribution(text_id=first.id, person_id=author.id, role="author"),
        TextContribution(text_id=second.id, person_id=author.id, role="author"),
    )
    with Session(db) as session:
        a, b = session.get(Text, first.id), session.get(Text, second.id)
        assert a is not None and b is not None
        if difference in {"coauthor", "translator"}:
            session.add(
                TextContribution(
                    text_id=b.id, person_id=extra.id, role="author" if difference == "coauthor" else "translator"
                )
            )
        elif difference == "languages":
            a.languages, b.languages = ["en"], ["de"]
        elif difference == "metadata":
            a.description, b.description = "First", "Second"
        elif difference == "lineage":
            parent = Text(title="Source work")
            session.add(parent)
            session.flush()
            session.add(
                TextLineage(source_text_id=parent.id, derived_text_id=b.id, relation=LineageRelation.TRANSLATION)
            )
        else:
            session.add_all(
                [
                    EntitySource(
                        source_id=source.id, entity_type=EntityType.TEXT, entity_id=text.id, external_id=str(index)
                    )
                    for index, text in enumerate((a, b))
                ]
            )
        session.commit()
    report = normalize_texts(apply=True)
    assert report["merged"] == 0
    assert count(db, Text) == (3 if difference == "lineage" else 2)
    if difference != "coauthor":
        assert report["skipped"]


def test_duplicate_discovery_batches_candidates_and_keeps_review_confirmation(db) -> None:
    organization, director = save(db, Organization(name="Shared theatre"), Person(name="Shared director"))
    records = save(db, *(Production(name="Shared production", organization_id=organization.id) for _ in range(5)))
    save(
        db,
        *(
            ProductionMembership(production_id=record.id, person_id=director.id, role_name="director")
            for record in records
        ),
    )

    statements = []

    def count_statement(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(db, "before_cursor_execute", count_statement)
    try:
        pairs = discover_duplicates("production", limit=5)
    finally:
        event.remove(db, "before_cursor_execute", count_statement)

    assert len(pairs) == 5
    assert all(pair["right"]["recommendation"] == "strong" for pair in pairs)
    assert len(statements) <= 10
    assert count(db, ReconciliationCase) == 0


def test_invalid_payloads_do_not_create_records(db, source) -> None:
    with pytest.raises(ValueError, match="protected"):
        propose_record("person", {"name": "Person", "id": str(uuid.uuid4())}, source_id=source.id, external_id="1")
    with pytest.raises(ValueError, match="Invalid source URL"):
        propose_record("person", {"name": "Person"}, source_id=source.id, external_url="javascript:bad")
    with pytest.raises(ValueError, match="stable"):
        propose_record("person", {"name": "Person"}, source_id=source.id)
    assert count(db, ReconciliationCase) == 0


@pytest.mark.parametrize(
    ("raw", "expected"), [("Regie", "director"), ("Inszenierung", "director"), ("creator", "author")]
)
def test_canonical_roles(raw, expected) -> None:
    assert canonical_role(raw) == expected


def test_review_ui_empty_and_manual_submission(db) -> None:
    left, right = save(db, Organization(name="Same"), Organization(name="Same"))
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Duplikate suchen / melden"
    app.run()
    assert not app.exception
    assert app.title[0].value == "Datenabgleich & Duplikate"
    app.selectbox(key="duplicate_kind").set_value("organization").run()
    app.selectbox(key="duplicate_left_organization").set_value(str(left.id)).run()
    app.selectbox(key="duplicate_right_organization").set_value(str(right.id)).run()
    app.text_input(key="duplicate_reason").set_value("Same organization").run()
    next(button for button in app.button if button.label == "Duplikat zur Prüfung einreichen").click().run()
    assert not app.exception
    assert count(db, ReconciliationCase) == 1
    assert count(db, Organization) == 2
    app.run()
    assert not app.exception
    app.session_state["reconciliation_tab"] = "Organisationen (1)"
    app.run()
    assert app.button(key=f"left_{list_cases()[0]['id']}").disabled


def test_matching_uses_approved_person_identity_not_scraped_spelling(db, source) -> None:
    org, director = save(db, Organization(name="Theatre"), Person(name="Canonical Name"))
    prod = save(db, Production(name="Hamlet", organization_id=org.id))[0]
    save(db, ProductionMembership(production_id=prod.id, person_id=director.id, role_name="director"))
    person_case = propose_record("person", {"name": "Alternate Spelling"}, source_id=source.id, external_id="person")
    approve(person_case, director.id)
    case = propose_record(
        "production",
        {"name": "Hamlet", "organization_id": str(org.id)},
        source_id=source.id,
        external_id="prod",
        context={
            "directors": ["Alternate Spelling"],
            "credits": [{"case_id": str(person_case.id), "role": "director"}],
        },
    )
    assert preview_case(case.id)["candidates"][0]["recommendation"] == "strong"


def test_union_keeps_dictionary_lists() -> None:
    venue = {"name": "Main", "seats": "100"}
    studio = {"name": "Studio", "seats": "40"}
    assert union_values([venue], [venue, studio]) == [venue, studio]


def test_merge_keeps_lists_and_all_decision_snapshots(db) -> None:
    left, right = save(
        db,
        Person(name="Same", urls=["https://example.org/main"]),
        Person(name="Same", urls=["https://example.org/main", "https://example.org/studio"]),
    )
    case = queue_duplicate("person", left.id, right.id, reason="Same person")
    approve(case)
    with Session(db) as session:
        current = session.get(Person, left.id)
        assert current is not None
        assert current.urls == ["https://example.org/main", "https://example.org/studio"]
        current_case = session.get(ReconciliationCase, case.id)
        assert current_case is not None
        decision = current_case.context["decision"]
        assert decision["duplicate"]["record"]["id"] == str(right.id)
        assert decision["before"]["urls"] == ["https://example.org/main"]


def test_org_and_production_merges_rewire_graph(db) -> None:
    left, right, person, text, award = save(
        db,
        Organization(name="Theatre"),
        Organization(name="Theatre"),
        Person(name="Actor"),
        Text(title="Work"),
        Award(name="Award"),
    )
    prod_left, prod_right = save(
        db,
        Production(name="Show", organization_id=right.id),
        Production(name="Show", organization_id=right.id),
    )
    save(
        db,
        ProductionText(production_id=prod_left.id, text_id=text.id),
        ProductionText(production_id=prod_right.id, text_id=text.id),
        OrganizationMembership(organization_id=right.id, person_id=person.id, role="actor"),
        ProductionMembership(
            production_id=prod_right.id, person_id=person.id, role_name="actor", character_name="King"
        ),
        AwardNomination(
            award_id=award.id,
            production_id=prod_right.id,
            category="Show",
            date=dt.datetime(2026, 1, 1),
            date_precision="year",
            result=AwardResult.WON,
        ),
    )
    approve(queue_duplicate("organization", left.id, right.id, reason="Same theatre"))
    approve(queue_duplicate("production", prod_left.id, prod_right.id, reason="Same staging"))
    with Session(db) as session:
        current = session.get(Production, prod_left.id)
        assert current is not None
        assert current.organization_id == left.id
        assert session.exec(select(OrganizationMembership)).one().organization_id == left.id
        assert session.exec(select(ProductionMembership)).one().production_id == prod_left.id
        assert session.exec(select(AwardNomination)).one().production_id == prod_left.id


def test_award_merge_deduplicates_identical_nominations(db) -> None:
    left, right, person = save(db, Award(name="Award"), Award(name="Award"), Person(name="Actor"))
    for award in (left, right):
        save(
            db,
            AwardNomination(
                award_id=award.id,
                person_id=person.id,
                category="Actor",
                date=dt.datetime(2026, 1, 1),
                date_precision="year",
                result=AwardResult.WON,
            ),
        )
    approve(queue_duplicate("award", left.id, right.id, reason="Same award"))
    assert count(db, AwardNomination) == 1


def test_stale_merge_preview_includes_relationship_changes(db) -> None:
    left, right, prod = save(db, Person(name="Same"), Person(name="Same"), Production(name="Work"))
    case = queue_duplicate("person", left.id, right.id, reason="Same person")
    preview = preview_case(case.id)
    save(db, ProductionMembership(production_id=prod.id, person_id=right.id, role_name="director"))
    with pytest.raises(ValueError, match="Data changed"):
        approve_case(case.id, revision=preview["revision"], actor_id="test")
    assert count(db, Person) == 2
    assert count(db, EntityRedirect) == 0


def test_legacy_actor_character_credit_is_updated_not_duplicated(db, source) -> None:
    person, production = save(db, Person(name="Actor"), Production(name="Hamlet"))
    credit = save(db, ProductionMembership(production_id=production.id, person_id=person.id, role_name="Hamlet"))[0]
    person_case = propose_record("person", {"name": "Actor"}, source_id=source.id, external_id="person")
    approve(person_case, person.id)
    case = propose_record(
        "production",
        {"name": "Hamlet"},
        source_id=source.id,
        external_id="prod",
        context={"credits": [{"case_id": str(person_case.id), "role": "actor", "character": "Hamlet"}]},
    )
    approve(case, production.id)
    with Session(db) as session:
        row = session.get(ProductionMembership, credit.id)
        assert row is not None
        assert (row.role_name, row.character_name) == ("actor", "Hamlet")
        assert count(db, ProductionMembership) == 1


def test_redirect_chain_and_unrelated_merge_target(db) -> None:
    first, second, third = save(db, Person(name="One"), Person(name="Two"), Person(name="Three"))
    case = queue_duplicate("person", first.id, second.id, reason="Same")
    with pytest.raises(ValueError, match="submitted pair"):
        preview_case(case.id, target_id=third.id)
    approve(case)
    approve(queue_duplicate("person", third.id, first.id, reason="Same"))
    with Session(db) as session:
        assert resolve_id(session, "person", second.id) == third.id
        assert resolve_id(session, "person", first.id) == third.id


def test_queue_search_pagination_and_duplicate_discovery_do_not_write(db, source) -> None:
    for index in range(3):
        propose_record("person", {"name": f"Person {index}"}, source_id=source.id, external_id=str(index))
    cases = list_cases(query="Person 1")
    assert len(cases) == 1
    assert list_cases(query=cases[0]["id"])[0]["id"] == cases[0]["id"]
    assert len(list_cases(limit=2)) == 2
    assert len(list_cases(limit=2, offset=2)) == 1
    assert count(db, Person) == 0
    assert discover_duplicates("person") == []


def test_capture_time_is_normalized_to_utc(db, source) -> None:
    local = dt.datetime(2026, 6, 7, 2, tzinfo=dt.timezone(dt.timedelta(hours=2)))
    first = propose_record("person", {"name": "Person"}, source_id=source.id, external_id="1", captured_at=local)
    again = propose_record("person", {"name": "Person"}, source_id=source.id, external_id="1", captured_at=CAPTURE)
    assert first.id == again.id


def test_review_ui_merges_only_after_explicit_confirmation(db) -> None:
    left, right = save(db, Person(name="Same"), Person(name="Same"))
    case = queue_duplicate("person", left.id, right.id, reason="Same person")
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()
    assert not app.exception
    assert count(db, Person) == 2
    next(box for box in app.checkbox if box.label.startswith("Identität")).check().run()
    app.button(key=f"left_{case.id}").click().run()
    assert not app.exception
    assert count(db, Person) == 1
    assert list_cases(status="approved")[0]["id"] == str(case.id)


def test_reconciliation_tab_round_trips_stable_url_name(db) -> None:
    app = AppTest.from_string("from frontend.management.reconciliation import render\nrender()")
    app.query_params["tab"] = "Texte"
    app.run()
    assert not app.exception
    assert app.session_state["reconciliation_tab"] == "Texte (0)"
    assert app.query_params["tab"] == "Texte"

    app.query_params.pop("tab")
    app.session_state["reconciliation_tab"] = "Duplikate suchen / melden"
    app.run()
    assert not app.exception
    assert app.query_params["tab"] == "Duplikate suchen / melden"

    app.query_params.pop("tab")
    app.session_state["reconciliation_tab"] = "Produktionen (0)"
    app.run()
    assert not app.exception
    assert "tab" not in app.query_params


def test_blocked_review_link_deep_links_dependency_and_returns(db, source) -> None:
    person_case = propose_record("person", {"name": "Required actor"}, source_id=source.id, external_id="person")
    production_case = propose_record(
        "production",
        {"name": "Blocked production"},
        source_id=source.id,
        external_id="production",
        context={"credits": [{"case_id": str(person_case.id), "role": "actor"}]},
    )
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Produktionen (1)"
    app.run()
    assert not app.exception
    assert not any(str(person_case.id) in warning.value for warning in app.warning)
    link = next(button for button in app.get("link_button") if "Required actor" in button.proto.label)
    assert f"case={person_case.id}" in link.proto.url
    assert f"return_case={production_case.id}" in link.proto.url

    app.query_params.update(
        tab="Personen",
        case=str(person_case.id),
        return_tab="Produktionen",
        return_case=str(production_case.id),
    )
    app.run()
    assert app.session_state["reconciliation_tab"] == "Personen (1)"
    assert any("ursprünglichen Produktion" in button.proto.label for button in app.get("link_button"))
    app.selectbox(key=f"target_{person_case.id}").set_value("new").run()
    app.button(key=f"right_{person_case.id}").click().run()
    assert not app.exception
    assert "tab" not in app.query_params
    assert app.query_params["case"] == str(production_case.id)
    assert "return_case" not in app.query_params


def test_text_review_quick_confirm_offers_immediate_undo(db) -> None:
    author = save(db, Person(name="Author"))[0]
    left, right = save(db, Text(title="Same"), Text(title="Same"))
    save(
        db,
        TextContribution(text_id=left.id, person_id=author.id, role="author"),
        TextContribution(text_id=right.id, person_id=author.id, role="author"),
    )
    case = queue_duplicate("text", left.id, right.id, reason="Same work")
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Texte (1)"
    app.run()
    assert not app.exception
    assert not any(box.label.startswith("Identität") for box in app.checkbox)
    app.button(key=f"left_{case.id}").click().run()
    assert count(db, Text) == 1
    app.button(key="undo_review_merge").click().run()
    assert not app.exception
    assert count(db, Text) == 2


def test_text_review_shows_equal_identity_and_other_candidate_authors(db, source) -> None:
    author, coauthor = save(db, Person(name="Heinrich Böll"), Person(name="Margarethe von Trotta"))
    left, alternative = save(db, Text(title="Work", description="Existing"), Text(title="Work"))
    save(
        db,
        TextContribution(text_id=left.id, person_id=author.id, role="author"),
        TextContribution(text_id=alternative.id, person_id=author.id, role="author"),
        TextContribution(text_id=alternative.id, person_id=coauthor.id, role="author"),
    )
    case = save(
        db,
        ReconciliationCase(
            key="ambiguous-work",
            entity_type=EntityType.TEXT,
            operation="link_text",
            reason="Several works share this title; select a text.",
            incoming={"title": "Work", "authors": [author.name], "translators": [], "language": "de"},
            context={
                "candidate_ids": [str(left.id), str(alternative.id)],
                "publisher_observations": [
                    {
                        "source_id": str(source.id),
                        "url": "https://example.org/work",
                        "title": "Work",
                        "authors": [author.name],
                        "description": "Publisher text",
                        "genre_labels": ["Drama"],
                        "published": "2020-01-01",
                        "published_precision": "year",
                        "titles": [{"title": "Alternative", "language": "de"}],
                    },
                    {
                        "source_id": str(source.id),
                        "url": "https://example.org/other-work",
                        "title": "Work",
                        "authors": [author.name],
                        "genre_labels": ["Tragedy"],
                    },
                ],
            },
        ),
    )[0]
    app = AppTest.from_file(str(REVIEW_APP), default_timeout=10)
    app.session_state["reconciliation_tab"] = "Texte (1)"
    app.run()
    app.selectbox(key=f"target_{case.id}").set_value(str(left.id)).run()

    assert not app.exception
    options = app.selectbox(key=f"target_{case.id}").options
    assert any("Heinrich Böll" in option and "Margarethe von Trotta" in option for option in options)
    target_expander = next(item for item in app.expander if item.label == "Anderen Datensatz auswählen")
    assert target_expander.selectbox[0].key == f"target_{case.id}"
    assert any("Links · Vergleich mit:" in caption.value and author.name in caption.value for caption in app.caption)
    assert any("Mehrere Werke" in warning.value for warning in app.warning)
    rows = app.dataframe[0].value.set_index("Feld")[["Links", "Rechts"]].to_dict("split")
    comparison = dict(zip(rows["index"], rows["data"], strict=True))
    assert comparison["Titel"] == ["Work", "Work"]
    assert comparison["Autor:innen"] == [author.name, author.name]
    assert comparison["Genreangaben (Quelle 1, nur bei Lücke)"] == ["—", "Drama"]
    assert comparison["Genreangaben (Quelle 2, nur bei Lücke)"] == ["—", "Tragedy"]
    assert comparison["Beschreibung (Quelle 1, nur bei Lücke)"] == [
        "Existing",
        "Publisher text",
    ]
    assert comparison["Veröffentlicht (Quelle 1, nur bei Lücke)"][1] == "2020"
    assert comparison["Titelvarianten (Quelle 1, werden ergänzt)"][1] == "Alternative (de)"
    assert any("← links · → rechts · ↑ beide behalten" in caption.value for caption in app.caption)
    app.button(key=f"right_{case.id}").click().run()
    assert not app.exception
    with Session(db) as session:
        text = session.get(Text, left.id)
        assert text is not None
        assert text.description == "Existing"
        assert text.genre_labels == ["Drama"]
        assert text.published == dt.datetime(2020, 1, 1) and text.published_precision == "year"
        assert "Alternative" in [title.title for title in text.titles]


@pytest.mark.parametrize(("operation", "shortcut"), [("merge", "left"), ("merge", "right"), ("import", "both")])
def test_review_shortcut_cannot_bypass_disabled_decisions(monkeypatch, operation, shortcut) -> None:
    monkeypatch.setattr(review_ui, "_review_shortcut", lambda *_: shortcut)
    app = AppTest.from_string(f"""
from frontend.management.reconciliation import _decision_buttons
preview = {{"case": {{"id": "test", "operation": "{operation}"}}, "revision": "revision",
           "blocked": ["dependency"] if "{operation}" == "import" else [], "assessment_conflicts": []}}
_decision_buttons("test", preview, "target", [], {{}}, preview)
""").run()
    assert not app.exception and not app.error
    key = {"left": "left", "right": "right", "both": "discard"}[shortcut]
    assert app.button(key=f"{key}_test").disabled


@pytest.mark.parametrize(
    ("kind", "model", "label", "tab", "page"),
    [
        ("person", Person, "name", "Personen", "persons"),
        ("text", Text, "title", "Texte", "texts"),
    ],
)
def test_review_keep_both_preserves_records_and_links_to_editors(
    db, monkeypatch, kind, model, label, tab, page
) -> None:
    jobs = []
    monkeypatch.setattr("backend.crawling.queue.enqueue_review", lambda session, *args: jobs.append(args) or 1)
    left, right = save(db, model.model_validate({label: "Same"}), model.model_validate({label: "Same"}))
    case = queue_duplicate(kind, left.id, right.id, reason="Possibly different")
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = f"{tab} (1)"
    app.run()
    assert not app.exception
    links = [item.value for item in app.markdown if "Datensatz bearbeiten" in item.value]
    assert links == [
        f"[Datensatz bearbeiten](./{page}?{kind}={left.id})",
        f"[Datensatz bearbeiten](./{page}?{kind}={right.id})",
    ]
    buttons = [app.button(key=f"{key}_{case.id}") for key in ("left", "right", "discard")]
    assert [button.label for button in buttons] == [
        "Zusammenführen · Links bleibt",
        "Zusammenführen · Rechts bleibt",
        "Beide behalten",
    ]
    assert all(button.proto.type == "secondary" and button.proto.icon for button in buttons)
    buttons[2].click().run()
    assert not app.exception
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None and stored.status == "processing"
    execute_keep_both(*jobs[0])
    with Session(db) as session:
        assert session.get(model, left.id) is not None
        assert session.get(model, right.id) is not None
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None and stored.status == "rejected"


@pytest.mark.parametrize(
    ("kind", "model", "label", "tab"),
    [
        ("person", Person, "name", "Personen"),
        ("text", Text, "title", "Texte"),
        ("organization", Organization, "name", "Organisationen"),
        ("production", Production, "name", "Produktionen"),
        ("award", Award, "name", "Auszeichnungen"),
    ],
)
def test_every_entity_review_uses_right_values_and_survivor_and_keeps_sources(db, kind, model, label, tab) -> None:
    left, right, source = save(
        db,
        model.model_validate({label: "Same", "description": "Left biography"}),
        model.model_validate({label: "Same", "description": "Right biography"}),
        Source(name="Archive"),
    )
    save(
        db,
        EntitySource(
            source_id=source.id,
            entity_type=EntityType(kind),
            entity_id=left.id,
            external_url="https://example.org/left",
        ),
        EntitySource(
            source_id=source.id,
            entity_type=EntityType(kind),
            entity_id=right.id,
            external_url="https://example.org/right",
        ),
    )
    case = queue_duplicate(kind, left.id, right.id, reason="Same identity")
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = f"{tab} (1)"
    app.run()
    assert not app.exception
    assert app.button(key=f"right_{case.id}").disabled
    assert {button.proto.url for button in app.get("link_button")} == {
        "https://example.org/left",
        "https://example.org/right",
    }
    assert "Left biography" in str(app.dataframe[0].value) and "Right biography" in str(app.dataframe[0].value)
    next(box for box in app.checkbox if box.label.startswith("Identität")).check().run()
    app.button(key=f"right_{case.id}").click().run()
    assert not app.exception
    assert count_cases().get(kind, 0) == 0
    with Session(db) as session:
        survivor = session.get(model, right.id)
        assert survivor is not None and survivor.description == "Right biography"
        assert session.get(model, left.id) is None
        assert session.exec(select(ReconciliationCase)).one().target_id == right.id
        assert session.exec(select(EntitySource)).one().entity_id == right.id


def test_ambiguous_credit_review_attaches_chosen_person_without_merging_namesakes(db) -> None:
    first, second, text = save(
        db, Person(name="Namesake", born="1970"), Person(name="Namesake", born="1990"), Text(title="Play")
    )
    with Session(db) as session:
        stored = session.get(Text, text.id)
        assert stored is not None
        case = queue_credit(session, stored, "Namesake", "author")
        session.commit()
        case_id = str(case.id)
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()
    assert not app.exception
    app.selectbox(key=f"target_{case_id}").set_value(str(second.id)).run()
    app.button(key=f"left_{case_id}").click().run()
    assert not app.exception
    with Session(db) as session:
        credit = session.exec(select(TextContribution)).one()
        assert (credit.text_id, credit.person_id, credit.role) == (text.id, second.id, "author")
        assert session.get(Person, first.id) is not None
        assert session.get(Person, second.id) is not None
    assert count_cases() == {}


def test_legacy_credit_case_is_split_without_attaching_arbitrary_people(db) -> None:
    first, second, text = save(db, Person(name="Namesake"), Person(name="Namesake"), Text(title="Play"))
    save(
        db,
        ReconciliationCase(
            key="old-credits",
            entity_type=EntityType.TEXT,
            operation="ambiguous_credits",
            target_id=text.id,
            incoming={"title": text.title, "authors": ["Namesake"]},
            # Legacy imports leaked earlier records' names into this list.
            context={"ambiguous_credits": [["Namesake", "author"], ["Namesake", "adapter"], ["Other", "author"]]},
            reason="Legacy ambiguity",
        ),
    )
    assert split_all_credit_cases(actor_id="test") == 1
    assert count_cases() == {"person": 1}
    assert count(db, TextContribution) == 0
    case = list_cases()[0]
    assert set(case["context"]["candidate_ids"]) == {str(first.id), str(second.id)}
    approve_case(
        case["id"],
        revision=preview_case(case["id"], target_id=second.id)["revision"],
        target_id=second.id,
        actor_id="test",
    )
    with Session(db) as session:
        assert session.exec(select(TextContribution)).one().person_id == second.id


def test_reviewed_date_edit_keeps_its_precision_and_rejects_unknown_fields(db, source) -> None:
    person = save(db, Person.model_validate({"name": "Person", "born": "1980"}))[0]
    case = propose_record("person", {"name": "Person", "born": "1981"}, source_id=source.id, external_id="date")
    preview = preview_case(case.id, target_id=person.id)
    with pytest.raises(ValueError, match="Edited fields"):
        approve_case(
            case.id,
            revision=preview["revision"],
            target_id=person.id,
            actor_id="test",
            overrides={"id": str(person.id)},
        )
    approve_case(
        case.id,
        revision=preview["revision"],
        target_id=person.id,
        actor_id="test",
        overrides={"born": "1985-06"},
    )
    stored = get_entity_graph(Person, str(person.id))
    assert stored["born"] == "1985-06-01T00:00:00" and stored["born_precision"] == "month"


@pytest.mark.parametrize("keep_both", [False, True])
def test_text_review_can_create_one_new_version_with_credits_and_source(db, monkeypatch, keep_both) -> None:
    jobs = []
    monkeypatch.setattr("backend.crawling.queue.enqueue_review", lambda session, *args: jobs.append(args) or 1)
    save(db, Text(title="Shared"), Text(title="Shared"))
    with Session(db) as session:
        case = ingest_text_metadata(
            session,
            "Rowohlt",
            [{"title": "Shared", "translators": ["Translator"], "language": "de", "url": "https://example.org/play"}],
        )[0]
        assert isinstance(case, ReconciliationCase)
        session.commit()
        case_id = str(case.id)
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Texte (1)"
    app.run()
    if keep_both:
        app.button(key=f"discard_{case_id}").click().run()
        execute_keep_both(*jobs[0])
    else:
        app.selectbox(key=f"target_{case_id}").set_value("new").run()
        app.button(key=f"right_{case_id}").click().run()
    assert not app.exception
    with Session(db) as session:
        stored = session.exec(select(ReconciliationCase)).one()
        assert stored.status == "approved"
        assert len(session.exec(select(Text)).all()) == 3
        credit = session.exec(select(TextContribution)).one()
        assert credit.role == "translator" and credit.text_id == stored.target_id
        assert session.exec(select(EntitySource)).one().entity_id == stored.target_id
        assert not session.exec(select(TextLineage)).all()


def test_review_keep_both_creates_source_person_without_changing_original(db, source, monkeypatch) -> None:
    jobs = []
    monkeypatch.setattr("backend.crawling.queue.enqueue_review", lambda session, *args: jobs.append(args) or 1)
    person = save(db, Person(name="Person", description="Old biography"))[0]
    case = propose_record(
        "person", {"name": "Person", "description": "Incoming biography"}, source_id=source.id, external_id="1"
    )
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()
    app.selectbox(key=f"target_{case.id}").set_value(str(person.id)).run()
    assert not any(button.label in {"Bearbeiten", "Vorschlag verwerfen"} for button in app.button)
    app.button(key=f"discard_{case.id}").click().run()
    assert not app.exception
    execute_keep_both(*jobs[0])
    assert get_entity_graph(Person, str(person.id))["description"] == "Old biography"
    with Session(db) as session:
        stored = session.exec(select(ReconciliationCase)).one()
        assert stored.status == "approved" and stored.target_id != person.id
        assert stored.target_id is not None
        created = session.get(Person, stored.target_id)
        assert created is not None and created.description == "Incoming biography"


def test_keep_both_creates_separate_translation_without_self_lineage(db, monkeypatch) -> None:
    jobs = []
    monkeypatch.setattr("backend.crawling.queue.enqueue_review", lambda session, *args: jobs.append(args) or 1)
    original, other, author = save(db, Text(title="all of it"), Text(title="Alles"), Person(name="Other author"))
    save(db, TextContribution(text_id=other.id, person_id=author.id, role="author"))
    (case,) = save(
        db,
        ReconciliationCase(
            key="translation-collision",
            entity_type=EntityType.TEXT,
            operation="link_text",
            incoming={
                "title": "Alles",
                "authors": ["Alistair McDowall"],
                "translators": ["John Birke"],
                "language": "de",
                "based_on": {"text_id": str(original.id)},
                "lineage_relation": "translation",
            },
            context={
                "candidate_ids": [str(other.id)],
                "credit_inputs": [{"source_id": str(original.id), "relation": "translation"}],
            },
            reason="Different authors",
        ),
    )
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Texte (1)"
    app.run()
    app.button(key=f"discard_{case.id}").click().run()
    assert not app.exception
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None and stored.status == "processing"
        assert len(session.exec(select(Text)).all()) == 2
    execute_keep_both(*jobs[0])
    with Session(db) as session:
        saved = session.get(ReconciliationCase, case.id)
        assert saved is not None and saved.status == "approved"
        assert saved.target_id not in {original.id, other.id}
        assert session.get(Text, other.id) is not None
        edge = session.exec(select(TextLineage)).one()
        assert (edge.source_text_id, edge.derived_text_id, edge.relation) == (
            original.id,
            saved.target_id,
            "translation",
        )
        assert len(session.exec(select(Text)).all()) == 3


def test_keep_both_failure_reopens_case_and_reports_error(db, source, monkeypatch) -> None:
    jobs = []
    monkeypatch.setattr("backend.crawling.queue.enqueue_review", lambda session, *args: jobs.append(args) or 1)
    person = save(db, Person(name="Person"))[0]
    case = propose_record("person", {"name": "Person"}, source_id=source.id, external_id="1")
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()
    app.selectbox(key=f"target_{case.id}").set_value(str(person.id)).run()
    app.button(key=f"discard_{case.id}").click().run()
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None
        stored.incoming = {**stored.incoming, "description": "Changed after review"}
        session.add(stored)
        session.commit()
    with pytest.raises(ValueError, match="Data changed"):
        execute_keep_both(*jobs[0])
    app.run()
    assert any("Data changed" in error.value for error in app.error)
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None and stored.status == "pending"
        assert len(session.exec(select(Person)).all()) == 1


def test_keep_both_shows_next_case_while_job_is_pending(db, monkeypatch) -> None:
    jobs = []
    previews = []
    monkeypatch.setattr("backend.crawling.queue.enqueue_review", lambda session, *args: jobs.append(args) or 1)
    original_preview = review_ui.preview_case

    def tracked_preview(case_id, *, target_id=None):
        previews.append(str(case_id))
        return original_preview(case_id, target_id=target_id)

    monkeypatch.setattr(review_ui, "preview_case", tracked_preview)
    left, right, another = save(db, Person(name="First"), Person(name="Second"), Person(name="Third"))
    first = queue_duplicate("person", left.id, right.id, reason="First comparison")
    second = queue_duplicate("person", left.id, another.id, reason="Second comparison")
    app = AppTest.from_string("from frontend.management.reconciliation import render\nrender()")
    app.session_state["reconciliation_tab"] = "Personen (2)"
    app.run()
    initial_count = previews.count(str(first.id))
    app.button(key=f"discard_{first.id}").click().run()
    assert not app.exception
    assert any("Hintergrund" in item.value for item in app.info)
    assert app.button(key=f"discard_{second.id}")
    assert len(jobs) == 1
    assert previews.count(str(first.id)) == initial_count


def test_review_queue_navigation_does_not_decide_cases(db) -> None:
    left, right, another = save(db, Person(name="First"), Person(name="Second"), Person(name="Third"))
    first = queue_duplicate("person", left.id, right.id, reason="First comparison")
    second = queue_duplicate("person", left.id, another.id, reason="Second comparison")
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (2)"
    app.run()
    selector = app.selectbox(key="review_case_person_pending")
    assert selector.label == "Prüffall auswählen"
    assert selector.value == str(first.id)
    assert app.button(key="review_previous_person_pending").disabled
    app.button(key="review_next_person_pending").click().run()
    assert not app.exception
    assert app.selectbox(key="review_case_person_pending").value == str(second.id)
    assert app.button(key="review_next_person_pending").disabled
    app.button(key="review_previous_person_pending").click().run()
    assert app.selectbox(key="review_case_person_pending").value == str(first.id)
    assert len(list_cases(status="pending", kind="person")) == 2


def test_review_ui_preserves_stale_preview_until_refreshed(db, source) -> None:
    person = save(db, Person(name="Person"))[0]
    case = propose_record(
        "person", {"name": "Person", "description": "Source bio"}, source_id=source.id, external_id="1"
    )
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()
    app.selectbox(key=f"target_{case.id}").set_value(str(person.id)).run()
    with Session(db) as session:
        row = session.get(Person, person.id)
        assert row is not None
        row.description = "Concurrent edit"
        session.add(row)
        session.commit()
    app.button(key=f"right_{case.id}").click().run()
    assert not app.exception
    assert any("Data changed" in error.value for error in app.error)
    assert get_entity_graph(Person, str(person.id))["description"] == "Concurrent edit"
    assert list_cases()[0]["status"] == "pending"


def test_duplicate_merge_allows_same_source_identity_on_submitted_pair(db, source) -> None:
    left, right = save(db, Person(name="Same"), Person(name="Same"))
    for person in (left, right):
        save(
            db,
            EntitySource(
                source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id, external_id="same-source-id"
            ),
        )
    approve(queue_duplicate("person", left.id, right.id, reason="Same source record"))
    assert count(db, Person) == 1
    assert count(db, EntitySource) == 1
    with Session(db) as session:
        record = session.exec(select(SourceRecord)).one()
        assert len(record.payload["merged_sources"]) == 2
        assert record.entity_id == left.id


def test_pending_merge_can_choose_survivor_after_other_merge_redirects(db) -> None:
    left, right, third = save(db, Person(name="Left"), Person(name="Right"), Person(name="Third"))
    pending = queue_duplicate("person", left.id, right.id, reason="Same person")
    approve(queue_duplicate("person", third.id, right.id, reason="Same person"))
    approve(pending, third.id)
    with Session(db) as session:
        assert resolve_id(session, "person", left.id) == third.id
        assert resolve_id(session, "person", right.id) == third.id


def test_people_merge_table_batches_context_and_paginates(db) -> None:
    people = save(db, *(Person(name=f"Person {index}") for index in range(5)))
    theatre, production, unknown = save(
        db,
        Organization(name="Theater", address_locality="Berlin"),
        Production(name="Ohne Theater"),
        Production(name="Unbekannt"),
    )
    show = save(db, Production(name="Hamlet", organization_id=theatre.id))[0]
    save(
        db,
        ProductionMembership(person_id=people[0].id, production_id=show.id, role_name="actor"),
        ProductionMembership(person_id=people[0].id, production_id=show.id, role_name="director"),
        ProductionMembership(person_id=people[0].id, production_id=production.id),
        ProductionMembership(person_id=people[4].id, production_id=unknown.id),
    )
    statements = []

    def record_statement(_, __, statement, *___: object) -> None:
        statements.append(statement)

    event.listen(db, "before_cursor_execute", record_statement)
    try:
        rows = search_people_for_merge("Person", limit=2)
    finally:
        event.remove(db, "before_cursor_execute", record_statement)
    assert len(statements) == 2
    assert [row["id"] for row in rows] == [str(person.id) for person in people[:2]]
    assert rows[0]["productions"] == ["Hamlet · Theater (Berlin)", "Ohne Theater · Theater nicht hinterlegt"]
    assert rows[1]["productions"] == []
    assert [row["id"] for row in search_people_for_merge("Person", limit=2, offset=2)] == [
        str(person.id) for person in people[2:4]
    ]
    assert search_people_for_merge("%") == []
    assert search_people_for_merge(str(people[0].id))[0]["id"] == str(people[0].id)
    assert count(db, ReconciliationCase) == 0


def test_people_merge_table_includes_text_credits_without_duplicate_productions(db) -> None:
    person, author, text, theatre = save(
        db,
        Person(name="Author and director"),
        Person(name="Author only"),
        Text(title="Text"),
        Organization(name="Theater"),
    )
    show = save(db, Production(name="Hamlet", organization_id=theatre.id))[0]
    save(
        db,
        ProductionText(production_id=show.id, text_id=text.id),
        TextContribution(person_id=person.id, text_id=text.id, role="author"),
        TextContribution(person_id=person.id, text_id=text.id, role="adapter"),
        TextContribution(person_id=author.id, text_id=text.id, role="author"),
        ProductionMembership(person_id=person.id, production_id=show.id, role_name="director"),
    )
    assert [row["productions"] for row in search_people_for_merge()] == [["Hamlet · Theater"], ["Hamlet · Theater"]]


@pytest.mark.parametrize("limit", [32768, None])
def test_people_merge_table_limits_queries_and_parameters_for_large_pages(db, limit) -> None:
    first, last, text = save(db, Person(name="First"), Person(name="ZLast"), Text(title="Text"))
    show = save(db, Production(name="Hamlet"))[0]
    save(
        db,
        ProductionText(production_id=show.id, text_id=text.id),
        ProductionMembership(person_id=first.id, production_id=show.id),
        TextContribution(person_id=last.id, text_id=text.id, role="author"),
    )
    with Session(db) as session:
        session.exec(
            insert(Person),
            params=[
                {"id": uuid.UUID(int=index), "name": f"Middle {index:05}", "alt_names": []} for index in range(1, 32767)
            ],
        )
        session.commit()
    parameter_counts = []

    def check_parameters(_, __, ___, parameters, *____: object) -> None:
        parameter_counts.append(len(parameters))
        assert len(parameters) <= 2

    event.listen(db, "before_cursor_execute", check_parameters)
    try:
        rows = search_people_for_merge(limit=limit)
    finally:
        event.remove(db, "before_cursor_execute", check_parameters)
    assert len(rows) == 32768
    assert len(parameter_counts) == 2
    assert rows[0]["id"] == str(first.id)
    assert rows[-1]["id"] == str(last.id)
    assert rows[0]["productions"] == ["Hamlet · Theater nicht hinterlegt"]
    assert rows[-1]["productions"] == ["Hamlet · Theater nicht hinterlegt"]
    assert rows[400]["productions"] == []


def test_bulk_people_merge_closes_pending_pairs_within_selection(db) -> None:
    left, right, third = save(db, Person(name="One"), Person(name="Two"), Person(name="Three"))
    old_id = uuid.uuid4()
    save(db, EntityRedirect(entity_type=EntityType.PERSON, old_id=old_id, target_id=right.id))
    case = queue_duplicate("person", right.id, third.id, reason="Same")
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None
        stored.target_id = old_id
        session.add(stored)
        session.commit()
    ids = [left.id, right.id, third.id]
    preview = preview_people_merge(ids, target_id=left.id)
    merge_people(ids, target_id=left.id, revision=preview["revision"], actor_id="test")
    assert list_cases(status="pending") == []
    with Session(db) as session:
        stored = session.get(ReconciliationCase, case.id)
        assert stored is not None
        assert stored.status == "approved"
        assert stored.target_id == left.id
        assert stored.context["bulk_merge"]["revision"] == preview["revision"]


def test_bulk_people_merge_rewires_every_reference_and_preserves_audit(db, source) -> None:
    left, right, third, org, text, prod, award = save(
        db,
        Person(name="Same", description="Keep", type=["director"]),
        Person(name="Same", description="Other", type=["actor"], urls=["https://person.example"]),
        Person(name="Variant", description="Chosen", type=["author"], nationality="DE"),
        Organization(name="Theater"),
        Text(title="Text"),
        Production(name="Show"),
        Award(name="Award"),
    )
    alias = uuid.uuid4()
    save(db, EntityRedirect(entity_type=EntityType.PERSON, old_id=alias, target_id=third.id))
    pending = queue_duplicate("person", left.id, right.id, reason="Already reported")
    for person in (right, third):
        save(
            db,
            ProductionMembership(person_id=person.id, production_id=prod.id, role_name="director"),
            TextContribution(person_id=person.id, text_id=text.id, role="author"),
            OrganizationMembership(person_id=person.id, organization_id=org.id, role="actor"),
            AwardNomination(
                person_id=person.id,
                award_id=award.id,
                category="Actor",
                date=dt.datetime(2026, 1, 1),
                date_precision="year",
                result=AwardResult.WON,
            ),
            EntitySource(
                source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id, external_id=str(person.id)
            ),
            SourceRecord(
                source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id, record_key=str(person.id)
            ),
        )
    ids = [str(person.id) for person in (left, right, third)]
    preview = preview_people_merge(ids, target_id=left.id)
    assert count(db, Person) == 3
    assert count(db, SCD2History) == 0
    result = merge_people(
        ids,
        target_id=left.id,
        revision=preview["revision"],
        actor_id="test",
        choices={"description": str(third.id), "name": str(left.id)},
    )
    assert result == left.id
    with Session(db) as session:
        survivor = session.exec(select(Person)).one()
        assert survivor.description == "Chosen"
        assert survivor.nationality == "DE"
        assert set(survivor.type) == {"director", "actor", "author"}
        assert survivor.urls == ["https://person.example"]
        for model in (ProductionMembership, TextContribution, OrganizationMembership, AwardNomination):
            assert session.exec(select(model)).one().person_id == left.id
        assert all(record.entity_id == left.id for record in session.exec(select(SourceRecord)).all())
        assert session.exec(select(EntitySource)).one().entity_id == left.id
        assert resolve_id(session, "person", alias) == left.id
        assert resolve_id(session, "person", right.id) == left.id
        assert resolve_id(session, "person", third.id) == left.id
        case = session.get(ReconciliationCase, pending.id)
        assert case is not None
        assert case.status == "approved"
    decisions = list_cases(status="approved")
    assert len(decisions) == 2
    assert {case["context"]["decision"]["duplicate"]["record"]["id"] for case in decisions} == set(ids[1:])
    assert count(db, SCD2History) > 0


def test_bulk_people_merge_allows_shared_source_identity_within_selection(db, source) -> None:
    people = save(db, *(Person(name="Same") for _ in range(3)))
    for person in people:
        save(
            db,
            EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id, external_id="same"),
        )
    ids = [person.id for person in people]
    preview = preview_people_merge(ids, target_id=ids[1])
    merge_people(ids, target_id=ids[1], revision=preview["revision"], actor_id="test")
    assert count(db, Person) == 1
    with Session(db) as session:
        mapping = session.exec(select(SourceRecord)).one()
        assert mapping.entity_id == ids[1]
        assert {entry["entity_id"] for entry in mapping.payload["merged_sources"]} == {str(value) for value in ids}


def test_bulk_people_merge_failure_rolls_back_earlier_merges(db, source) -> None:
    left, right, third, outsider = save(
        db,
        Person(id=uuid.UUID(int=1), name="One"),
        Person(id=uuid.UUID(int=2), name="Two", nationality="DE"),
        Person(id=uuid.UUID(int=3), name="Three"),
        Person(name="Other"),
    )
    save(
        db,
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=third.id, external_id="collision"),
        SourceRecord(
            source_id=source.id,
            entity_type=EntityType.PERSON,
            entity_id=outsider.id,
            record_key="id:collision",
            external_id="collision",
        ),
    )
    ids = [left.id, right.id, third.id]
    preview = preview_people_merge(ids, target_id=left.id)
    with pytest.raises(ValueError, match="third entity"):
        merge_people(ids, target_id=left.id, revision=preview["revision"], actor_id="test")
    assert count(db, Person) == 4
    assert count(db, EntityRedirect) == 0
    assert count(db, ReconciliationCase) == 0
    assert count(db, SCD2History) == 0
    assert get_entity_graph(Person, str(left.id))["nationality"] is None


@pytest.mark.parametrize("operation", ["review", "selection"])
def test_session_bound_merge_leaves_graph_history_and_decisions_uncommitted(db, source, operation) -> None:
    left, right = save(db, Person(name="Same"), Person(name="Same", description="Evidence"))
    production = save(db, Production(name="Show"))[0]
    membership = save(db, ProductionMembership(production_id=production.id, person_id=right.id))[0]
    save(db, EntitySource(entity_type=EntityType.PERSON, entity_id=right.id, source_id=source.id))
    case = None
    if operation == "review":
        case = queue_duplicate(EntityType.PERSON, left.id, right.id, reason="Same person")
        preview = preview_case(case.id, target_id=left.id)
    else:
        preview = preview_entity_merge(EntityType.PERSON, [left.id, right.id], target_id=left.id)
    with Session(db) as session:
        if operation == "review":
            assert case is not None
            result = approve_case_in_session(
                session, case.id, revision=preview["revision"], actor_id="test", target_id=left.id
            )
        else:
            result = merge_entities_in_session(
                session,
                EntityType.PERSON,
                [left.id, right.id],
                target_id=left.id,
                revision=preview["revision"],
                actor_id="test",
            )
        assert result == left.id
        assert session.get(Person, right.id) is None
        moved = session.get(ProductionMembership, membership.id)
        assert moved is not None and moved.person_id == left.id
        assert session.exec(select(SCD2History)).all()
        session.rollback()
    assert count(db, Person) == 2
    assert count(db, SourceRecord) == 0
    assert count(db, EntityRedirect) == 0
    assert count(db, SCD2History) == 0
    assert get_entity_graph(Person, str(left.id))["description"] is None
    with Session(db) as session:
        original = session.get(ProductionMembership, membership.id)
        assert original is not None and original.person_id == right.id
        assert all(row.status == "pending" for row in session.exec(select(ReconciliationCase)))


def test_compound_write_returning_to_initial_state_has_no_history(db) -> None:
    person = save(db, Person(name="Name"))[0]
    with Session(db) as session:
        current = session.get(Person, person.id)
        assert current is not None
        writes = EntityWriter(session, "test")
        writes.update(current, {"description": "Temporary"})
        writes.update(current, {"description": None})
        writes.finish()
        session.commit()
    assert count(db, SCD2History) == 0
    assert get_entity_graph(Person, str(person.id))["description"] is None


@pytest.mark.parametrize("change", ["person", "reference", "source"])
def test_bulk_people_merge_rejects_stale_preview(db, source, change) -> None:
    left, right, prod = save(db, Person(name="Same"), Person(name="Same"), Production(name="Show"))
    ids = [left.id, right.id]
    preview = preview_people_merge(ids, target_id=left.id)
    if change == "person":
        with Session(db) as session:
            person = session.get(Person, right.id)
            assert person is not None
            person.description = "Concurrent edit"
            session.add(person)
            session.commit()
    elif change == "reference":
        save(db, ProductionMembership(person_id=right.id, production_id=prod.id))
    else:
        save(db, EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=right.id))
    with pytest.raises(ValueError, match="Data changed"):
        merge_people(ids, target_id=left.id, revision=preview["revision"], actor_id="test")
    assert count(db, Person) == 2
    assert count(db, ReconciliationCase) == 0


def test_bulk_people_merge_validates_selection_and_choices(db) -> None:
    left, right = save(db, Person(name="Left"), Person(name="Right"))
    for ids, target in [
        ([left.id], left.id),
        ([left.id, left.id], left.id),
        ([left.id, right.id], uuid.uuid4()),
        ([left.id, uuid.uuid4()], left.id),
    ]:
        with pytest.raises(ValueError, match=r"Select|no longer exist"):
            preview_people_merge(ids, target_id=target)
    ids = [left.id, right.id]
    preview = preview_people_merge(ids, target_id=left.id)
    for choices in [{"id": str(right.id)}, {"name": str(uuid.uuid4())}]:
        with pytest.raises(ValueError, match="Selected fields"):
            merge_people(ids, target_id=left.id, revision=preview["revision"], actor_id="test", choices=choices)
    assert count(db, Person) == 2
    assert count(db, ReconciliationCase) == 0


def test_reviewed_person_merge_preserves_unselected_names_as_alternatives(db) -> None:
    left, right = save(
        db,
        Person(name="Hans H. Diehl", alt_names=["H. Diehl"]),
        Person(name="Hans Herbert Diehl", alt_names=["Hans H. Diehl"]),
    )
    ids = [left.id, right.id]
    preview = preview_entity_merge(EntityType.PERSON, ids, target_id=left.id)
    merge_entities(
        EntityType.PERSON,
        ids,
        target_id=left.id,
        revision=preview["revision"],
        actor_id="test",
        choices={"name": str(right.id)},
    )
    with Session(db) as session:
        person = session.get(Person, left.id)
        assert person is not None
        assert person.name == "Hans Herbert Diehl"
        assert set(person.alt_names) == {"Hans H. Diehl", "H. Diehl"}


def _management_app(kind: str) -> AppTest:
    return AppTest.from_file(
        str(REVIEW_APP.parent / ("persons.py" if kind == "person" else "texts.py")), default_timeout=10
    ).run()


@pytest.mark.parametrize("people_count", [0, 2])
def test_people_management_loads_once_and_shows_total(db, people_count) -> None:
    people = save(db, *(Person(name=f"Person {index}") for index in range(people_count)))
    if people:
        production = save(db, Production(name="Hamlet"))[0]
        save(db, ProductionMembership(person_id=people[0].id, production_id=production.id))
    statements = []

    def record_statement(_, __, statement, *___: object) -> None:
        if statement.startswith(("SELECT", "WITH")):
            statements.append(statement)

    event.listen(db, "before_cursor_execute", record_statement)
    try:
        app = _management_app("person")
        # Types and nationality load once; the count, page and credits still load on rerun.
        assert len(statements) == (5 if people else 4)
        statements.clear()
        app.run()
    finally:
        event.remove(db, "before_cursor_execute", record_statement)
    assert not app.exception
    assert app.caption[0].value == f"{people_count} Personen insgesamt"
    assert len(statements) == (3 if people else 2)
    if people:
        assert app.dataframe[0].value["Produktionen · Theater"].tolist() == [
            "Hamlet · Theater nicht hinterlegt",
            "",
        ]


def _select_rows(app: AppTest, rows: list[int]) -> AppTest:
    app.session_state[app.dataframe[0].proto.id.rsplit("-", 1)[1]] = {
        "edited_rows": {index: {"Auswahl": index in rows} for index in range(len(app.dataframe[0].value))},
        "added_rows": [],
        "deleted_rows": [],
    }
    return app.run()


def _edit_cell(app: AppTest, row: int, field: str, value: str | None) -> AppTest:
    app.session_state[app.dataframe[0].proto.id.rsplit("-", 1)[1]] = {
        "edited_rows": {row: {field: value}},
        "added_rows": [],
        "deleted_rows": [],
    }
    return app.run()


@pytest.mark.parametrize(
    "kind,model,payload,field,value,expected",
    [
        ("person", Person, {"name": "Person"}, "born", "1980-06", dt.datetime(1980, 6, 1)),
        ("person", Person, {"name": "Person"}, "died", "2020", dt.datetime(2020, 1, 1)),
        ("person", Person, {"name": "Person"}, "nationality", "DE", "DE"),
        ("text", Text, {"title": "Text"}, "published", "2001-02-03", dt.datetime(2001, 2, 3)),
        ("text", Text, {"title": "Text"}, "languages", "de, en", ["de", "en"]),
    ],
)
def test_inline_table_autosaves_simple_fields(db, kind, model, payload, field, value, expected) -> None:
    entity = save(db, model(**payload))[0]
    app = _management_app(kind)
    _edit_cell(app, 0, field, value)
    assert not app.exception and not app.error
    with Session(db) as session:
        saved = session.get(model, entity.id)
        assert saved is not None and getattr(saved, field) == expected
        if field in model.date_fields:
            assert (
                getattr(saved, f"{field}_precision")
                == {
                    "born": "month",
                    "died": "year",
                    "published": "day",
                }[field]
            )
    assert count(db, SCD2History) == 1
    app.run()
    assert count(db, SCD2History) == 1
    _edit_cell(app, 0, field, "")
    assert not app.exception and not app.error
    with Session(db) as session:
        saved = session.get(model, entity.id)
        assert saved is not None and getattr(saved, field) == ([] if field == "languages" else None)
        if field in model.date_fields:
            assert getattr(saved, f"{field}_precision") is None


def test_inline_table_rejects_invalid_dates_and_preserves_selection(db) -> None:
    entity = save(db, Person.model_validate({"name": "Person", "born": "1980"}))[0]
    app = _management_app("person")
    _select_rows(app, [0])
    _edit_cell(app, 0, "born", "invalid")
    assert not app.exception
    assert any("Automatisches Speichern fehlgeschlagen" in error.value for error in app.error)
    with Session(db) as session:
        saved = session.get(Person, entity.id)
        assert saved is not None and saved.born == dt.datetime(1980, 1, 1) and saved.born_precision == "year"
    assert count(db, SCD2History) == 0
    _edit_cell(app, 0, "born", "1980-06")
    assert not app.exception and not app.error
    assert any(button.label == "Save" for button in app.button)


def test_inline_table_column_order_and_readonly_names(db) -> None:
    save(db, Person(name="Person"))
    app = _management_app("person")
    assert list(app.dataframe[0].proto.column_order)[:2] == ["Auswahl", "name"]
    config = json.loads(app.dataframe[0].proto.columns)
    assert config["name"]["disabled"]
    assert not config["born"].get("disabled", False)
    assert config["type"]["disabled"]
    _edit_cell(app, 0, "name", "Not allowed")
    assert not app.exception
    with Session(db) as session:
        assert session.exec(select(Person)).one().name == "Person"


@pytest.mark.parametrize(
    "kind,model,payload",
    [
        ("person", Person, {"name": "Same"}),
        ("text", Text, {"title": "Same"}),
    ],
)
def test_entity_table_merges_without_dialog_when_no_overwrites(db, kind, model, payload) -> None:
    save(db, model(**payload), model(**payload))
    app = _management_app(kind)
    assert not app.exception
    assert app.button(key=f"merge_{kind}").disabled
    assert app.dataframe[0].proto.editing_mode != 0
    _select_rows(app, [0, 1])
    assert not app.button(key=f"merge_{kind}").disabled
    app.button(key=f"merge_{kind}").click().run()
    assert not app.exception and not app.error
    assert count(db, model) == 1
    assert f"merge_preview_{kind}" not in app.session_state
    assert app.button(key=f"merge_{kind}").disabled
    assert not any(button.label == "Zusammenführung speichern" for button in app.button)


def test_organization_table_merge_preserves_tags_and_production(db) -> None:
    _, second = save(db, Organization(name="Theater", tags=["Oper"]), Organization(name="Theater", tags=["Tanz"]))
    production = save(db, Production(name="Play", organization_id=second.id))[0]
    app = AppTest.from_file(str(REVIEW_APP.parent / "organizations.py"), default_timeout=10).run()
    _select_rows(app, [0, 1])
    app.button(key="merge_organization").click().run()
    assert not app.exception and not app.error
    with Session(db) as session:
        survivor = session.exec(select(Organization)).one()
        assert set(survivor.tags) == {"Oper", "Tanz"}
        linked = session.get(Production, production.id)
        assert linked and linked.organization_id == survivor.id


def test_organization_merge_and_undo_preserve_names_and_evidence(db) -> None:
    target, duplicate = save(db, Organization(name="Theater"), Organization(name="Theater"))
    alias = save(
        db,
        OrganizationName.model_validate(
            {
                "organization_id": duplicate.id,
                "name": "Landestheater",
                "kind": "historical",
                "start_date": "1747",
                "end_date": "1850",
                "evidence": "Archiv",
            }
        ),
    )[0]
    preview = preview_entity_merge("organization", [target.id, duplicate.id], target_id=target.id)
    merge_entities(
        "organization", [target.id, duplicate.id], target_id=target.id, revision=preview["revision"], actor_id="editor"
    )
    with Session(db) as session:
        moved = session.get(OrganizationName, alias.id)
        assert moved and moved.organization_id == target.id and moved.evidence == "Archiv"
    token = latest_merge_undo("organization", target.id)
    assert token and token["can_undo"]
    undo_merge(token["id"], actor_id="editor")
    with Session(db) as session:
        restored = session.get(OrganizationName, alias.id)
        assert restored and restored.organization_id == duplicate.id and restored.start_date_precision == "year"


def test_organization_table_merge_rejects_conflicting_quality_assessments(db) -> None:
    now = dt.datetime.now(dt.UTC)
    save(
        db,
        Organization(
            name="Theater", general_verified_at=now, general_verified_by="A", general_verification_evidence="A"
        ),
        Organization(
            name="Theater", general_verified_at=now, general_verified_by="B", general_verification_evidence="B"
        ),
    )
    app = AppTest.from_file(str(REVIEW_APP.parent / "organizations.py"), default_timeout=10).run()
    _select_rows(app, [0, 1])
    app.button(key="merge_organization").click().run()
    assert not app.exception
    assert any("Datenqualitätsprüfungen" in error.value for error in app.error)
    assert count(db, Organization) == 2


@pytest.mark.parametrize("kind,model,label", [("person", Person, "name"), ("text", Text, "title")])
def test_entity_table_conflict_dialog_choices_survivor_and_cancel(db, kind, model, label) -> None:
    records = save(db, model(**{label: "One"}), model(**{label: "Two"}))
    app = _management_app(kind)
    _select_rows(app, [0, 1])
    app.button(key=f"merge_{kind}").click().run()
    assert not app.exception
    assert count(db, model) == 2
    assert next(button for button in app.button if button.label == "Zusammenführung speichern").disabled
    app.selectbox(key=f"merge_survivor_{kind}").select(str(records[1].id)).run()
    assert not app.exception
    preview = app.session_state[f"merge_preview_{kind}"]
    app.selectbox(key=f"merge_choice_{preview['revision']}_{label}").select(str(records[0].id)).run()
    next(button for button in app.button if button.label == "Abbrechen").click().run()
    assert not app.exception
    assert count(db, model) == 2
    assert f"merge_preview_{kind}" not in app.session_state
    app.button(key=f"merge_{kind}").click().run()
    app.selectbox(key=f"merge_survivor_{kind}").select(str(records[1].id)).run()
    preview = app.session_state[f"merge_preview_{kind}"]
    app.selectbox(key=f"merge_choice_{preview['revision']}_{label}").select(str(records[0].id)).run()
    next(button for button in app.button if button.label == "Zusammenführung speichern").click().run()
    assert not app.exception and not app.error
    assert count(db, model) == 1
    with Session(db) as session:
        survivor = session.exec(select(model)).one()
        assert survivor.id == records[1].id and getattr(survivor, label) == "One"


def test_entity_dialog_rejects_stale_sources_and_clears_selection(db, source) -> None:
    people = save(db, Person(name="One"), Person(name="Two"))
    app = _management_app("person")
    _select_rows(app, [0, 1])
    app.button(key="merge_person").click().run()
    preview = app.session_state["merge_preview_person"]
    save(db, EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=people[0].id))
    app.selectbox(key=f"merge_choice_{preview['revision']}_name").select(str(people[0].id)).run()
    next(button for button in app.button if button.label == "Zusammenführung speichern").click().run()
    assert not app.exception
    assert any("Data changed" in error.value for error in app.error)
    assert count(db, Person) == 2
    _select_rows(app, [])
    assert "merge_preview_person" not in app.session_state
    assert app.button(key="merge_person").disabled


def test_text_merge_rewires_productions_contributions_lineages_and_sources(db, source) -> None:
    texts = save(db, Text(title="Same"), Text(title="Same", languages=["de"]), Text(title="Same"))
    author, other, parent, production = save(
        db,
        Person(name="Author"),
        Text(title="Other"),
        Text(title="Source"),
        Production(name="Show"),
    )
    save(db, ProductionText(production_id=production.id, text_id=texts[1].id))
    for text in texts[1:]:
        save(
            db,
            TextContribution(text_id=text.id, person_id=author.id, role="author"),
            TextLineage(source_text_id=text.id, derived_text_id=other.id, relation="adaptation", notes="Keep"),
            TextLineage(source_text_id=parent.id, derived_text_id=text.id, relation="translation"),
            EntitySource(source_id=source.id, entity_type=EntityType.TEXT, entity_id=text.id, external_id=str(text.id)),
        )
    save(db, TextLineage(source_text_id=texts[1].id, derived_text_id=texts[2].id, relation="adaptation"))
    alias = uuid.uuid4()
    save(db, EntityRedirect(entity_type=EntityType.TEXT, old_id=alias, target_id=texts[2].id))
    ids = [text.id for text in texts]
    preview = preview_entity_merge("text", ids, target_id=texts[0].id)
    merge_entities("text", ids, target_id=texts[0].id, revision=preview["revision"], actor_id="test")
    with Session(db) as session:
        assert session.exec(
            select(ProductionText.text_id).where(ProductionText.production_id == production.id)
        ).all() == [texts[0].id]
        assert session.exec(select(TextContribution)).one().text_id == texts[0].id
        lineages = session.exec(select(TextLineage)).all()
        assert len(lineages) == 2
        assert all(lineage.source_text_id != lineage.derived_text_id for lineage in lineages)
        assert {lineage.notes for lineage in lineages} == {"Keep", None}
        assert session.exec(select(EntitySource)).one().entity_id == texts[0].id
        assert all(record.entity_id == texts[0].id for record in session.exec(select(SourceRecord)).all())
        assert resolve_id(session, "text", alias) == texts[0].id
        survivor = session.get(Text, texts[0].id)
        assert survivor is not None and survivor.languages == ["de"]
    assert count(db, Text) == 3
    assert count(db, SCD2History) > 0


def test_text_merge_undo_restores_records_graph_sources_and_redirects(db, source) -> None:
    target, duplicate = save(db, Text(title="Hamlet"), Text(title="Hamlet"))
    author, production = save(db, Person(name="Author"), Production(name="Show"))
    contribution = save(db, TextContribution(text_id=duplicate.id, person_id=author.id, role="author"))[0]
    link = save(db, ProductionText(production_id=production.id, text_id=duplicate.id))[0]
    entity_source = save(
        db,
        EntitySource(source_id=source.id, entity_type=EntityType.TEXT, entity_id=duplicate.id, external_id="dup"),
    )[0]
    alias = save(db, EntityRedirect(entity_type=EntityType.TEXT, old_id=uuid.uuid4(), target_id=duplicate.id))[0]
    preview = preview_entity_merge("text", [target.id, duplicate.id], target_id=target.id)
    merge_entities(
        "text",
        [target.id, duplicate.id],
        target_id=target.id,
        revision=preview["revision"],
        actor_id="editor",
    )
    token = latest_merge_undo("text", target.id)
    assert token and token["can_undo"] and token["entity_ids"] == [str(target.id), str(duplicate.id)]
    assert count(db, Text) == 1

    undo_merge(token["id"], actor_id="editor")

    with Session(db) as session:
        assert session.get(Text, target.id) is not None
        assert session.get(Text, duplicate.id) is not None
        restored_contribution = session.get(TextContribution, contribution.id)
        restored_link = session.get(ProductionText, link.id)
        restored_source = session.get(EntitySource, entity_source.id)
        restored_alias = session.exec(select(EntityRedirect).where(EntityRedirect.old_id == alias.old_id)).one()
        assert restored_contribution and restored_contribution.text_id == duplicate.id
        assert restored_link and restored_link.text_id == duplicate.id
        assert restored_source and restored_source.entity_id == duplicate.id
        assert restored_alias.target_id == duplicate.id
        assert session.exec(select(MergeUndo)).one().undone_at is not None
        assert session.exec(select(ReconciliationCase)).one().status == "rejected"


def test_text_merge_undo_rejects_intervening_edit(db) -> None:
    target, duplicate = save(db, Text(title="Hamlet"), Text(title="Hamlet"))
    preview = preview_entity_merge("text", [target.id, duplicate.id], target_id=target.id)
    merge_entities(
        "text",
        [target.id, duplicate.id],
        target_id=target.id,
        revision=preview["revision"],
        actor_id="editor",
    )
    with Session(db) as session:
        row = session.get(Text, target.id)
        assert row is not None
        row.subtitle = "Edited later"
        session.add(row)
        session.commit()
    token = latest_merge_undo("text", target.id)
    assert token and not token["can_undo"]
    with pytest.raises(ValueError, match="changed after the merge"):
        undo_merge(token["id"], actor_id="editor")
    with Session(db) as session:
        assert session.get(Text, target.id) is not None
        undo = session.get(MergeUndo, uuid.UUID(token["id"]))
        assert undo and undo.undone_at is None


def test_text_merge_undo_restores_private_library_graph(db) -> None:
    user = save(db, User(username="reader", display_name="Reader"))[0]
    target, duplicate = save(db, Text(title="Hamlet"), Text(title="Hamlet"))
    target_entry, duplicate_entry, playlist = save(
        db,
        LibraryEntry(user_id=user.id, text_id=target.id, rating=5, review="Target"),
        LibraryEntry(user_id=user.id, text_id=duplicate.id, want_to_see=True, review="Duplicate"),
        Playlist(user_id=user.id, name="Reading list"),
    )
    visit, item = save(
        db,
        LibraryVisit(entry_id=duplicate_entry.id, kind="read"),
        PlaylistItem(playlist_id=playlist.id, entry_id=duplicate_entry.id),
    )
    preview = preview_entity_merge("text", [target.id, duplicate.id], target_id=target.id)
    merge_entities(
        "text",
        [target.id, duplicate.id],
        target_id=target.id,
        revision=preview["revision"],
        actor_id="editor",
    )
    token = latest_merge_undo("text", target.id)
    assert token

    undo_merge(token["id"], actor_id="editor")

    with Session(db) as session:
        restored_target = session.get(LibraryEntry, target_entry.id)
        restored_duplicate = session.get(LibraryEntry, duplicate_entry.id)
        assert restored_target and (restored_target.rating, restored_target.review) == (5, "Target")
        assert restored_duplicate and restored_duplicate.text_id == duplicate.id
        assert restored_duplicate.want_to_see and restored_duplicate.review == "Duplicate"
        restored_visit = session.get(LibraryVisit, visit.id)
        restored_item = session.get(PlaylistItem, item.id)
        assert restored_visit and restored_visit.entry_id == duplicate_entry.id
        assert restored_item and restored_item.entry_id == duplicate_entry.id


def test_quick_text_batch_requires_exact_authors_and_undos_atomically(db) -> None:
    author = save(db, Person(name="Author"))[0]
    targets = save(
        db,
        Text(title="One"),
        Text(title="One"),
        Text(title="Two"),
        Text(title="Two"),
        Text(title="Ambiguous"),
        Text(title="Ambiguous"),
    )
    for text in targets:
        save(db, TextContribution(text_id=text.id, person_id=author.id, role="author"))
    queue_duplicate("text", targets[0].id, targets[1].id, reason="Same text")
    queue_duplicate("text", targets[2].id, targets[3].id, reason="Same text")
    unsafe = queue_duplicate("text", targets[4].id, targets[5].id, reason="Check authors")
    with Session(db) as session:
        session.delete(session.exec(select(TextContribution).where(TextContribution.text_id == targets[5].id)).one())
        session.commit()

    plans = quick_text_merge_cases()
    assert {plan["title"] for plan in plans} == {"One", "Two"}
    tokens = approve_quick_text_merges(plans, actor_id="editor")
    assert count(db, Text) == 4
    assert len(tokens) == 2

    undo_merge_batch(tokens, actor_id="editor")
    assert count(db, Text) == 6
    with Session(db) as session:
        unsafe_case = session.get(ReconciliationCase, unsafe.id)
        assert unsafe_case and unsafe_case.status == "pending"
        assert all(
            case.status == "rejected" for case in session.exec(select(ReconciliationCase)).all() if case.id != unsafe.id
        )


@pytest.mark.parametrize("kind,model,label", [("person", Person, "name"), ("text", Text, "title")])
def test_table_merge_requires_all_conflict_choices(db, kind, model, label) -> None:
    entities = save(db, model(**{label: "One"}), model(**{label: "Two"}))
    ids = [entity.id for entity in entities]
    preview = preview_entity_merge(kind, ids)
    with pytest.raises(ValueError, match="every conflicting field"):
        merge_entities(kind, ids, target_id=preview["target_id"], revision=preview["revision"], actor_id="test")
    assert count(db, model) == 2
    assert count(db, ReconciliationCase) == 0


def test_review_includes_all_sources_in_their_entity_tab(db) -> None:
    sources = save(db, Source(name="theapolis.de"), Source(name="Other"))
    for source in sources:
        propose_record("person", {"name": source.name}, source_id=source.id, external_id="1")
    app = AppTest.from_file(str(REVIEW_APP), default_timeout=10)
    app.session_state["reconciliation_tab"] = "Personen (2)"
    app.run()
    assert not app.exception
    assert "Weitere Prüffälle" not in [tab.label for tab in app.tabs]
    assert "Personen (2)" in [tab.label for tab in app.tabs]
    review_selector = next(box for box in app.selectbox if box.label == "Prüffall auswählen")
    assert len(review_selector.options) == 2
    assert any("Other" in option for option in review_selector.options)
    assert any("theapolis.de" in option for option in review_selector.options)


@pytest.mark.parametrize("record_url", ["https://example.org/person/123", None])
def test_review_source_links_prefer_record_url_then_source_website(db, record_url) -> None:
    (source,) = save(db, Source(name="Example", base_url="https://example.org"))
    propose_record(
        "person", {"name": "Example Person"}, source_id=source.id, external_id="123", external_url=record_url
    )

    app = AppTest.from_file(str(REVIEW_APP), default_timeout=10)
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()

    assert not app.exception
    assert [button.proto.url for button in app.get("link_button")] == [record_url or source.base_url]


def test_review_target_links_use_source_record_url_over_homepage(db) -> None:
    source, person = save(db, Source(name="Example", base_url="https://example.org"), Person(name="Known"))
    save(
        db,
        EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id),
        SourceRecord(
            source_id=source.id,
            entity_type=EntityType.PERSON,
            record_key="1",
            entity_id=person.id,
            external_url="https://example.org/person/1",
        ),
    )
    case = propose_record("person", {"name": "Known"}, source_id=source.id, external_id="2")
    links = preview_case(case.id, target_id=person.id)["sources"]["left"]
    assert links == [{"name": "Example", "url": "https://example.org/person/1"}]


def test_text_review_links_source_productions_instead_of_theapolis_homepage(db) -> None:
    source, left, right = save(
        db, Source(name="theapolis.de", base_url="https://www.theapolis.de"), Text(title="Alles"), Text(title="Alles")
    )
    base = "https://www2.theapolis.de/de/produktionen"
    save(
        db,
        EntitySource(source_id=source.id, entity_type=EntityType.TEXT, entity_id=left.id),
        *[
            SourceRecord(
                source_id=source.id, entity_type=EntityType.TEXT, entity_id=work.id, record_key=f"work:production:{key}"
            )
            for work, key in [(left, "32697"), (left, "91945"), (right, "87921")]
        ],
        SourceRecord(
            source_id=source.id,
            entity_type=EntityType.TEXT,
            entity_id=right.id,
            record_key="work:direct",
            external_url="https://example.org/work",
        ),
    )
    for path in ["32697-alles", "91945-alles-3", "87921-alles-4", "123-alles"]:
        (production,) = save(db, Production(name="Alles"))
        save(
            db,
            ProductionText(production_id=production.id, text_id=left.id),
            SourceRecord(
                source_id=source.id,
                entity_type=EntityType.PRODUCTION,
                entity_id=production.id,
                record_key=f"id:{path.split('-')[0]}",
                external_url=f"{base}/{path}",
            ),
        )
    queue_duplicate("text", left.id, right.id, reason="Compare work records")

    app = AppTest.from_file(str(REVIEW_APP), default_timeout=10)
    app.session_state["reconciliation_tab"] = "Texte (1)"
    app.run()

    assert not app.exception
    expected = {("theapolis.de · Produktion", f"{base}/32697-alles"), ("theapolis.de", "https://example.org/work")}
    links = {(button.proto.label, button.proto.url) for button in app.get("link_button")}
    assert expected <= links <= expected | {("theapolis.de · Produktion", f"{base}/91945-alles-3")}


def test_production_conflict_header_links_both_sources() -> None:
    app = AppTest.from_string(
        "from frontend.management.reconciliation import _header\n"
        "_header({"
        "'target': {'id': '00000000-0000-0000-0000-000000000001', 'label': 'Existing', "
        "'sources': [{'source': 'Archive', 'url': 'https://archive.example/123'}]},"
        "'incoming_label': 'Incoming', 'source': {'name': 'Upload', 'url': 'https://theatre.example/456'},"
        "'captured_at': None"
        "})"
    ).run()

    assert not app.exception
    assert [button.proto.url for button in app.get("link_button")] == [
        "https://archive.example/123",
        "https://theatre.example/456",
    ]


@pytest.mark.parametrize(
    "kind,model,label,date",
    [
        ("person", Person, "name", "born"),
        ("text", Text, "title", "published"),
    ],
)
def test_table_merge_refines_compatible_dates_without_conflicts(db, kind, model, label, date) -> None:
    entities = save(
        db, model.model_validate({label: "Same", date: "1980"}), model.model_validate({label: "Same", date: "1980-06"})
    )
    ids = [entity.id for entity in entities]
    preview = preview_entity_merge(kind, ids)
    assert not any(field["conflict"] for field in preview["fields"])
    merge_entities(kind, ids, target_id=preview["target_id"], revision=preview["revision"], actor_id="test")
    with Session(db) as session:
        survivor = session.exec(select(model)).one()
        assert getattr(survivor, date) == dt.datetime(1980, 6, 1)
        assert getattr(survivor, f"{date}_precision") == "month"


def test_text_table_merge_rejects_stale_reference_atomically(db) -> None:
    texts = save(db, Text(title="Same"), Text(title="Same"))
    ids = [text.id for text in texts]
    preview = preview_entity_merge("text", ids)
    (concurrent,) = save(db, Production(name="Concurrent"))
    save(db, ProductionText(production_id=concurrent.id, text_id=texts[1].id))
    with pytest.raises(ValueError, match="Data changed"):
        merge_entities("text", ids, target_id=preview["target_id"], revision=preview["revision"], actor_id="test")
    assert count(db, Text) == 2
    assert count(db, SCD2History) == 0


def test_merges_deduplicate_shared_production_texts(db) -> None:
    first, second, third = save(db, Text(title="Same"), Text(title="Same"), Text(title="Other"))
    prod_a, prod_b = save(db, Production(name="Show"), Production(name="Show"))
    save(
        db,
        ProductionText(production_id=prod_a.id, text_id=first.id),
        ProductionText(production_id=prod_a.id, text_id=second.id),
        ProductionText(production_id=prod_b.id, text_id=first.id),
        ProductionText(production_id=prod_b.id, text_id=third.id),
    )
    text_preview = preview_entity_merge("text", [first.id, second.id], target_id=first.id)
    merge_entities(
        "text", [first.id, second.id], target_id=first.id, revision=text_preview["revision"], actor_id="test"
    )
    approve(queue_duplicate("production", prod_a.id, prod_b.id, reason="Manual"))
    with Session(db) as session:
        links = session.exec(select(ProductionText).where(ProductionText.production_id == prod_a.id)).all()
        assert {link.text_id for link in links} == {first.id, third.id}
        assert len(links) == 2
