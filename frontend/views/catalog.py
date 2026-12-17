import datetime as dt
import math
from collections.abc import Sequence
from html import escape
from math import ceil
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy.sql import ColumnElement
from sqlmodel import col

from backend.config import TEXT_GENRES
from backend.entity_management import (
    CatalogModel,
    catalog_summary,
    verified_organization_filter,
)
from backend.models import Organization, Person, Production, Text
from backend.search import SearchError, parse_search
from backend.taxonomy import FACETS, LAYER_LABELS
from frontend.focus import focused
from frontend.i18n import gettext_text
from frontend.management.filters import field_value_options, render_active_filters, render_filter_section, render_sort
from frontend.management.uifactory import _FieldUI
from frontend.public_data import (
    catalog_page,
    catalog_suggestions,
    catalog_text_families_page,
    catalog_theatre_locations,
    public_cache,
    public_facet_options,
)
from frontend.views.catalog_map import parse_bbox, theatre_map
from frontend.views.helpers import entity_anchor, entity_link, has_coordinates, render_tags, theatre_city
from frontend.views.organization import _PRODUCTION_CARD_CSS, parse_date, render_production_card
from frontend.views.settings import verified_only
from frontend.views.staging_hover import staging_hover
from frontend.views.text import render_text_family_card

PAGE_SIZE = 12
UPCOMING_PAGE_SIZE = 6

# Sort field -> (label, default descending); non-production catalogs rank by production count under "premiere".
CATALOG_SORTS: dict[str, dict[Literal["name", "premiere"], tuple[str, bool]]] = {
    "production": {"premiere": ("Premiere", True), "name": ("Name", False)},
    "organization": {"premiere": ("Anzahl der Produktionen", True), "name": ("Name", False)},
    "person": {"premiere": ("Anzahl der Produktionen", True), "name": ("Name", False)},
    "text": {"premiere": ("Anzahl der Produktionen", True), "name": ("Titel", False)},
}

CATALOG_ROUTES = {
    "organization": "theater",
    "production": "produktionen",
    "person": "personen",
    "text": "texte",
}
CATALOGS: dict[str, tuple[CatalogModel, str, str, str, list[_FieldUI]]] = {
    "organization": (
        Organization,
        "Theater",
        "Bühnen und Ensembles nach Ort und Profil entdecken.",
        "Theater nach Land",
        [
            _FieldUI("address_locality", "Ort", "str", True),
            _FieldUI("address_country", "Land", "str", True),
            _FieldUI("founded", "Gründung", "domain_date", True),
        ],
    ),
    "production": (
        Production,
        "Produktionen",
        "Premieren und Inszenierungen im Theaterarchiv finden.",
        "Premieren pro Jahr",
        [
            _FieldUI("organization_id", "Theater", "fk_select", True, fk_model=Organization),
            _FieldUI("premiere", "Premiere", "domain_date", True),
        ],
    ),
    "person": (
        Person,
        "Personen",
        "Menschen auf und hinter der Bühne entdecken.",
        "Personen nach Nationalität",
        [
            _FieldUI("type", "Tätigkeit", "str", True),
            _FieldUI("born", "Geburt", "domain_date", True),
        ],
    ),
    "text": (
        Text,
        "Texte",
        "Stücke und andere Vorlagen für Inszenierungen finden.",
        "Texte nach Gattung",
        [
            _FieldUI("genre", "Gattung", "str", True, options=list(TEXT_GENRES), option_labels=TEXT_GENRES),
            _FieldUI("languages", "Sprachcode (z. B. de)", "str", True),
            _FieldUI("published", "Veröffentlichung", "domain_date", True),
            _FieldUI("total_cast", "Besetzung gesamt", "cast_range", True),
            _FieldUI("women", "Frauenrollen", "cast_range", True),
            _FieldUI("men", "Männerrollen", "cast_range", True),
            _FieldUI("suggested_min_age", "Mindestalter", "int", True),
            _FieldUI("keywords", "Schlagworte", "tags", True),
            _FieldUI("genre_labels", "Gattungsdetails", "tags", True),
            _FieldUI("is_free_for_school_amateur_play", "Für Schul- / Amateurtheater verfügbar", "bool", True),
            _FieldUI("is_novel_or_film_material", "Roman- / Filmstoff", "bool", True),
            _FieldUI("released_for_udse", "Für UDSE freigegeben", "bool", True),
            _FieldUI("has_role_book", "Rollenbuch vorhanden", "bool", True),
            _FieldUI("foreign_rights", "Auslandsrechte", "bool", True),
        ],
    ),
}


