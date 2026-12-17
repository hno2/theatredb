from sqlmodel import SQLModel

from backend.models import Organization, Venue
from frontend.management.uifactory import render_sqlmodel_crud

VENUE_FIELDS = {
    "name": {"label": "Name"},
    "capacity": {"label": "Plätze"},
    "street_address": {"label": "Straße und Hausnummer"},
    "postal_code": {"label": "Postleitzahl"},
    "address_locality": {"label": "Ort"},
    "address_country": {"label": "Land"},
    "latitude": {"label": "Breitengrad"},
    "longitude": {"label": "Längengrad"},
}


def venue_labels(venues: list[SQLModel]) -> dict[str, str]:
    """Distinguish similarly named venues in selection controls."""
    return {
        str(venue.id): f"{venue.name} · {venue.address_locality or 'Ort unbekannt'} [{str(venue.id)[:8]}]"
        for venue in venues
        if isinstance(venue, Venue)
    }


def main() -> None:
    """Manage physical venues separately from organizations' business addresses."""
    render_sqlmodel_crud(
        model_cls=Venue,
        title="Spielstätten",
        field_overrides={
            **VENUE_FIELDS,
            "organization_id": {
                "kind": "fk_select",
                "fk_model": Organization,
                "fk_display": "name",
                "label": "Betreibende Organisation",
            },
        },
    )


if __name__ == "__main__":
    main()
