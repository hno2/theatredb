import math
from uuid import UUID

import streamlit as st

from backend.data_quality import QUALITY_FIELDS
from backend.entity_management import get_unique_field_values, update_entity
from backend.locations import GeocodeError, geocode_address
from backend.models import (
    EntityType,
    Organization,
    OrganizationMembership,
    OrganizationName,
    OrganizationVenue,
    Person,
    Venue,
)
from frontend.auth import principal
from frontend.management.authority import render_authority_panel
from frontend.management.filters import field_value_options
from frontend.management.quality import render_quality_editor
from frontend.management.seasons import current_season_count, render_season_editor
from frontend.management.uifactory import render_sqlmodel_crud
from frontend.management.venues import VENUE_FIELDS, venue_labels
from frontend.views.catalog_map import location_map


def _selected(row: dict) -> None:
    render_authority_panel(EntityType.ORGANIZATION, row, expanded=False)


def _address(row: dict) -> str:
    return ", ".join(
        str(value).strip()
        for value in (
            row.get("street_address"),
            f"{row.get('postal_code') or ''} {row.get('address_locality') or ''}".strip(),
            row.get("address_country"),
        )
        if value is not None and str(value).strip()
    )


def _distance_km(first: dict, second: dict) -> float:
    lat1, lon1 = math.radians(float(first["lat"])), math.radians(float(first["lon"]))
    lat2, lon2 = math.radians(float(second["lat"])), math.radians(float(second["lon"]))
    haversine = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0088 * 2 * math.asin(min(1, math.sqrt(haversine)))


def render_location(row: dict) -> None:
    """Render address search and explicit coordinate review for one organization."""
    organization_id = UUID(str(row["id"]))
    key = f"location_{organization_id}"
    address_key = f"{key}_address"
    results_key = f"{key}_results"
    if address_key not in st.session_state:
        st.session_state[address_key] = _address(row)

    address_column, search_column = st.columns([4, 1], vertical_alignment="bottom")
    address = address_column.text_input("Adresse", key=address_key)
    if search_column.button("Adresse geocodieren", key=f"{key}_search", type="primary", disabled=not address.strip()):
        try:
            st.session_state[results_key] = geocode_address(address)
        except (GeocodeError, ValueError) as exc:
            st.error(str(exc))
            st.session_state[results_key] = []

    results = st.session_state.get(results_key, [])
    if not results:
        st.info("Keine Geocoding-Treffer.")
        return

    labels = [f"{index + 1}. {result['display_name']}" for index, result in enumerate(results)]
    selected = st.radio("Treffer", labels, key=f"{key}_result")
    index = labels.index(selected)
    candidate = results[index]

    existing = None
    try:
        existing_lat = float(row["latitude"])
        existing_lon = float(row["longitude"])
        if (
            math.isfinite(existing_lat)
            and math.isfinite(existing_lon)
            and -90 <= existing_lat <= 90
            and -180 <= existing_lon <= 180
        ):
            existing = {"lat": existing_lat, "lon": existing_lon}
    except KeyError, TypeError, ValueError:
        pass

    points = [{"name": "Geocoding-Treffer", "lat": candidate["lat"], "lon": candidate["lon"], "color": "#d97706"}]
    if existing:
        points.insert(
            0, {"name": "Gespeicherter Standort", "lat": existing["lat"], "lon": existing["lon"], "color": "#1d5c4a"}
        )
    location_map(points, key=f"{key}_map", height=380, zoom=12, label="Standortvergleich")

    if existing:
        st.metric("Abweichung vom gespeicherten Standort", f"{_distance_km(existing, candidate):.1f} km")
        st.caption("Gespeichert: orange = Geocoding-Treffer, grün = bisheriger Standort.")
    else:
        st.caption("Noch kein Standort gespeichert.")

    st.caption(f"Geocoding-Ergebnis: {candidate['display_name']}")
    if st.button("Koordinaten übernehmen", key=f"{key}_apply", type="primary"):
        editor = principal()
        update_entity(
            Organization,
            entity_id=str(organization_id),
            payload={"latitude": candidate["lat"], "longitude": candidate["lon"]},
            actor_id=str(editor.id) if editor else None,
        )
        st.session_state["_flash"] = "Standortkoordinaten gespeichert."
        st.rerun()


def main() -> None:
    """Render organization management page."""
    types = field_value_options(Organization, "type")
    tags = field_value_options(Organization, "tags")
    render_sqlmodel_crud(
        model_cls=Organization,
        merge_kind="organization",
        field_overrides={
            **{field: {"exclude": True} for field in QUALITY_FIELDS},
            "latitude": {"exclude": True},  # TODO: Should be added by geocoding, but currently is not
            "longitude": {"exclude": True},
            "type": {
                "kind": "free_choice",
                "label": "Typ",
                "options": types if types is not None else get_unique_field_values(Organization, "type"),
            },
            "tags": {
                "kind": "multiselect",
                "label": "Schlagworte",
                "options": tags if tags is not None else get_unique_field_values(Organization, "tags"),
            },
            "venues": {"exclude": True},
        },
        selected_callback=_selected,
        tabbed_relations=True,
        edit_tab_label="Allgemein",
        leading_tabs=[
            ("Aktuelle Spielzeit", render_season_editor, current_season_count),
            ("Location", render_location, None),
        ],
        trailing_tabs=[("Datenqualität", render_quality_editor, None)],
        inline_relations=[
            {
                "model": Venue,
                "fk_field": "organization_id",
                "title": "Betriebene Spielstätten",
                "order_by": "name",
                "field_overrides": VENUE_FIELDS,
            },
            {
                "model": OrganizationVenue,
                "fk_field": "organization_id",
                "title": "Genutzte Spielstätten",
                "caption": "Die Zuordnung belegt für sich genommen keine einzelne Vorstellung.",
                "field_overrides": {
                    "venue_id": {
                        "kind": "fk_select",
                        "fk_model": Venue,
                        "fk_display": "name",
                        "fk_labels": venue_labels,
                        "label": "Spielstätte",
                    },
                },
            },
            {
                "model": OrganizationName,
                "fk_field": "organization_id",
                "title": "Weitere Namen",
                "order_by": "name",
                "field_overrides": {
                    "name": {"label": "Name"},
                    "kind": {
                        "kind": "choice",
                        "label": "Namensart",
                        "options": ["alternative", "historical"],
                        "option_labels": {
                            "alternative": "Alternativname / Abkürzung",
                            "historical": "Historischer Name",
                        },
                    },
                    "start_date": {"label": "Gültig ab"},
                    "end_date": {"label": "Gültig bis"},
                    "evidence": {"label": "Quelle / Beleg"},
                },
            },
            {
                "model": OrganizationMembership,
                "fk_field": "organization_id",
                "title": "Leitung & Menschen",
                "order_by": "role",
                "editable_table": True,
                "fk_autocreate": {
                    "person_id": {
                        "payload_field": "name",
                        "infer_type_from": "role",
                    }
                },
                "field_overrides": {
                    "person_id": {
                        "kind": "fk_select",
                        "fk_model": Person,
                        "fk_display": "name",
                        "label": "Person",
                    },
                    "role": {"label": "Rolle"},
                },
            },
        ],
    )


if __name__ == "__main__":
    main()