@public_cache
def _summary(kind: str) -> list[tuple[str, int]]:
    return catalog_summary(CATALOGS[kind][0], "", [], focused=focused())


@public_cache
def _facet_fields() -> list[_FieldUI]:
    options = public_facet_options()
    return [
        _FieldUI(
            f"tag_{facet}",
            f"{LAYER_LABELS[FACETS[facet][0]]}: {FACETS[facet][1]}",
            "facet",
            True,
            options=[code for code, _ in values],
            option_labels=dict(values),
        )
        for facet, values in options.items()
    ]


def _extra_filter_fields(kind: str) -> list[_FieldUI]:
    if kind not in {"organization", "production"}:
        return []
    tags = _FieldUI("tags", "Schlagworte", "tags", True)
    if kind == "production":
        facets = _facet_fields()
        return facets if field_value_options(Production, "tags") == [] else [tags, *facets]
    return [tags]


def _render_entry(kind: str, entry: dict, *, highlight_terms: Sequence[str] = ()) -> None:
    if kind == "production":
        render_production_card(entry)
        return
    if kind == "text":
        render_text_family_card(entry, highlight_terms=highlight_terms)
        return
    title = entry["name"]
    if kind == "organization":
        anchor = entity_anchor(title, kind, entry["id"], path="detail")
        count = entry["production_count"]
        theatre_meta = " · ".join(
            filter(
                None,
                (
                    f"{count} {'Produktion' if count == 1 else 'Produktionen'}",
                    theatre_city(title, entry.get("address_locality")),
                    entry.get("address_country"),
                ),
            )
        )
        with st.container(key=f"theatre-card-{entry['id']}"):
            st.html(
                _PRODUCTION_CARD_CSS
                + f'<article class="production-card"><div class="production-card-title"><h4>{anchor}</h4>'
                + '<span class="production-card-chevron" aria-hidden="true">&#8250;</span></div>'
                + f'<p class="production-card-meta">{escape(theatre_meta)}</p></article>'
            )
            render_tags(entry.get("tags") or [])
        return
    st.markdown(entity_anchor(title, kind, entry["id"], path="detail"), unsafe_allow_html=True)
    meta: list[str | None]
    count = entry["production_count"]
    meta = [f"{count} {'Produktion' if count == 1 else 'Produktionen'}"]
    if kind == "person":
        meta.extend((entry.get("nationality"), ", ".join(entry.get("type") or [])))
    st.text(" · ".join(filter(None, meta)), width="stretch")


def _render_summary(kind: str, chart_title: str, data: list[tuple[str, int]]) -> None:
    if not data:
        return
    with st.container(border=True):
        st.subheader(chart_title, anchor=False)
        st.caption("Alle Treffer mit erfassten Angaben" if kind == "production" else "Häufigste erfasste Angaben")
        if kind == "text":
            data = [(TEXT_GENRES.get(label, label), count) for label, count in data]
        frame = pd.DataFrame(data, columns=["Gruppe", "Anzahl"])
        group = (
            alt.X("Gruppe:O", title=None, sort=None)
            if kind == "production"
            else alt.Y(
                "Gruppe:N",
                title=None,
                sort="-x",
            )
        )
        count = alt.Y("Anzahl:Q") if kind == "production" else alt.X("Anzahl:Q")
        chart = alt.Chart(frame).mark_bar().encode(group, count, tooltip=["Gruppe:N", "Anzahl:Q"])
        st.altair_chart(chart, height=235, alt=chart_title)


