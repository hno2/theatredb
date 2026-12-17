"""Synchronize venue names supplied by legacy organization imports."""

from typing import TYPE_CHECKING

from sqlmodel import select

from backend.models import Organization, Performance, Production, Venue

if TYPE_CHECKING:
    from backend.writes import EntityWriter


def include_performance_date(writer: EntityWriter, performance: Performance) -> None:
    """Keep the production schedule in sync with an explicitly linked venue."""
    production = writer.session.get(Production, performance.production_id)
    if production is None:
        raise ValueError("Produktion existiert nicht.")
    if writer.session.get(Venue, performance.venue_id) is None:
        raise ValueError("Spielstätte existiert nicht.")
    if performance.date not in production.performance_dates:
        writer.update(production, {"performance_dates": sorted([*production.performance_dates, performance.date])})


def import_venues(
    writer: EntityWriter, organization: Organization, incoming: dict[str, int | None]
) -> tuple[bool, bool]:
    """Create missing venues and fill empty capacities; never overwrite conflicting edits."""
    existing: dict[str, list[Venue]] = {}
    for venue in writer.session.exec(select(Venue).where(Venue.organization_id == organization.id)):
        existing.setdefault(venue.name, []).append(venue)
    changed = conflict = False
    for name, capacity in incoming.items():
        matches = existing.get(name, [])
        if not matches:
            writer.create(Venue, {"organization_id": organization.id, "name": name, "capacity": capacity})
            changed = True
        elif len(matches) > 1:
            conflict = True
        elif matches[0].capacity is None and capacity is not None:
            changed = writer.update(matches[0], {"capacity": capacity}) or changed
        elif capacity is not None and matches[0].capacity != capacity:
            conflict = True
    return changed, conflict
