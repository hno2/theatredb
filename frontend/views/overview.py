from itertools import starmap
from typing import cast
from urllib.parse import urlencode

import pandas as pd
import pydeck as pdk
import streamlit as st
from pydeck.data_utils import compute_view

from backend.entity_management import (
    count_entities_many,
    list_matching_entities,
    organization_coverage,
    verified_organization_filter,
)
from backend.focus import entity_filter
from backend.models import Award, Organization, Person, Production, Source, Text
from backend.reconciliation import stable_digest
from frontend.focus import focused
from frontend.i18n import gettext_text as _
from frontend.views.helpers import has_coordinates, theatre_city
from frontend.views.settings import render_verified_toggle, theatre_filter_link_params, verified_only


def organization_data(organizations: list[Organization]) -> pd.DataFrame:
    """Prepare directory records, including organizations without coordinates."""
    filter_params = theatre_filter_link_params()
    return pd.DataFrame(
        [
            {
                "id": str(org.id),
                "name": org.name,
                "city": theatre_city(org.name, org.address_locality),
                "country": (org.address_country or "").strip(),
                "lat": org.latitude,
                "lon": org.longitude,
                "detail": f"detail?{urlencode({'kind': 'organization', 'id': str(org.id), **filter_params}, doseq=True)}",
            }
            for org in organizations
        ],
        columns=["id", "name", "city", "country", "lat", "lon", "detail"],
    )


def theater_map(data: pd.DataFrame, *, selection_hint: bool = True) -> pdk.Deck:
    """Build a selectable map with a stable layer ID for Streamlit selections."""
    view = compute_view(data[["lon", "lat"]])
    view.zoom = min(cast(float, view.zoom) - 1, 11)
    return pdk.Deck(
        map_style=None,
        initial_view_state=view,
        layers=[
            pdk.Layer(
                "ScatterplotLayer",
                id="theaters",
                data=data.drop(columns="detail")
                .sort_values((["draw_order"] if "draw_order" in data.columns else []) + ["name", "id"], kind="stable")
                .to_dict("records"),
                get_position="[lon, lat]",
                get_fill_color="color" if "color" in data.columns else [29, 92, 74, 210],
                get_line_color=[255, 255, 255],
                get_radius="radius" if "radius" in data.columns else 650,
                # Pydeck treats unquoted strings as JavaScript expressions, not unit names.
                radius_units='"pixels"' if "radius" in data.columns else '"meters"',
                radius_min_pixels=5,
                radius_max_pixels=14,
                get_line_width=1,
                line_width_units='"pixels"',
                line_width_min_pixels=1,
                stroked=True,
                pickable=True,
                auto_highlight=True,
                parameters={"depthCompare": "always"},
            ),
        ],
        tooltip={"text": "{name}\n{city}" + ("\n" + _("Click to show the detail link.") if selection_hint else "")},
    )


def render_location_links(data: pd.DataFrame, entity_id: str) -> None:
    """Show every theatre at the selected point, ignoring stale selections."""
    selected_data = data[data["id"] == entity_id]
    if not selected_data.empty:
        position = selected_data.iloc[0]
        at_location = cast(pd.DataFrame, data[(data["lat"] == position["lat"]) & (data["lon"] == position["lon"])])
        if len(at_location) > 1:
            st.caption(_("{count} entries at this location").format(count=len(at_location)))
        for theater in at_location.to_dict("records"):
            with st.container(border=True):
                st.text(theater["name"])
                st.caption(" · ".join(part for part in (theater["city"], theater["country"]) if part))
                st.page_link(
                    "views/detail.py",
                    label=_("View theatre"),
                    icon=":material/arrow_forward:",
                    query_params={"kind": "organization", "id": theater["id"], **theatre_filter_link_params()},
                )