def _render_suggestions(kind: str, suggestions: list[tuple[str, str]]) -> None:
    if suggestions:
        st.caption("Suchvorschläge · Eintrag direkt öffnen")
        with st.container(horizontal=True, gap="small"):
            for label, entity_id in suggestions:
                entity_link(label, kind, entity_id)


def _upcoming(limit: int) -> tuple[list[dict], int]:
    today = dt.datetime.now(ZoneInfo("Europe/Berlin")).date()
    entries = []
    total = 0
    offset = 0
    while True:
        batch, total = catalog_page(
            Production,
            "",
            [],
            limit=100,
            offset=offset,
            upcoming_from=dt.datetime.combine(today, dt.time()),
        )
        entries.extend(batch)
        today_count = sum(parse_date(entry["premiere"]) == today for entry in entries)
        if len(entries) >= total or (len(entries) - today_count >= limit):
            break
        offset += len(batch)
    return entries[: today_count + limit], total


def _premiere_group(entry: dict, today: dt.date) -> str:
    premiere = parse_date(entry["premiere"])
    if premiere is None:
        raise ValueError(f"Invalid upcoming premiere: {entry['premiere']}")
    days = (premiere - today).days
    if days == 0:
        return "Heute"
    if days == 1:
        return "Morgen"
    if days <= 7:
        return "In den nächsten Tagen"
    if days <= 30:
        return "In den nächsten Wochen"
    return "Später"


def _load_more_upcoming() -> None:
    st.session_state["upcoming_limit"] = st.session_state.get("upcoming_limit", UPCOMING_PAGE_SIZE) + UPCOMING_PAGE_SIZE


def _render_entries(kind: str, entries: list[dict], *, highlight_terms: Sequence[str] = ()) -> None:
    if kind in {"production", "organization", "text"}:
        columns = 3 if kind == "production" else 2
        grid = st.grid(columns, min_column_width=280, gap="medium")
        for entry in entries:
            with grid.cell():
                _render_entry(kind, entry, highlight_terms=highlight_terms)
    else:
        for entry in entries:
            _render_entry(kind, entry, highlight_terms=highlight_terms)


def _render_upcoming(upcoming: list[dict], count: int) -> None:
    st.header("Kommende Premieren", anchor=False)
    st.caption(
        f"Die nächsten {len(upcoming)} von {count} Premieren mit konkretem Datum"
        if count > len(upcoming)
        else "Premieren mit konkretem Datum, in zeitlicher Reihenfolge"
    )
    today = dt.datetime.now(ZoneInfo("Europe/Berlin")).date()
    highlighted = staging_hover(upcoming, key="upcoming_hover")
    points = {}
    for entry in upcoming:
        org = entry.get("organization") or {}
        if org.get("id") and has_coordinates(org.get("latitude"), org.get("longitude")):
            entity_id = str(org["id"])
            points[entity_id] = {
                "id": entity_id,
                "name": org["name"],
                "city": theatre_city(org["name"], org.get("address_locality")),
                "lat": org["latitude"],
                "lon": org["longitude"],
                "detail": "",
                "color": [255, 170, 0, 255] if entity_id == highlighted else [29, 92, 74, 230],
                "radius": 11 if entity_id == highlighted else 7,
                "draw_order": int(entity_id == highlighted),
            }
    cards, map_column = st.columns([2, 1], gap="medium")
    with cards:
        grid = st.grid(2, min_column_width=280, gap="medium")
        previous = None
        for entry in upcoming[:4]:
            label = _premiere_group(entry, today)
            with grid.cell():
                if label != previous:
                    st.subheader(label, anchor=False)
                _render_entry("production", entry)
            previous = label
    with map_column:
        if points:
            theatre_map(
                list(points.values()),
                key="upcoming_map",
                height=380,
                label="Theater der kommenden Premieren",
            )
            st.caption("Karte zeigt Theaterstandorte, nicht unbedingt Spielorte.")
        else:
            st.caption("Für diese Premieren sind keine Theaterkoordinaten hinterlegt.")
    continued = _premiere_group(upcoming[3], today) if len(upcoming) > 4 else None
    _render_upcoming_groups(upcoming[4:], today, columns=3, continued=continued)
    if len(upcoming) < count:
        st.button(
            "Mehr laden",
            key="upcoming_more",
            icon=":material/expand_more:",
            on_click=_load_more_upcoming,
        )


