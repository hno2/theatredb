import datetime as dt
from math import ceil
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st
from sqlmodel import col

from backend.config import TEXT_GENRES
from backend.entity_management import (
    CatalogModel,
    catalog_page,
    catalog_suggestions,
    catalog_summary,
    verified_organization_filter,
)
from backend.models import Organization, Person, Production, Text
from backend.search import SearchError, parse_search
from backend.taxonomy import FACETS, LAYER_LABELS, facet_options
from backend.user_management import get_session
from frontend.i18n import gettext_text
from frontend.management.filters import field_value_options, render_active_filters, render_filter_section, render_sort
from frontend.management.uifactory import _FieldUI
from frontend.views.helpers import entity_anchor, entity_link, render_tags, theatre_city
from frontend.views.organization import parse_date, render_production_card
from frontend.views.settings import verified_only
from frontend.views.text import author_links, text_badges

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


@st.cache_data(ttl=60, max_entries=4, show_spinner=False)
def _summary(kind: str) -> list[tuple[str, int]]:
    return catalog_summary(CATALOGS[kind][0], "", [])


@st.cache_data(ttl=300, max_entries=1, show_spinner=False)
def _facet_fields() -> list[_FieldUI]:
    with get_session() as session:
        options = facet_options(session)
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


def _render_entry(kind: str, entry: dict) -> None:
    if kind == "production":
        render_production_card(entry, compact=True)
        return
    if kind == "text":
        with st.container(border=True, gap="small"):
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                st.markdown(
                    f"#### {entity_anchor(entry['title'], kind, entry['id'], path='detail')}",
                    unsafe_allow_html=True,
                )
                count = entry["production_count"]
                st.badge(f"{count} {'Produktion' if count == 1 else 'Produktionen'}", color="gray")
            if authors := author_links(entry):
                st.markdown(f"<strong>{' · '.join(authors)}</strong>", unsafe_allow_html=True)
            genre = entry.get("genre") or ""
            if metadata := " · ".join(
                filter(None, (TEXT_GENRES.get(genre, genre), ", ".join(entry.get("languages") or [])))
            ):
                st.caption(metadata)
            render_tags(text_badges(entry))
        return
    title = entry["name"]
    st.markdown(entity_anchor(title, kind, entry["id"], path="detail"), unsafe_allow_html=True)
    meta: list[str | None]
    count = entry["production_count"]
    meta = [f"{count} {'Produktion' if count == 1 else 'Produktionen'}"]
    if kind == "organization":
        meta.extend((theatre_city(title, entry.get("address_locality")), entry.get("address_country")))
    elif kind == "person":
        meta.extend((entry.get("nationality"), ", ".join(entry.get("type") or [])))
    st.text(" · ".join(filter(None, meta)), width="stretch")
    if kind == "organization":
        render_tags(entry.get("tags") or [])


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
    for offset in range(0, limit, 100):
        batch, total = catalog_page(
            Production,
            "",
            [],
            limit=min(100, limit - offset),
            offset=offset,
            upcoming_from=dt.datetime.combine(today, dt.time()),
        )
        entries.extend(batch)
        if len(entries) >= total:
            break
    return entries, total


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


def _render_entries(kind: str, entries: list[dict]) -> None:
    if kind == "production":
        grid = st.grid(3, min_column_width=280, gap="medium")
        for entry in entries:
            with grid.cell():
                _render_entry(kind, entry)
    else:
        for entry in entries:
            _render_entry(kind, entry)


def _render_upcoming(upcoming: list[dict], count: int) -> None:
    st.header("Kommende Premieren", anchor=False)
    st.caption(
        f"Die nächsten {len(upcoming)} von {count} Premieren mit konkretem Datum"
        if count > len(upcoming)
        else "Premieren mit konkretem Datum, in zeitlicher Reihenfolge"
    )
    today = dt.datetime.now(ZoneInfo("Europe/Berlin")).date()
    groups: dict[str, list[dict]] = {}
    for entry in upcoming:
        groups.setdefault(_premiere_group(entry, today), []).append(entry)
    for label, entries in groups.items():
        st.subheader(label, anchor=False)
        _render_entries("production", entries)
    if len(upcoming) < count:
        st.button(
            "Mehr laden",
            key="upcoming_more",
            icon=":material/expand_more:",
            on_click=_load_more_upcoming,
        )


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
        "text": "Titel oder Titelvariante",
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
        parse_search(query)
    except SearchError as error:
        st.error(str(error))
        return
    suggestion_slot = st.container()
    filters, values, resets = render_filter_section(model, fields, key=kind, shareable=True)
    upcoming_slot = st.container()
    results = st.container()
    with results:
        heading = st.empty()
        sort_by, descending = render_sort(CATALOG_SORTS[kind], shareable=True)
    only_verified = kind == "organization" and verified_only()
    if only_verified:
        filters.append(verified_organization_filter())
    with suggestion_slot:
        _render_suggestions(kind, catalog_suggestions(model, query, filters))

    unfiltered = not (query or values.keys() - {"Geplante Premieren ausblenden"})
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
    page = st.session_state.get(page_key, 1)
    entries, total = catalog_page(
        model,
        query,
        page_filters,
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
        sort_by=sort_by,
        descending=descending,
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
            sort_by=sort_by,
            descending=descending,
        )

    if upcoming:
        with upcoming_slot:
            _render_upcoming(upcoming, upcoming_count)

    with results:
        heading.header(f"Alle {title}" if unfiltered else "Treffer", anchor=False)
        active = dict(values)
        if query:
            active["Suche"] = query
            resets["Suche"] = {"q": ""}
        if only_verified:
            active["Nur geprüfte Theater"] = True
            resets["Nur geprüfte Theater"] = {"verified_only": False}
        render_active_filters(active, resets, key=f"filter_{kind}", count=f"{total:,} Treffer".replace(",", "."))
        if not entries:
            st.info(
                "Keine passenden Einträge. Setze die Filter zurück, um die Suche zu erweitern."
                if active
                else "Keine weiteren Treffer. Wähle andere Filter oder schau später wieder vorbei."
            )
            return
        with st.container(gap="small"):
            _render_entries(kind, entries)
        if pages > 1:
            st.pagination(pages, key=page_key, default=page)
