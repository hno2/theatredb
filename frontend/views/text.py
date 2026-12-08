"""Public text page: version details, personal actions, and where the work is staged."""

from __future__ import annotations

import datetime as dt
import uuid
from html import escape
from typing import Literal

import pandas as pd
import streamlit as st
from sqlmodel import col, select

from backend import library
from backend.config import LINEAGE_LABELS, TEXT_GENRES, canonical_role, role_label
from backend.focus import entity_filter
from backend.models import Person
from backend.texts import inherited_text_authors
from backend.user_management import get_session
from frontend.focus import focused
from frontend.i18n import gettext_text as _
from frontend.i18n import localized_field
from frontend.management.filters import filter_panel, render_active_filters, render_sort
from frontend.public_data import public_cache
from frontend.views.helpers import (
    entity_anchor,
    entity_link,
    entity_url,
    has_coordinates,
    render_entity_title,
    render_tags,
    theatre_city,
    theatre_label,
)
from frontend.views.mentions import render_description
from frontend.views.organization import (
    THEATRE_PRODUCTION_SORTS,
    domain_date_label,
    production_card_heading,
    render_production_card_content,
)
from frontend.views.overview import theater_map
from frontend.views.personal import render_actions
from frontend.views.staging_hover import staging_hover

STATUS = {
    "upcoming": (":material/event_upcoming:", "Upcoming premiere"),
    "recent": (":material/new_releases:", "Recent premiere"),
    "past": (":material/history:", "Previous production"),
    "unknown": ("", "Date unknown"),
}
STAGING_PAGE_SIZE = 10
STATUS_COLORS: dict[str, tuple[Literal["blue", "green", "gray"], list[int]]] = {
    "upcoming": ("blue", [36, 100, 190, 230]),
    "recent": ("green", [29, 92, 74, 230]),
    "past": ("gray", [145, 145, 145, 190]),
    "unknown": ("gray", [145, 145, 145, 190]),
}

RIGHTS_FIELDS = {
    "is_free_for_school_amateur_play": "Available for school / amateur theatre",
    "is_novel_or_film_material": "Novel / film material",
    "released_for_udse": "Released for UDSE",
    "has_role_book": "Role book available",
    "foreign_rights": "Foreign rights",
}


def author_links(data: dict) -> list[str]:
    """Keep author links prominent and deduplicate repeated credits by person."""
    authors = {
        str(person["id"]): person["name"]
        for credit in data.get("contributions") or []
        if canonical_role(credit.get("role")) == "author"
        and (person := credit.get("person") or {}).get("id")
        and person.get("name")
    }
    return [entity_anchor(name, "person", person_id, path="detail") for person_id, name in authors.items()]


@public_cache
def source_author_links(text_id: str) -> list[tuple[str, str]]:
    """Load authors credited on predecessor texts, without duplicating credits."""
    with get_session() as session:
        authors = inherited_text_authors(session, uuid.UUID(text_id))
        if focused():
            allowed = set(
                session.exec(
                    select(Person.id).where(
                        col(Person.id).in_([person_id for person_id, _ in authors]), entity_filter(Person)
                    )
                )
            )
            authors = [(person_id, name) for person_id, name in authors if person_id in allowed]
        return [(str(person_id), name) for person_id, name in authors]


def cast_range(data: dict, field: str = "total_cast") -> str:
    """Format exact, bounded, or open cast counts without inventing missing limits."""
    low, high = data.get(f"{field}_min"), data.get(f"{field}_max")
    if low is not None and high is not None:
        return str(low) if low == high else f"{low}-{high}"
    if low is not None:
        return _("at least {count}").format(count=low)
    if high is not None:
        return _("up to {count}").format(count=high)
    return ""


def text_badges(data: dict) -> list[str]:
    """Summarize casting and audience facts for detail and catalog."""
    facts = []
    if cast := cast_range(data):
        facts.append(_("{count} roles").format(count=cast))
    if (age := data.get("suggested_min_age")) is not None:
        facts.append(_("Ages {age}+").format(age=age))
    return facts