def _render_theatre_search(only_verified: bool, total: int) -> None:
    search = st.text_input(
        _("Search by theatre, city or country"),
        placeholder=_("For example: Burgtheater, Berlin or Austria"),
        type="search",
        live="500ms",
    ).strip()
    render_verified_toggle("_map_verified_only")
    filters = (verified_organization_filter(),) if only_verified else ()
    if focused():
        filters += (entity_filter(Organization),)
    data = organization_data(list_matching_entities(Organization, search, filters=filters))
    positions = data[["lat", "lon"]].itertuples(index=False, name=None)
    visible = data.take([index for index, valid in enumerate(starmap(has_coordinates, positions)) if valid])

    st.caption(
        _("{total} results · {visible} on the map. Click a point and follow the link to open the theatre.").format(
            total=len(data), visible=len(visible)
        )
    )
    if not visible.empty:
        event = st.pydeck_chart(
            theater_map(visible),
            key=f"theater_map_{stable_digest([search, only_verified])}",
            on_select="rerun",
            selection_mode="single-object",
            height=480,
            alt=_("Locations of matching theatres and organizations"),
        )
        selected = event["selection"].get("objects", {}).get("theaters", [])
        if selected:
            render_location_links(visible, selected[0]["id"])
    elif data.empty:
        if only_verified:
            st.info(_("No verified theatres found. Change your search or disable “Verified theatres only”."))
        else:
            st.info(_("No theatres found. Try another search term."))
    else:
        st.info(_("These results have no valid coordinates yet. Use the directory below."))

    st.subheader(_("Theatre directory"))
    st.caption(_("Results without a map position are also shown. Select “View” to open an entry."))
    if not data.empty:
        st.dataframe(
            data[["name", "city", "country", "detail"]],
            hide_index=True,
            column_config={
                "name": st.column_config.TextColumn(_("Theatre / organization"), width="large"),
                "city": _("City"),
                "country": _("Country"),
                "detail": st.column_config.LinkColumn(_("Entry"), display_text=_("View")),
            },
            alt=_("Matching theatres with city and entry link"),
        )
    elif not total and not only_verified:
        st.info(_("No theatres recorded yet. Entries will appear here and on the map."))


def render_overview() -> None:
    """Render the entry point to the theatre database."""
    st.title(_("Who played what, when, where."))
    st.markdown(
        _(
            "Abendzettel records productions at theatres in the German-speaking world: "
            "who directed, who was on stage, which text it was based on, "
            "and where each piece of information comes from."
        )
    )

    only_verified = verified_only()
    total, positioned, places, top = organization_coverage(verified_only=only_verified, focused=focused())
    counts = count_entities_many(Production, Person, Text, Award, Source, focused=focused())

    st.space("small")
    metrics = [
        (_("Theatres & organizations"), total, _("Theatres and organizations matching the selected setting.")),
        (_("Cities"), places, _("Cities of displayed theatres and organizations; missing cities are excluded.")),
        (
            _("Productions"),
            counts[Production],
            _("All productions recorded in the database.") if not focused() else None,
        ),
        (_("People"), counts[Person], _("All people recorded in the database.") if not focused() else None),
    ]
    for column, (label, value, help_text) in zip(st.columns(4), metrics, strict=True):
        column.metric(label, f"{value:,}".replace(",", "."), help=help_text)
    st.caption(
        _(
            "Recorded data · {texts} texts · {awards} awards · {sources} sources. "
            "This is not a complete survey of the theatre landscape."
        ).format(
            texts=f"{counts[Text]:,}".replace(",", "."),
            awards=f"{counts[Award]:,}".replace(",", "."),
            sources=f"{counts[Source]:,}".replace(",", "."),
        )
    )
    st.divider()

    st.subheader(_("Find theatres"))
    _render_theatre_search(only_verified, total)

    coverage_column, cities_column = st.columns(2, gap="large")
    with coverage_column:
        st.markdown(_("#### What the map shows"))
        st.write(
            _(
                "Each point represents a recorded organization with valid coordinates. "
                "Several theatres can share a location."
            )
        )
        coverage = positioned / total if total else 0
        st.progress(coverage, text=_("{coverage} of entries with a map position").format(coverage=f"{coverage:.0%}"))
        st.caption(
            _("{count} entries without valid coordinates remain available in the directory.").format(
                count=total - positioned
            )
        )
    with cities_column:
        st.markdown(_("#### Cities with many entries"))
        if top:
            top_cities = pd.DataFrame(
                [(" · ".join(filter(None, (city, country))), count) for city, country, count in top],
                columns=[_("City"), _("Entries")],
            )
            st.bar_chart(
                top_cities,
                x=_("City"),
                y=_("Entries"),
                horizontal=True,
                height=220,
                sort="-" + _("Entries"),
            )
            st.caption(_("Based on the selected setting, independently of the search."))
        else:
            st.caption(_("No cities recorded yet."))

    st.divider()
    st.caption(
        _(
            "The database is growing. Missing information does not mean there is no connection. "
            "Detail pages show the current information about theatres, productions and participants."
        )
    )


if __name__ == "__main__":
    render_overview()
