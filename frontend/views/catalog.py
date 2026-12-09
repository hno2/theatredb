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

from backend.config import TEXT_GENRES, canonical_role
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
from frontend.views.overview import theater_map
from frontend.views.settings import verified_only
from frontend.views.staging_hover import staging_hover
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


_LINEAGE_GROUPS = (
    ("translations", "Übersetzungen", "Übersetzung"),
    ("adaptations", "Bearbeitungen", "Bearbeitung"),
    ("other_linked", "Weitere verknüpfte Texte", "Verknüpfter Text"),
)
_LINEAGE_ROLE_ORDER = {
    "translation": ("translator", "adapter", "author", "composer"),
    "adaptation": ("adapter", "author", "translator", "composer"),
    "based_on": ("author", "composer", "adapter", "translator"),
}
_LINEAGE_PREVIEW_LIMIT = 3

_TEXT_CARD_CSS = """
<style>
[class*="st-key-text-card-"] {
    height: 100%; box-sizing: border-box;
    border: 1px solid color-mix(in srgb, currentColor 18%, transparent);
    border-radius: 2px; background: var(--st-background-color, #fcfcfa);
    padding: .85rem 1rem;
}
.text-card { display: flex; flex-direction: column; font-size: .9rem; line-height: 1.35; }
.text-card-head h4 {
    margin: 0; padding: 0; font-size: 1.2rem; line-height: 1.25; font-weight: 700;
}
.text-card-head h4 a {
    color: var(--st-green-color, #1d5c4a); text-decoration: underline;
    text-underline-offset: 2px; overflow-wrap: anywhere;
}
.text-card-authors { margin-top: .15rem; font-size: .86rem; color: color-mix(in srgb, currentColor 62%, transparent); }
.text-card-authors a { color: inherit; text-decoration: none; }
.text-card-authors a:hover, .text-card-authors a:focus-visible { text-decoration: underline; color: currentColor; }
.text-card-tags { display: flex; flex-wrap: wrap; gap: .25rem; margin-top: .45rem; }
.text-card-tags span {
    padding: .08rem .35rem; font-size: .74rem; line-height: 1.35; border-radius: 2px;
    background: color-mix(in srgb, currentColor 7%, transparent);
    color: color-mix(in srgb, currentColor 78%, transparent);
}
.text-card-rule {
    border: 0; border-top: 1px solid color-mix(in srgb, currentColor 14%, transparent);
    margin: .55rem 0;
}
.text-card-stats {
    display: grid; grid-template-columns: 1fr 1fr; gap: .75rem;
}
.text-card-stat { display: flex; flex-direction: column; gap: .05rem; }
.text-card-stat + .text-card-stat {
    border-left: 1px solid color-mix(in srgb, currentColor 14%, transparent);
    padding-left: .75rem;
}
.text-card-stat-num {
    font-size: 1.45rem; font-weight: 700; line-height: 1.1;
    font-variant-numeric: tabular-nums; color: var(--st-text-color, #161615);
}
.text-card-stat-num.prominent { color: var(--st-green-color, #1d5c4a); }
.text-card-stat-label {
    font-size: .72rem; color: color-mix(in srgb, currentColor 58%, transparent);
}
.text-card-section-title {
    display: flex; align-items: baseline; gap: .35rem; margin: 0 0 .3rem;
    font-size: .74rem; font-weight: 600; letter-spacing: .02em;
    text-transform: uppercase; color: color-mix(in srgb, currentColor 60%, transparent);
}
.text-card-section-count {
    font-variant-numeric: tabular-nums; font-weight: 500;
    color: color-mix(in srgb, currentColor 45%, transparent);
}
.text-card-rows { margin: 0; padding: 0; display: flex; flex-direction: column; gap: .2rem; }
.text-card-row {
    display: flex; align-items: baseline; justify-content: space-between; gap: .6rem;
    font-size: .84rem; line-height: 1.3;
}
.text-card-row-main { min-width: 0; overflow-wrap: anywhere; }
.text-card-row-main a { color: inherit; text-decoration: none; }
.text-card-row-main a:hover, .text-card-row-main a:focus-visible { text-decoration: underline; }
.text-card-row-title { font-weight: 600; }
.text-card-row-credit { color: color-mix(in srgb, currentColor 62%, transparent); }
.text-card-lang {
    font-family: var(--st-code-font, "IBM Plex Mono", monospace);
    font-size: .7rem; color: color-mix(in srgb, currentColor 52%, transparent);
    margin-left: .3rem;
}
.text-card-match {
    display: inline-block; padding: 0 .3rem; margin-right: .3rem; border-radius: 2px;
    font-size: .68rem; font-weight: 600; line-height: 1.4;
    background: color-mix(in srgb, var(--st-green-color, #1d5c4a) 14%, transparent);
    color: var(--st-green-color, #1d5c4a);
}
.text-card-row-count {
    flex-shrink: 0; white-space: nowrap; font-size: .75rem;
    font-variant-numeric: tabular-nums; color: color-mix(in srgb, currentColor 55%, transparent);
}
.text-card-more { margin-top: .28rem; }
.text-card-more summary {
    cursor: pointer; font-size: .76rem; color: color-mix(in srgb, currentColor 60%, transparent);
    list-style: none; user-select: none;
}
.text-card-more summary::-webkit-details-marker { display: none; }
.text-card-more summary:hover { color: currentColor; text-decoration: underline; }
.text-card-more .text-card-rows { margin-top: .22rem; }
</style>
"""