def stagings(text_id: str | uuid.UUID) -> list[dict]:
    """Productions of the whole work family (translations/adaptations, not "based on")."""
    return _stagings(uuid.UUID(str(text_id)), dt.datetime.now(dt.UTC).date())


@public_cache
def _stagings(text_id: uuid.UUID, today: dt.date) -> list[dict]:
    with get_session() as session:
        return library.stagings(session, text_id, today=today, focused=focused())


def _render_staging(row: dict, text_title: str = "") -> None:
    where = theatre_label(row["theatre"] or "", row["city"])
    parts = ['<article class="production-card">', production_card_heading(where or row["name"], str(row["id"]))]
    if where and row["name"].strip().casefold() != text_title.strip().casefold():
        parts.append(f'<p class="production-card-meta">{escape(row["name"])}</p>')
    label = row["premiere"] if row["status"] != "unknown" else _("Date unknown")
    color = STATUS_COLORS[row["status"]][0]
    parts.append(f'<span class="production-card-premiere {color}">{escape(label)}</span></article>')
    render_production_card_content(str(row["id"]), "".join(parts), row.get("card_tags"))


def render_stagings(rows: list[dict], *, only_current: bool = False) -> None:
    """Premiere-based hints; never claims an actual performance date."""
    shown = [row for row in rows if row["status"] in {"upcoming", "recent"}] if only_current else rows
    if not shown:
        st.caption(_("No upcoming or recent premieres recorded.") if only_current else _("No productions recorded."))
        return
    for status, (icon, label) in STATUS.items():
        group = [row for row in shown if row["status"] == status]
        if not group:
            continue
        st.markdown(f"#### {icon} {_(label)}".strip())
        for row in group:
            _render_staging(row)
    st.caption(_("Premiere dates, not confirmed performances. Check the theatre's schedule."))


def _render_staging_map(rows: list[dict], text_id: str, highlighted: str | None = None, *, diary: bool = False) -> None:
    locations: dict[str, dict] = {}
    priority = {status: index for index, status in enumerate(STATUS)}
    for row in sorted(rows, key=lambda row: row["start"].isoformat() if row.get("start") else "", reverse=True):
        if row.get("organization_id"):
            entity_id = str(row["organization_id"])
            if entity_id not in locations or priority[row["status"]] < priority[locations[entity_id]["status"]]:
                locations[entity_id] = row
    points = [
        {
            "id": entity_id,
            "name": row["theatre"],
            "city": theatre_city(row["theatre"], row["city"]),
            "country": row.get("country") or "",
            "lat": row["latitude"],
            "lon": row["longitude"],
            "color": [255, 170, 0, 255] if entity_id == highlighted else STATUS_COLORS[row["status"]][1],
            "radius": 11 if entity_id == highlighted else 7,
            "draw_order": draw_order,
            "detail": entity_url("organization", entity_id, path="detail"),
        }
        for draw_order, (entity_id, row) in enumerate(
            sorted(
                locations.items(),
                key=lambda item: (
                    item[0] == highlighted,
                    item[1]["start"].isoformat() if item[1].get("start") else "",
                ),
            )
        )
        if has_coordinates(row.get("latitude"), row.get("longitude"))
    ]
    st.markdown("#### Besuchte Theater" if diary else f"#### {_('Locations')}")
    if points:
        frame = pd.DataFrame(points)
        st.pydeck_chart(
            theater_map(frame, selection_hint=False),
            key=f"text_map_{text_id}",
            height=380,
            alt="Theater im gefilterten Tagebuch" if diary else _("Theatres with recorded productions of this work"),
        )
        selected = next((point for point in points if point["id"] == highlighted), None)
        st.caption(
            _("Highlighted theatre: {name}").format(name=selected["name"])
            if selected
            else _("Hover or focus a card to highlight its theatre.")
        )
        if diary:
            st.caption(f"{len(points)} von {len(locations)} Theatern verortet.")
        else:
            with st.container(horizontal=True, gap="small"):
                for status, label in [
                    ("upcoming", _("Upcoming premiere")),
                    ("recent", _("Recent premiere")),
                    ("past", _("Past / undated")),
                ]:
                    st.badge(label, color=STATUS_COLORS[status][0])
            st.caption(
                _("{mapped} of {total} theatres located. Includes past productions, not a current schedule.").format(
                    mapped=len(points), total=len(locations)
                )
            )
    else:
        st.caption(_("No theatre coordinates recorded yet."))
    if not diary:
        st.caption(_("All recorded theatres, independent of list filters."))
    st.caption(_("Theatre locations, not confirmed performance venues."))