def _render_upcoming_groups(entries: list[dict], today: dt.date, *, columns: int, continued: str | None = None) -> None:
    groups: dict[str, list[dict]] = {}
    for entry in entries:
        groups.setdefault(_premiere_group(entry, today), []).append(entry)
    for label, group in groups.items():
        if label != continued:
            st.subheader(label, anchor=False)
        grid = st.grid(columns, min_column_width=280, gap="medium")
        for entry in group:
            with grid.cell():
                _render_entry("production", entry)


def _viewport_filter(viewport: dict | None) -> list:
    if not viewport:
        return []
    try:
        south, west, north, east = (float(viewport[name]) for name in ("south", "west", "north", "east"))
    except KeyError, TypeError, ValueError:
        raise ValueError("Invalid theatre map viewport") from None
    if not all(math.isfinite(value) for value in (south, west, north, east)) or south > north or west > east:
        raise ValueError("Invalid theatre map viewport")
    latitude = col(Organization.latitude).between(max(-90, south), min(90, north))
    if east - west >= 360:
        return [latitude]
    west, east = ((value + 180) % 360 - 180 for value in (west, east))
    longitude = col(Organization.longitude)
    return [latitude, longitude.between(west, east) if west <= east else (longitude >= west) | (longitude <= east)]


def _render_theatre_filters(query: str, values: dict, resets: dict, only_verified: bool, total: int) -> None:
    active = dict(values)
    active_resets = dict(resets)
    if query:
        active["Suche"] = query
        active_resets["Suche"] = {"q": ""}
    if only_verified:
        active["Nur geprüfte Theater"] = True
        active_resets["Nur geprüfte Theater"] = {"verified_only": False}
    render_active_filters(
        active,
        active_resets,
        key="filter_organization",
        count=f"{total:,} Treffer".replace(",", "."),
    )


def _page_number(signature: str) -> int:
    if st.session_state.get("_catalog_page_signature", signature) != signature:
        st.session_state["page"] = 1
        st.query_params.pop("page", None)
    st.session_state["_catalog_page_signature"] = signature
    try:
        page = int(st.session_state.get("page", st.query_params.get("page", "1")))
        if page < 1:
            raise ValueError
    except ValueError:
        st.error("Ungültige Seitennummer.")
        st.stop()
    return page


def _sync_page() -> None:
    page = st.session_state["page"]
    if page == 1:
        st.query_params.pop("page", None)
    else:
        st.query_params["page"] = str(page)


def _render_pagination(pages: int, page: int) -> None:
    st.session_state["page"] = page
    if int(st.query_params.get("page", "1")) > pages:
        _sync_page()
    if pages > 1:
        # Native binding would re-read the original, possibly out-of-range URL after we clamp the results.
        st.pagination(pages, key="page", on_change=_sync_page)


