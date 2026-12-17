import pytest
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from backend import entity_management
from backend.models import EntitySource, EntityType, Organization, Person, Production, ProductionMembership, Source


def test_count_entities_many_uses_one_query(monkeypatch) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Person(name="Alex"), Person(name="Sam"), Production(name="Hamlet"), Source(name="Archive")])
        session.commit()

    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))

    assert entity_management.count_entities_many(Person, Production, Source) == {
        Person: 2,
        Production: 1,
        Source: 1,
    }
    assert len(queries) == 1
    assert entity_management.count_entities_many(Person) == {Person: 2}
    assert len(queries) == 2
    engine.dispose()


@pytest.mark.parametrize("person_count", [1, 20, 40])
def test_graph_batches_relationships_and_sources_without_changing_shape(monkeypatch, person_count) -> None:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    theatre = Organization(name="Theatre")
    production = Production(name="Hamlet", organization_id=theatre.id)
    source = Source(name="Archive")
    with Session(engine) as session:
        session.add_all([theatre, production, source])
        for index in range(person_count):
            person = Person(name=f"Person {index}")
            session.add_all(
                [
                    person,
                    ProductionMembership(production_id=production.id, person_id=person.id),
                    EntitySource(source_id=source.id, entity_type=EntityType.PERSON, entity_id=person.id),
                ]
            )
        session.commit()
        production_id = production.id
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    with Session(engine) as session:
        row = session.get(Production, production_id)
        assert row is not None
        expected = entity_management._serialize_entity_graph(row)
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    actual = entity_management.get_entity_graph(Production, str(production_id))
    assert actual == expected
    assert len(queries) <= 20
    assert all(credit["person"]["sources"] for credit in actual["memberships"])
    engine.dispose()


def test_name_page_counts_only_selected_people_and_keeps_distinct_productions(monkeypatch) -> None:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    first, second = Person(name="A"), Person(name="B")
    production = Production(name="Hamlet")
    with Session(engine) as session:
        session.add_all(
            [
                first,
                second,
                production,
                ProductionMembership(person_id=second.id, production_id=production.id, role_name="actor"),
                ProductionMembership(person_id=second.id, production_id=production.id, role_name="director"),
            ]
        )
        session.commit()
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    rows, total = entity_management.catalog_page(Person, "", [], limit=1, offset=1, sort_by="name", descending=False)
    assert total == 2
    assert [(row["name"], row["production_count"]) for row in rows] == [("B", 1)]
    assert entity_management.catalog_page(Person, "", [], limit=1, offset=2, sort_by="name") == ([], 2)
    engine.dispose()
