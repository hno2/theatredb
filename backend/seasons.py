"""Explicit theatre season assignments, independent of production credits."""

import datetime as dt
from uuid import UUID

from sqlmodel import Session, col, select

from backend.date_precision import DatePrecision, date_interval, intervals_overlap
from backend.models import Organization, OrganizationSeason, Person, Production, SeasonPerson, SeasonProduction
from backend.scd2 import add_scd2_event, add_scd2_events
from backend.search_normalization import configure_search, manual_search


def create_season(session: Session, organization_id: UUID, year: int, *, actor_id: str | None) -> None:
    """Persist an empty season so it remains available to editors."""
    _validate(session, organization_id, year, actor_id)
    existing = session.exec(
        select(OrganizationSeason).where(
            OrganizationSeason.organization_id == organization_id, OrganizationSeason.season_start_year == year
        )
    ).one_or_none()
    if existing is None:
        _record(
            session, OrganizationSeason(organization_id=organization_id, season_start_year=year), "insert", actor_id
        )


def season_years(session: Session, organization_id: UUID) -> set[int]:
    """List created seasons and seasons already present in assignments."""
    return {
        year
        for model in (OrganizationSeason, SeasonPerson, SeasonProduction)
        for year in session.exec(select(model.season_start_year).where(model.organization_id == organization_id))
    }


def season_entries(session: Session, organization_id: UUID) -> tuple[list[dict], list[dict]]:
    """Return season entries with their current linked names."""
    people = session.exec(
        select(SeasonPerson, Person.name)
        .join(Person, col(Person.id) == col(SeasonPerson.person_id))
        .where(SeasonPerson.organization_id == organization_id)
        .order_by(col(SeasonPerson.season_start_year).desc(), col(Person.name), col(Person.id))
    ).all()
    productions = session.exec(
        select(SeasonProduction, Production.name, Production.premiere, Organization.name)
        .join(Production, col(Production.id) == col(SeasonProduction.production_id))
        .outerjoin(Organization, col(Organization.id) == col(Production.organization_id))
        .where(SeasonProduction.organization_id == organization_id)
        .order_by(col(SeasonProduction.season_start_year).desc(), col(Production.name), col(Production.id))
    ).all()
    return (
        [{**row.model_dump(mode="json"), "name": name} for row, name in people],
        [
            {
                **row.model_dump(mode="json"),
                "name": name,
                "premiere": premiere.isoformat() if premiere else None,
                "theatre": theatre,
            }
            for row, name, premiere, theatre in productions
        ],
    )


def search_people(session: Session, query: str) -> list[Person]:
    """Find a bounded set of existing people."""
    if len(query.strip()) < 2:
        return []
    query = query.strip()
    configure_search(session, query)
    match, rank = manual_search(Person, col(Person.name), query)
    return list(
        session.exec(select(Person).where(match).order_by(rank, col(Person.name), col(Person.id)).limit(50)).all()
    )


def search_productions(session: Session, query: str) -> list[tuple]:
    """Find productions across theatres, including co-productions."""
    if len(query.strip()) < 2:
        return []
    query = query.strip()
    configure_search(session, query)
    match, rank = manual_search(Production, col(Production.name), query)
    return list(
        session.exec(
            select(Production, Organization.name)
            .outerjoin(Organization, col(Organization.id) == col(Production.organization_id))
            .where(match)
            .order_by(rank, col(Production.name), col(Production.id))
            .limit(50)
        ).all()
    )


def matching_premieres(session: Session, organization_id: UUID, year: int) -> list[Production]:
    """Find unassigned premieres whose precision intervals overlap September to August."""
    if isinstance(year, bool) or not 1000 <= year <= 9998:
        raise ValueError("Spielzeit muss ein vierstelliges Startjahr haben.")
    season = (dt.datetime(year, 9, 1), dt.datetime(year + 1, 9, 1))
    assigned = select(SeasonProduction.production_id).where(
        SeasonProduction.organization_id == organization_id, SeasonProduction.season_start_year == year
    )
    candidates = session.exec(
        select(Production)
        .where(
            Production.organization_id == organization_id,
            col(Production.premiere) >= dt.datetime(year, 1, 1),
            col(Production.premiere) < season[1],
            col(Production.id).not_in(assigned),
        )
        .order_by(col(Production.premiere), col(Production.name), col(Production.id))
    ).all()
    return [
        production
        for production in candidates
        if production.premiere is not None
        and intervals_overlap(
            date_interval(production.premiere, production.premiere_precision or DatePrecision.MINUTE), season
        )
    ]