def _theatre_results(
    query: str,
    filters: Sequence[ColumnElement[bool]],
    values: dict,
    resets: dict,
    only_verified: bool,
    sort_by: Literal["name", "premiere"],
    descending: bool,
) -> None:
    locations = catalog_theatre_locations(query, filters)
    bbox = st.query_params.get("bbox")
    try:
        viewport = parse_bbox(bbox)
    except ValueError:
        st.error("Ungültiger Kartenausschnitt in der URL.")
        return
    page_filters = [
        *filters,
        col(Organization.latitude).between(-90, 90),
        col(Organization.longitude).between(-180, 180),
        *_viewport_filter(viewport),
    ]
    page_key = f"catalog_organization_page_{hash((query, repr(values), only_verified, sort_by, descending, bbox))}"
    page = _page_number(page_key)
    entries, visible_total = catalog_page(
        Organization,
        query,
        page_filters,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
        sort_by=sort_by,
        descending=descending,
    )
    total = visible_total
    if not viewport:
        _, total = catalog_page(
            Organization,
            query,
            filters,
            limit=1,
            sort_by=sort_by,
            descending=descending,
        )
    pages = max(1, ceil(visible_total / PAGE_SIZE))
    if page > pages:
        page = pages
        entries, visible_total = catalog_page(
            Organization,
            query,
            page_filters,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
            sort_by=sort_by,
            descending=descending,
        )
    _render_theatre_filters(query, values, resets, only_verified, total)
    if locations:
        grid = st.grid(3, min_column_width=280, gap=("small", "medium"))
        for index in range(2):
            with grid.cell():
                if index < len(entries):
                    _render_entry("organization", entries[index])
                else:
                    st.empty()
        with grid.cell(row_span=3):
            theatre_map(locations, entries, bbox, key="catalog_theatre_map")
            st.caption("Die Liste zeigt Theater im sichtbaren Kartenausschnitt")
        for entry in entries[2:]:
            with grid.cell():
                _render_entry("organization", entry)
    else:
        st.caption("Für diese Theater sind keine Koordinaten hinterlegt.")
        _render_entries("organization", entries)
    if not entries:
        st.info(
            ("Keine Theater im sichtbaren Kartenausschnitt." if viewport else "Keine Treffer.")
            + " Setze die Filter zurück oder passe die Suche an."
            + (" In den Einstellungen kannst du auch ungeprüfte Theater einblenden." if only_verified else "")
        )
    _render_pagination(pages, page)


def render_statistics() -> None:
    """Show the existing catalogue aggregates away from browsing results."""
    st.title(gettext_text("Statistics"))
    st.caption("Erfasste Daten im Überblick, unabhängig von Katalogsuche und Filtern. Keine vollständige Erhebung.")
    grid = st.grid(2, min_column_width=360, gap="large")
    for kind, (_, title, _, chart_title, _) in CATALOGS.items():
        with grid.cell():
            if summary := _summary(kind):
                _render_summary(kind, chart_title, summary)
            else:
                st.caption(f"{title}: Noch keine Angaben für die Statistik erfasst.")


def _fetch_catalog_page(
    kind: str,
    model: CatalogModel,
    query: str,
    page_filters: Sequence[ColumnElement[bool]],
    *,
    page: int,
    sort_by: Literal["relevance", "name", "premiere"],
    descending: bool,
) -> tuple[list[dict], int, int, int]:
    if kind == "text":
        entries, total = catalog_text_families_page(
            query, page_filters, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE, sort_by=sort_by, descending=descending
        )
        pages = max(1, ceil(total / PAGE_SIZE))
        if page > pages:
            page = pages
            entries, _ = catalog_text_families_page(
                query,
                page_filters,
                limit=PAGE_SIZE,
                offset=(page - 1) * PAGE_SIZE,
                sort_by=sort_by,
                descending=descending,
            )
        return entries, total, pages, page
    effective_sort: Literal["name", "premiere"] = "premiere" if sort_by == "relevance" else sort_by
    entries, total = catalog_page(
        model,
        query,
        page_filters,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
        sort_by=effective_sort,
        descending=descending,
        relevance=sort_by == "relevance",
    )
    pages = max(1, ceil(total / PAGE_SIZE))
    if page > pages:
        page = pages
        entries, _ = catalog_page(
            model,
            query,
            page_filters,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
            sort_by=effective_sort,
            descending=descending,
            relevance=sort_by == "relevance",
        )
    return entries, total, pages, page