def _load_more_stagings(key: str) -> None:
    st.session_state[key] += STAGING_PAGE_SIZE


@st.fragment
def _render_staging_browser(rows: list[dict], text_id: str, text_title: str = "") -> None:
    prefix = f"text_stagings_{text_id}"
    keys = {_("Premiere status"): f"{prefix}_status", _("Theatres"): f"{prefix}_theatres", _("City"): f"{prefix}_city"}
    theatres = {
        str(row["organization_id"]): theatre_label(row["theatre"] or "", row["city"])
        for row in rows
        if row.get("organization_id")
    }
    toolbar = st.container(horizontal=True, vertical_alignment="top", gap="medium")
    with toolbar, filter_panel(f"{prefix}_filters", len(keys)) as grid:
        with grid.cell():
            statuses = st.multiselect(
                _("Premiere status"),
                list(STATUS),
                format_func=lambda value: _(STATUS[value][1]),
                key=keys[_("Premiere status")],
            )
        with grid.cell():
            selected_theatres = st.multiselect(
                _("Theatres"),
                sorted(theatres, key=theatres.__getitem__),
                format_func=theatres.__getitem__,
                key=keys[_("Theatres")],
            )
        with grid.cell():
            cities = st.multiselect(
                _("City"), sorted({row["city"] for row in rows if row["city"]}), key=keys[_("City")]
            )
        active = {
            label: (
                [_(STATUS[value][1]) for value in selected]
                if label == _("Premiere status")
                else [theatres[value] for value in selected]
                if label == _("Theatres")
                else selected
            )
            for label, selected in zip(keys, (statuses, selected_theatres, cities), strict=True)
            if selected
        }
    with toolbar:
        sort_by, descending = render_sort(
            THEATRE_PRODUCTION_SORTS,
            key=f"{prefix}_sort",
            label_visibility="collapsed",
        )
    matching = [
        row
        for row in rows
        if (not statuses or row["status"] in statuses)
        and (not selected_theatres or str(row.get("organization_id")) in selected_theatres)
        and (not cities or row["city"] in cities)
    ]
    ordered = sorted(matching, key=lambda row: (row["name"].casefold(), str(row["id"])), reverse=descending)
    if sort_by == "premiere":
        ordered.sort(key=lambda row: row["start"] or dt.datetime.min, reverse=descending)
        ordered.sort(key=lambda row: row["start"] is None)
    query = (statuses, selected_theatres, cities, sort_by, descending)
    limit_key = f"{prefix}_limit"
    if st.session_state.get(f"{prefix}_query") != query:
        st.session_state[f"{prefix}_query"] = query
        st.session_state[limit_key] = STAGING_PAGE_SIZE
        st.session_state[f"{prefix}_hover_location"] = None
    limit = st.session_state[limit_key]
    resets = {label: {keys[label]: []} for label in active}
    render_active_filters(
        active,
        resets,
        key=prefix,
        count=_("Showing {shown} of {total} productions").format(shown=min(limit, len(ordered)), total=len(ordered)),
    )
    highlighted = staging_hover(ordered[:limit], key=f"{prefix}_hover")
    grid = st.grid(2, min_column_width=300, gap="large")
    with grid.cell():
        if not ordered:
            st.caption(_("No productions for these filters."))
        for row in ordered[:limit]:
            _render_staging(row, text_title)
        if len(ordered) > limit:
            st.button(
                _("Load more"),
                key=f"{prefix}_more",
                icon=":material/expand_more:",
                on_click=_load_more_stagings,
                args=(limit_key,),
            )
        st.caption(_("Premiere dates, not confirmed performances. Check the theatre's schedule."))
    with grid.cell():
        _render_staging_map(rows, text_id, highlighted)