def _subcard_credits(item: dict, relation: str) -> list[tuple[str, str]]:
    """Return deduplicated (person_id, name) pairs ordered by relevance to the lineage relation."""
    priority = _LINEAGE_ROLE_ORDER.get(relation, ("author", "translator", "adapter", "composer"))
    by_role: dict[str, list[tuple[str, str]]] = {}
    fallback: list[tuple[str, str]] = []
    for credit in item.get("contributions") or []:
        person = credit.get("person") or {}
        if not (person.get("id") and person.get("name")):
            continue
        pair = (str(person["id"]), person["name"])
        role = canonical_role(credit.get("role")) or ""
        if role in priority:
            by_role.setdefault(role, []).append(pair)
        else:
            fallback.append(pair)
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()
    for role in priority:
        for person_id, name in by_role.get(role, ()):
            if person_id not in seen:
                seen.add(person_id)
                ordered.append((person_id, name))
    if not ordered:
        for person_id, name in fallback:
            if person_id not in seen:
                seen.add(person_id)
                ordered.append((person_id, name))
    return ordered


def _format_lineage_row_html(item: dict, root_title_folded: str, singular_label: str) -> str:
    """Format one compact lineage row; omit title when it matches the root text."""
    title = (item.get("title") or "").strip()
    same_title = title.casefold() == root_title_folded
    relation = item.get("relation") or ""
    credits = _subcard_credits(item, relation)
    langs = ", ".join(item.get("languages") or [])
    prod_count = item.get("production_count", 0)

    lead = '<span class="text-card-match">Treffer</span>' if item.get("matched") else ""

    if same_title:
        if credits:
            label = ", ".join(name for _, name in credits)
        elif subtitle := (item.get("subtitle") or "").strip():
            label = subtitle
        elif langs:
            label = f"{singular_label} ({langs})"
            langs = ""
        else:
            label = singular_label
        main_html = entity_anchor(label, "text", item["id"], path="detail")
    else:
        title_link = (
            f'<span class="text-card-row-title">{entity_anchor(title, "text", item["id"], path="detail")}</span>'
        )
        if credits:
            credit_links = ", ".join(entity_anchor(name, "person", pid, path="detail") for pid, name in credits)
            main_html = f'{title_link} <span class="text-card-row-credit">· {credit_links}</span>'
        else:
            main_html = title_link

    lang_html = f'<span class="text-card-lang">{escape(langs)}</span>' if langs else ""
    count_html = (
        f'<span class="text-card-row-count">{prod_count} Prod.</span>'
        if prod_count > 0
        else '<span class="text-card-row-count">&ndash;</span>'
    )
    return f'<div class="text-card-row"><span class="text-card-row-main">{lead}{main_html}{lang_html}</span>{count_html}</div>'


