from collections.abc import Sequence

import pytest
from sqlalchemy.sql import ColumnElement
from sqlmodel import Session, SQLModel, create_engine
from streamlit.testing.v1 import AppTest

from backend import entity_management
from backend.models import Organization
from frontend import public_data


def test_homepage_public_reads_cache_aggregates_and_initial_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    monkeypatch.setattr(public_data.user_management, "_get_engine", lambda: engine)
    calls = {"coverage": 0, "counts": 0}
    directory_queries: list[str] = []

    def coverage(
        *, verified_only: bool, focused: bool
    ) -> tuple[int, int, int, list[tuple[str, str, int]]]:
        calls["coverage"] += 1
        return (1, 1, 1, [("Berlin", "Deutschland", 1)])

    def counts(*models: type[SQLModel], focused: bool) -> dict[type[SQLModel], int]:
        calls["counts"] += 1
        return dict(zip(models, (1, 2, 3, 4, 5), strict=True))

    def directory(
        model: type[Organization], search: str, *, filters: Sequence[ColumnElement[bool]] = ()
    ) -> list[Organization]:
        directory_queries.append(search)
        return [
            Organization(
                name="Example Theatre",
                address_locality="Berlin",
                address_country="Deutschland",
                latitude=52.5,
                longitude=13.4,
            )
        ]

    monkeypatch.setattr(entity_management, "organization_coverage", coverage)
    monkeypatch.setattr(entity_management, "count_entities_many", counts)
    monkeypatch.setattr(entity_management, "list_matching_entities", directory)
    public_data.homepage_organization_coverage.clear()
    public_data.homepage_entity_counts.clear()
    public_data._homepage_initial_organization_records.clear()

    app = AppTest.from_string(
        """
from frontend.public_data import (
    homepage_entity_counts,
    homepage_organization_coverage,
    homepage_organization_records,
)
from backend.models import Production
homepage_organization_coverage(True)
homepage_organization_coverage(True)
assert homepage_entity_counts()[Production] == 1
assert homepage_entity_counts()[Production] == 1
homepage_organization_records("", True)
homepage_organization_records("", True)
homepage_organization_records("Berlin", True)
homepage_organization_records("Berlin", True)
"""
    ).run()

    assert not app.exception
    assert calls == {"coverage": 1, "counts": 1}
    assert directory_queries == ["", "Berlin", "Berlin"]

    app.run()
    assert not app.exception
    assert calls == {"coverage": 1, "counts": 1}
    assert directory_queries == ["", "Berlin", "Berlin", "Berlin", "Berlin"]

    with Session(engine) as session:
        session.commit()
    app.run()
    assert not app.exception
    assert calls == {"coverage": 2, "counts": 2}
    assert directory_queries[-3:] == ["", "Berlin", "Berlin"]

    app.session_state["focus"] = True
    app.run()
    assert not app.exception
    assert calls == {"coverage": 3, "counts": 3}
    assert directory_queries[-3:] == ["", "Berlin", "Berlin"]
    engine.dispose()