def _render_text_details(data: dict) -> None:
    counts = [
        (label, value)
        for field, label in [("total_cast", _("Total roles")), ("women", _("Women")), ("men", _("Men"))]
        if (value := cast_range(data, field))
    ]
    note = localized_field(data, "cast_note")
    if counts or note:
        with st.container(border=True):
            st.subheader(_("Cast requirements"), anchor=False)
            if counts:
                for column, (label, value) in zip(st.columns(len(counts)), counts, strict=True):
                    column.metric(label, value)
            if note:
                st.markdown(note)
    render_tags(list(dict.fromkeys([*(data.get("genre_labels") or []), *(data.get("keywords") or [])])))
    rights = [(label, data[field]) for field, label in RIGHTS_FIELDS.items() if data.get(field) is not None]
    notes = [
        (_("School / amateur theatre"), data.get("school_amateur_note")),
        (_("Foreign rights"), data.get("foreign_rights_note")),
        (_("Translations"), localized_field(data, "translations_note")),
    ]
    if rights or any(note for _, note in notes):
        with st.expander(_("Rights & material"), type="compact"):
            for label, value in rights:
                st.text(f"{_(label)}: {_('Yes') if value else _('No')}")
            for label, note in notes:
                if note:
                    st.markdown(f"**{label}**")
                    st.markdown(note)


def _render_text_connections(data: dict) -> None:
    if variants := sorted({row["title"] for row in data.get("titles") or [] if row["title"] != data["title"]}):
        st.subheader(_("Other titles"))
        for variant in variants:
            st.text(variant)
    for contribution in data.get("contributions") or []:
        if canonical_role(contribution.get("role")) == "author":
            continue
        person = contribution.get("person") or {}
        if person.get("id"):
            st.caption(role_label(contribution.get("role")) or "Mitwirkung")
            entity_link(person["name"], "person", person["id"])
    for lineage in data.get("lineages_as_derived") or []:
        if source := lineage.get("source_text"):
            st.caption(LINEAGE_LABELS.get(lineage.get("relation") or "", "Bezug") + " von")
            entity_link(source["title"], "text", source["id"])


def render_text_page(data: dict) -> None:
    """Show one text version publicly."""
    render_entity_title(data["title"], "text", data.get("id"))
    if authors := author_links(data):
        st.markdown(f"<h3>{' · '.join(authors)}</h3>", unsafe_allow_html=True)
    direct_ids = {
        str(person["id"])
        for credit in data.get("contributions") or []
        if canonical_role(credit.get("role")) == "author" and (person := credit.get("person") or {}).get("id")
    }
    original_authors = [
        entity_anchor(name, "person", person_id, path="detail")
        for person_id, name in source_author_links(str(data["id"]))
        if person_id not in direct_ids
    ]
    if original_authors:
        st.markdown(f"Vorlage: {' · '.join(original_authors)}", unsafe_allow_html=True)
    if subtitle := localized_field(data, "subtitle"):
        st.markdown(subtitle)
    genre = data.get("genre") or ""
    facts = [
        TEXT_GENRES.get(genre, genre),
        ", ".join(data.get("languages") or []),
        _("created {date}").format(date=domain_date_label(data, "created")) if data.get("created") else None,
        domain_date_label(data, "published") if data.get("published") else None,
    ]
    if metadata := " · ".join(filter(None, facts)):
        st.text(metadata)
    render_tags(text_badges(data))
    rows = stagings(data["id"])
    render_actions(
        "text",
        data["id"],
        {str(row["id"]): " · ".join(filter(None, (row["name"], row["theatre"], row["premiere"]))) for row in rows},
    )
    if description := localized_field(data, "description"):
        st.subheader(_("Description"))
        render_description(description, "text", data.get("id"))
    _render_text_details(data)
    _render_text_connections(data)
    st.subheader(_("Where is this text staged?"))
    if rows:
        _render_staging_browser(rows, data["id"], data["title"])
    else:
        render_stagings(rows)
