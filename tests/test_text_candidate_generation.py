from collections.abc import Iterator
from typing import TypeVar

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, SQLModel, create_engine, select

from backend import user_management
from backend.models import Person, ReconciliationCase, Text, TextContribution
from backend.reconciliation import find_candidates
from backend.text_identity import evaluate_candidate_generation, synthetic_text_identity_fixtures

Entity = TypeVar("Entity", bound=SQLModel)


@pytest.fixture
def db(monkeypatch, tmp_path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{tmp_path / 'text-candidates.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    yield engine
    engine.dispose()


def save[Entity: SQLModel](db: Engine, *entities: Entity) -> tuple[Entity, ...]:
    with Session(db) as session:
        session.add_all(entities)
        session.commit()
        for entity in entities:
            session.refresh(entity)
    return entities


@pytest.mark.parametrize("common_prefix", [False, True])
def test_candidates_escape_250_row_title_crowding(db, common_prefix) -> None:
    people = save(db, *(Person(name=f"Candidate Author {index}") for index in range(251)))
    titles = (
        [f"Common prefix family {index:04d}" for index in range(251)] if common_prefix else ["The Common Work"] * 251
    )
    works = save(db, *(Text(title=title) for title in titles))
    save(
        db,
        *(
            TextContribution(text_id=work.id, person_id=person.id, role="author")
            for work, person in zip(works, people, strict=True)
        ),
    )

    incoming_title = "Common prefix family 0250" if common_prefix else "Common Work"
    candidates = find_candidates(
        "text",
        {"title": incoming_title},
        context={"authors": ["Candidate Author 250"]},
    )
    target = next(candidate for candidate in candidates if candidate["id"] == str(works[-1].id))

    assert len(candidates) <= 400
    assert target["rank"] == 1
    assert target["recommendation"] == "strong"
    assert target["confidence_band"] == "high"
    assert target["safe_to_confirm"] is True
    assert target["score_components"]["author_match"] == 20
    assert target["hard_conflicts"] == []
    with Session(db) as session:
        assert session.exec(select(ReconciliationCase)).all() == []


def test_candidate_explains_hard_author_conflict(db) -> None:
    incoming_author, existing_author = save(db, Person(name="Incoming Author"), Person(name="Existing Author"))
    work = save(db, Text(title="Shared Work"))[0]
    save(db, TextContribution(text_id=work.id, person_id=existing_author.id, role="author"))

    candidate = find_candidates(
        "text",
        {"title": "Shared Work"},
        context={"authors": [incoming_author.name]},
    )[0]

    assert candidate["conflicts"] == ["Abweichende Autoren"]
    assert candidate["hard_conflicts"] == ["Abweichende Autoren"]
    assert candidate["recommendation"] == "review"
    assert candidate["confidence_band"] == "low"
    assert candidate["safe_to_confirm"] is False
    assert candidate["score_components"]["hard_conflict_penalty"] == -100


def test_candidate_benchmark_uses_deterministic_crowded_fixtures() -> None:
    records, probes = synthetic_text_identity_fixtures(size=251)

    def finder(incoming, context):
        requested_authors = set(context["authors"])
        return [
            {"id": record["id"]}
            for record in records
            if set(record["authors"]) == requested_authors
            and (record["title"] == incoming["title"] or record["title"].replace("The ", "", 1) == incoming["title"])
        ]

    assert (records, probes) == synthetic_text_identity_fixtures(size=251)
    report = evaluate_candidate_generation(probes, finder, cutoff=20)
    assert report["recall"] == 1
    assert report["precision"] == 1
    assert report["mean_reciprocal_rank"] == 1