def add_matching_premieres(session: Session, organization_id: UUID, year: int, *, actor_id: str | None) -> int:
    """Add matching premieres atomically without overwriting existing assignments."""
    _validate(session, organization_id, year, actor_id)
    rows = [
        SeasonProduction(
            organization_id=organization_id,
            production_id=production.id,
            season_start_year=year,
            kind="premiere",
            date=production.premiere.date()
            if production.premiere and production.premiere_precision in {DatePrecision.DAY, DatePrecision.MINUTE}
            else None,
        )
        for production in matching_premieres(session, organization_id, year)
    ]
    session.add_all(rows)
    add_scd2_events(session, inserted=rows, updated=[], actor_id=actor_id)
    return len(rows)


def save_person(
    session: Session,
    organization_id: UUID,
    person_id: UUID,
    year: int,
    *,
    ensemble: bool,
    functions: list[str],
    actor_id: str | None,
) -> None:
    """Create or edit one season person, preserving separate production credits."""
    _validate(session, organization_id, year, actor_id)
    if session.get(Person, person_id) is None:
        raise ValueError("Person nicht gefunden.")
    functions = list(dict.fromkeys(value.strip() for value in functions if value.strip()))
    if not ensemble and not functions:
        raise ValueError("Ensemble oder mindestens eine Funktion angeben.")
    row = session.exec(
        select(SeasonPerson).where(
            SeasonPerson.organization_id == organization_id,
            SeasonPerson.person_id == person_id,
            SeasonPerson.season_start_year == year,
        )
    ).one_or_none()
    operation = "update" if row else "insert"
    if row is None:
        row = SeasonPerson(organization_id=organization_id, person_id=person_id, season_start_year=year)
    row.ensemble = ensemble
    row.functions = functions
    _record(session, row, operation, actor_id)


def save_production(
    session: Session,
    organization_id: UUID,
    production_id: UUID,
    year: int,
    *,
    kind: str,
    date: dt.date | None,
    actor_id: str | None,
) -> None:
    """Create or edit one season programme entry without changing its original premiere."""
    _validate(session, organization_id, year, actor_id)
    if session.get(Production, production_id) is None:
        raise ValueError("Produktion nicht gefunden.")
    if kind not in {"premiere", "revival"}:
        raise ValueError("Ungültige Programm-Kategorie.")
    row = session.exec(
        select(SeasonProduction).where(
            SeasonProduction.organization_id == organization_id,
            SeasonProduction.production_id == production_id,
            SeasonProduction.season_start_year == year,
        )
    ).one_or_none()
    operation = "update" if row else "insert"
    if row is None:
        row = SeasonProduction(
            organization_id=organization_id, production_id=production_id, season_start_year=year, kind=kind
        )
    row.kind = kind
    row.date = date
    _record(session, row, operation, actor_id)


def remove_entry(
    session: Session,
    model: type[SeasonPerson | SeasonProduction],
    row_id: UUID,
    *,
    organization_id: UUID,
    actor_id: str | None,
) -> None:
    """Remove a season assignment, not the linked person or production."""
    if not actor_id:
        raise PermissionError("Bitte anmelden.")
    row = session.get(model, row_id)
    if row is None or row.organization_id != organization_id:
        raise ValueError("Spielzeiteintrag nicht gefunden.")
    _record(session, row, "delete", actor_id)
    session.delete(row)


def _validate(session: Session, organization_id: UUID, year: int, actor_id: str | None) -> None:
    if not actor_id:
        raise PermissionError("Bitte anmelden.")
    if isinstance(year, bool) or not 1000 <= year <= 9998:
        raise ValueError("Spielzeit muss ein vierstelliges Startjahr haben.")
    if session.get(Organization, organization_id) is None:
        raise ValueError("Theater nicht gefunden.")


def _record(
    session: Session, row: OrganizationSeason | SeasonPerson | SeasonProduction, operation: str, actor_id: str | None
) -> None:
    session.add(row)
    add_scd2_event(
        session,
        entity_name=type(row).__name__.lower(),
        entity_id=str(row.id),
        operation=operation,
        snapshot=row.model_dump(mode="json"),
        actor_id=actor_id,
    )