def _catalog_sort_options(
    kind: str, has_search: bool
) -> dict[Literal["relevance", "name", "premiere"], tuple[str, bool]]:
    """Offer Relevanz as default while searching, and remove it once search is cleared."""
    base: dict[Literal["relevance", "name", "premiere"], tuple[str, bool]] = {**CATALOG_SORTS[kind]}
    state_key = f"catalog_{kind}_had_search"
    had_search = st.session_state.get(state_key, False)
    st.session_state[state_key] = has_search
    if not has_search:
        if st.session_state.get("sort") == "relevance":
            st.session_state.pop("sort", None)
        if st.query_params.get("sort") == "relevance":
            st.query_params.pop("sort", None)
            st.query_params.pop("order", None)
        return base
    if kind == "text":
        if not had_search and "sort" not in st.query_params:
            st.session_state["sort"] = "relevance"
            st.query_params.pop("order", None)
        return {"relevance": ("Relevanz", True), **base}
    return base


def render_catalog(kind: str) -> None:
    """Render a public catalog with URL-bound search and filters."""
    model, title, intro, _, fields = CATALOGS[kind]
    st.title(title)
    st.caption(intro)
    fields = [*fields, *_extra_filter_fields(kind)]
    search_label = {
        "organization": "Name, Ort oder Land",
        "production": "Titel, Theater oder Ort",
        "person": "Name",
        "text": "Titel, Titelvariante oder Mitwirkende",
    }[kind]
    query = st.text_input(
        "Suchen",
        placeholder=search_label,
        type="search",
        live="500ms",
        key="q",
        bind="query-params",
        max_chars=150,
    ).strip()
    try:
        parsed_query = parse_search(query)
    except SearchError as error:
        st.error(str(error))
        return
    suggestion_slot = st.container()
    filters, values, resets = render_filter_section(model, fields, key=kind, shareable=True)
    upcoming_slot = st.container()
    results = st.container()
    with results:
        heading = st.empty()
        sort_by, descending = render_sort(_catalog_sort_options(kind, bool(query)), shareable=True)
    only_verified = kind == "organization" and verified_only()
    if only_verified:
        filters.append(verified_organization_filter())
    with suggestion_slot:
        _render_suggestions(kind, catalog_suggestions(model, query, filters))

    unfiltered = not (query or values.keys() - {"Geplante Premieren ausblenden"})
    if kind == "organization":
        with results:
            heading.header(f"Alle {title}" if unfiltered else "Treffer", anchor=False)
            _theatre_results(
                query,
                filters,
                values,
                resets,
                only_verified,
                "premiere" if sort_by == "relevance" else sort_by,
                descending,
            )
        return
    page_filters = list(filters)
    upcoming, upcoming_count = (
        _upcoming(st.session_state.get("upcoming_limit", UPCOMING_PAGE_SIZE))
        if kind == "production" and unfiltered
        else ([], 0)
    )
    if upcoming:
        # Premieres already previewed above must not repeat in the main list.
        page_filters.append(col(Production.id).not_in([UUID(str(entry["id"])) for entry in upcoming]))

    filter_key = repr((values, only_verified, dt.datetime.now(ZoneInfo("Europe/Berlin")).date()))
    page_key = f"catalog_{kind}_page_{hash((query, filter_key, sort_by, descending, len(upcoming)))}"
    page = _page_number(page_key)
    entries, total, pages, page = _fetch_catalog_page(
        kind, model, query, page_filters, page=page, sort_by=sort_by, descending=descending
    )

    if upcoming:
        with upcoming_slot:
            _render_upcoming(upcoming, upcoming_count)

    with results:
        active = dict(values)
        active_resets = dict(resets)
        if query:
            active["Suche"] = query
            active_resets["Suche"] = {"q": ""}
        render_active_filters(
            active,
            active_resets,
            key=f"filter_{kind}",
            count=f"{total:,} Treffer".replace(",", "."),
        )
        heading.header(f"Alle {title}" if unfiltered else "Treffer", anchor=False)
        with st.container():
            if not entries:
                st.info(
                    "Keine Treffer."
                    + " Setze die Filter zurück oder passe die Suche an."
                    + (" In den Einstellungen kannst du auch ungeprüfte Theater einblenden." if only_verified else "")
                )
                return
            with st.container(gap="small"):
                _render_entries(kind, entries, highlight_terms=parsed_query.terms)
            _render_pagination(pages, page)