def _render_text_family_card(entry: dict) -> None:
    """Render a compact research-grade text card with stats and grouped lineage."""
    root_title = (entry.get("title") or "").strip()
    root_title_folded = root_title.casefold()
    translations = entry.get("translations") or []
    adaptations = entry.get("adaptations") or []
    other_linked = entry.get("other_linked") or []
    total_linked = len(translations) + len(adaptations) + len(other_linked)
    total_prods = entry.get("total_production_count", entry.get("production_count", 0))

    # Build header tags: genre, languages, cast roles, min age
    tags: list[str] = []
    if genre := entry.get("genre") or "":
        tags.append(TEXT_GENRES.get(genre, genre))
    if langs := ", ".join(entry.get("languages") or []):
        tags.append(langs)
    tags.extend(text_badges(entry))

    parts = [
        '<article class="text-card">',
        f'<div class="text-card-head"><h4>{entity_anchor(root_title, "text", entry["id"], path="detail")}</h4>',
    ]
    if authors := author_links(entry):
        parts.append(f'<div class="text-card-authors">{" · ".join(authors)}</div>')
    if tags:
        chips = "".join(f"<span>{escape(tag)}</span>" for tag in dict.fromkeys(tags))
        parts.append(f'<div class="text-card-tags">{chips}</div>')
    parts.append("</div>")

    # Prominent 2-column stat bar: total productions | linked texts
    prod_cls = "text-card-stat-num prominent" if total_prods > 0 else "text-card-stat-num"
    prod_label = "Produktion gesamt" if total_prods == 1 else "Produktionen gesamt"
    linked_label = "Verknüpfter Text" if total_linked == 1 else "Verknüpfte Texte"
    parts.append(
        '<hr class="text-card-rule">'
        '<div class="text-card-stats">'
        f'<div class="text-card-stat"><span class="{prod_cls}">{total_prods}</span>'
        f'<span class="text-card-stat-label">{prod_label}</span></div>'
        f'<div class="text-card-stat"><span class="text-card-stat-num">{total_linked}</span>'
        f'<span class="text-card-stat-label">{linked_label}</span></div>'
        "</div>"
    )

    # Lineage sections separated by hairline rules, capped for scanability
    non_empty_groups = [
        (plural_label, singular_label, items)
        for field, plural_label, singular_label in _LINEAGE_GROUPS
        if (items := entry.get(field) or [])
    ]
    for plural_label, singular_label, items in non_empty_groups:
        matched_count = sum(1 for item in items if item.get("matched"))
        visible_limit = max(_LINEAGE_PREVIEW_LIMIT, matched_count)
        # Never replace a single remaining item with a "+ 1 weitere" toggle.
        if len(items) == visible_limit + 1:
            visible_limit = len(items)
        visible = items[:visible_limit]
        overflow = items[visible_limit:]

        section_label = singular_label if len(items) == 1 else plural_label
        rows_html = "".join(_format_lineage_row_html(item, root_title_folded, singular_label) for item in visible)
        parts.append(
            '<hr class="text-card-rule">'
            f'<div class="text-card-section-title">{escape(section_label)} '
            f'<span class="text-card-section-count">{len(items)}</span></div>'
            f'<div class="text-card-rows">{rows_html}</div>'
        )
        if overflow:
            overflow_html = "".join(
                _format_lineage_row_html(item, root_title_folded, singular_label) for item in overflow
            )
            parts.append(
                f'<details class="text-card-more"><summary>+ {len(overflow)} weitere anzeigen</summary>'
                f'<div class="text-card-rows">{overflow_html}</div></details>'
            )

    parts.append("</article>")
    with st.container(key=f"text-card-{entry['id']}"):
        st.html(_TEXT_CARD_CSS + "".join(parts))


def _render_entry(kind: str, entry: dict) -> None:
    if kind == "production":
        render_production_card(entry)
        return
    if kind == "text":
        _render_text_family_card(entry)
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


def _render_entries(kind: str, entries: list[dict]) -> None:
    if kind in {"production", "organization", "text"}:
        columns = 3 if kind == "production" else 2
        grid = st.grid(columns, min_column_width=280, gap="medium")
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
            st.pydeck_chart(
                theater_map(pd.DataFrame(points.values()), selection_hint=False),
                key="upcoming_map",
                height=380,
                alt="Theater der kommenden Premieren",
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
    page = st.session_state.get(page_key, 1)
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
    if pages > 1:
        st.pagination(pages, key=page_key, default=page)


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
    sort_by: Literal["name", "premiere"],
    descending: bool,
) -> tuple[list[dict], int, int, int]:
    loader = (
        (
            lambda offset: catalog_text_families_page(
                query, page_filters, limit=PAGE_SIZE, offset=offset, sort_by=sort_by, descending=descending
            )
        )
        if kind == "text"
        else (
            lambda offset: catalog_page(
                model, query, page_filters, limit=PAGE_SIZE, offset=offset, sort_by=sort_by, descending=descending
            )
        )
    )
    entries, total = loader((page - 1) * PAGE_SIZE)
    pages = max(1, ceil(total / PAGE_SIZE))
    if page > pages:
        page = pages
        entries, _ = loader((page - 1) * PAGE_SIZE)
    return entries, total, pages, page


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
    if kind == "organization":
        with results:
            heading.header(f"Alle {title}" if unfiltered else "Treffer", anchor=False)
            _theatre_results(query, filters, values, resets, only_verified, sort_by, descending)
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
    page = st.session_state.get(page_key, 1)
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
                _render_entries(kind, entries)
            if pages > 1:
                st.pagination(pages, key=page_key, default=page)
