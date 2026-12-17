"""Public text page: version details, personal actions, and where the work is staged."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from html import escape
from typing import Literal

import streamlit as st
from sqlmodel import col, select

from backend import library
from backend.config import LINEAGE_LABELS, TEXT_GENRES, canonical_role, role_label
from backend.focus import entity_filter
from backend.models import Person
from backend.search_normalization import fold_search
from backend.texts import inherited_text_authors
from backend.user_management import get_session
from frontend.focus import focused
from frontend.i18n import gettext_text as _
from frontend.i18n import localized_field
from frontend.management.filters import filter_panel, render_active_filters, render_sort
from frontend.public_data import get_text_family_cards, public_cache
from frontend.views.catalog_map import theatre_map
from frontend.views.helpers import (
    entity_anchor,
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
    render_sources,
)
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
    parts = [
        '<article class="production-card">',
        production_card_heading(where or row["name"], str(row["id"]), name=row["name"]),
    ]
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
            "detail": entity_url("organization", entity_id, name=row["theatre"]),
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
        theatre_map(
            points,
            key=f"text_map_{text_id}",
            height=380,
            label="Theater im gefilterten Tagebuch" if diary else _("Theatres with recorded productions of this work"),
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
                bind="query-params",
            )
        with grid.cell():
            selected_theatres = st.multiselect(
                _("Theatres"),
                sorted(theatres, key=theatres.__getitem__),
                format_func=theatres.__getitem__,
                key=keys[_("Theatres")],
                bind="query-params",
            )
        with grid.cell():
            cities = st.multiselect(
                _("City"),
                sorted({row["city"] for row in rows if row["city"]}),
                key=keys[_("City")],
                bind="query-params",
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
            shareable=True,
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


def _render_additional_text_metadata(data: dict) -> None:
    metadata = [
        (_("Duration"), data.get("duration_note")),
        (
            _("Duration in minutes"),
            f"{data['duration_minutes']} min" if data.get("duration_minutes") is not None else None,
        ),
        (_("Scenery"), data.get("scenery_note")),
        (_("Instrumentation"), data.get("instrumentation")),
        (_("Work note"), data.get("work_note")),
        (_("Publication note"), data.get("publication_note")),
        (_("Rights note"), data.get("rights_note")),
        (_("Publisher catalogue number"), data.get("publisher_catalogue_number")),
        (_("Additional information"), data.get("additional_note")),
    ]
    if any(value for _, value in metadata):
        with st.expander(_("Further text information"), type="compact"):
            for label, value in metadata:
                if value:
                    st.text(f"{label}: {value}")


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
    _render_additional_text_metadata(data)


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
.text-card-hl {
    background: color-mix(in srgb, var(--st-green-color, #1d5c4a) 18%, transparent);
    color: inherit; padding: 0 1px; border-radius: 2px;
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
.text-detail-authors {
    margin: -.35rem 0 .25rem; font-size: 1.05rem; font-weight: 500;
    color: color-mix(in srgb, currentColor 62%, transparent);
}
.text-detail-authors a { color: inherit; text-decoration: none; }
.text-detail-authors a:hover, .text-detail-authors a:focus-visible { text-decoration: underline; color: currentColor; }
.text-detail-origin {
    margin: 0 0 .35rem; font-size: .86rem; color: color-mix(in srgb, currentColor 62%, transparent);
}
.text-detail-origin a { color: var(--st-green-color, #1d5c4a); text-decoration: none; }
.text-detail-origin a:hover, .text-detail-origin a:focus-visible { text-decoration: underline; }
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


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _highlight_html(text: str, terms: Sequence[str]) -> str:
    """HTML-escape text and highlight search terms accent- and case-insensitively."""
    folded_terms = sorted({ft for t in terms if (ft := fold_search(t).strip())}, key=len, reverse=True)
    if not folded_terms or not text:
        return escape(text)
    pairs = [(fc, idx) for idx, ch in enumerate(text) for fc in fold_search(ch)]
    folded_text = "".join(fc for fc, _ in pairs)
    spans: list[tuple[int, int]] = []
    for term in folded_terms:
        start = 0
        while (pos := folded_text.find(term, start)) != -1:
            spans.append((pairs[pos][1], pairs[pos + len(term) - 1][1] + 1))
            start = pos + len(term)
    if not spans:
        return escape(text)
    out: list[str] = []
    cursor = 0
    for start, end in _merge_spans(spans):
        out.extend((escape(text[cursor:start]), f'<mark class="text-card-hl">{escape(text[start:end])}</mark>'))
        cursor = end
    out.append(escape(text[cursor:]))
    return "".join(out)


def _highlighted_anchor(label: str, kind: str, entity_id: str, terms: Sequence[str]) -> str:
    url = entity_url(kind, entity_id, name=label)
    return f'<a href="{escape(url, quote=True)}" target="_self">{_highlight_html(label, terms)}</a>'


def _highlighted_author_links(data: dict, terms: Sequence[str]) -> list[str]:
    authors = {
        str(person["id"]): person["name"]
        for credit in data.get("contributions") or []
        if canonical_role(credit.get("role")) == "author"
        and (person := credit.get("person") or {}).get("id")
        and person.get("name")
    }
    return [_highlighted_anchor(name, "person", person_id, terms) for person_id, name in authors.items()]


def _format_lineage_row_html(
    item: dict,
    root_title_folded: str,
    singular_label: str,
    *,
    current_id: str | None = None,
    highlight_terms: Sequence[str] = (),
) -> str:
    """Format one compact lineage row; omit title when it matches the root text."""
    title = (item.get("title") or "").strip()
    same_title = title.casefold() == root_title_folded
    relation = item.get("relation") or ""
    credits = _subcard_credits(item, relation)
    langs = ", ".join(item.get("languages") or [])
    prod_count = item.get("production_count", 0)

    is_current = current_id is not None and str(item.get("id")) == current_id
    if is_current:
        lead = '<span class="text-card-match">Aktuell</span>'
    elif item.get("matched") and current_id is None:
        lead = '<span class="text-card-match">Treffer</span>'
    else:
        lead = ""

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
        main_html = (
            f"<strong>{_highlight_html(label, highlight_terms)}</strong>"
            if is_current
            else _highlighted_anchor(label, "text", item["id"], highlight_terms)
        )
    else:
        title_html = (
            _highlight_html(title, highlight_terms)
            if is_current
            else _highlighted_anchor(title, "text", item["id"], highlight_terms)
        )
        title_link = f'<span class="text-card-row-title">{title_html}</span>'
        if credits:
            credit_links = ", ".join(_highlighted_anchor(name, "person", pid, highlight_terms) for pid, name in credits)
            main_html = f'{title_link} <span class="text-card-row-credit">· {credit_links}</span>'
        else:
            main_html = title_link

    lang_html = f'<span class="text-card-lang">{escape(langs)}</span>' if langs else ""
    count_html = (
        f'<span class="text-card-row-count">{prod_count} Prod.</span>'
        if prod_count > 0
        else '<span class="text-card-row-count">&ndash;</span>'
    )
    return (
        f'<div class="text-card-row"><span class="text-card-row-main">{lead}{main_html}{lang_html}</span>'
        f"{count_html}</div>"
    )


def _family_heading(entry: dict) -> tuple[str, str]:
    title = (entry.get("title") or "").strip()
    if "de" in (entry.get("languages") or []):
        return title, ""
    german = [
        item
        for item in entry.get("translations") or []
        if "de" in (item.get("languages") or []) and (item.get("title") or "").strip()
    ]
    if not german:
        return title, ""
    preferred = min(
        german,
        key=lambda item: (-item.get("production_count", 0), fold_search(item["title"]), str(item["id"])),
    )
    translated_title = preferred["title"].strip()
    return translated_title, title if fold_search(translated_title) != fold_search(title) else ""


def render_text_family_card(
    entry: dict,
    *,
    preview_limit: int = _LINEAGE_PREVIEW_LIMIT,
    current_id: str | None = None,
    show_header: bool = True,
    key_prefix: str = "text-card",
    highlight_terms: Sequence[str] = (),
) -> None:
    """Render a compact research-grade text card with stats and grouped lineage."""
    root_title, original_title = _family_heading(entry)
    root_title_folded = root_title.casefold()
    translations = entry.get("translations") or []
    adaptations = entry.get("adaptations") or []
    other_linked = entry.get("other_linked") or []
    total_linked = len(translations) + len(adaptations) + len(other_linked)
    total_prods = entry.get("total_production_count", entry.get("production_count", 0))

    parts = ['<article class="text-card">']
    if show_header:
        tags: list[str] = []
        if genre := entry.get("genre") or "":
            tags.append(TEXT_GENRES.get(genre, genre))
        if langs := ", ".join(entry.get("languages") or []):
            tags.append(langs)
        tags.extend(text_badges(entry))
        parts.append(
            f'<div class="text-card-head"><h4>{_highlighted_anchor(root_title, "text", entry["id"], highlight_terms)}</h4>'
        )
        if original_title:
            parts.append(f"<div>Originaltitel: <em>{_highlight_html(original_title, highlight_terms)}</em></div>")
        if authors := _highlighted_author_links(entry, highlight_terms):
            parts.append(f'<div class="text-card-authors">{" · ".join(authors)}</div>')
        if tags:
            chips = "".join(f"<span>{escape(tag)}</span>" for tag in dict.fromkeys(tags))
            parts.append(f'<div class="text-card-tags">{chips}</div>')
        parts.extend(("</div>", '<hr class="text-card-rule">'))

    prod_cls = "text-card-stat-num prominent" if total_prods > 0 else "text-card-stat-num"
    prod_label = "Produktion gesamt" if total_prods == 1 else "Produktionen gesamt"
    linked_label = "Verknüpfter Text" if total_linked == 1 else "Verknüpfte Texte"
    parts.append(
        '<div class="text-card-stats">'
        f'<div class="text-card-stat"><span class="{prod_cls}">{total_prods}</span>'
        f'<span class="text-card-stat-label">{prod_label}</span></div>'
        f'<div class="text-card-stat"><span class="text-card-stat-num">{total_linked}</span>'
        f'<span class="text-card-stat-label">{linked_label}</span></div>'
        "</div>"
    )

    non_empty_groups = [
        (plural_label, singular_label, items)
        for field, plural_label, singular_label in _LINEAGE_GROUPS
        if (items := entry.get(field) or [])
    ]
    for plural_label, singular_label, items in non_empty_groups:
        matched_count = sum(
            1 for item in items if item.get("matched") or (current_id is not None and str(item.get("id")) == current_id)
        )
        visible_limit = max(preview_limit, matched_count)
        if len(items) == visible_limit + 1:
            visible_limit = len(items)
        visible = items[:visible_limit]
        overflow = items[visible_limit:]

        section_label = singular_label if len(items) == 1 else plural_label
        rows_html = "".join(
            _format_lineage_row_html(
                item, root_title_folded, singular_label, current_id=current_id, highlight_terms=highlight_terms
            )
            for item in visible
        )
        parts.append(
            '<hr class="text-card-rule">'
            f'<div class="text-card-section-title">{escape(section_label)} '
            f'<span class="text-card-section-count">{len(items)}</span></div>'
            f'<div class="text-card-rows">{rows_html}</div>'
        )
        if overflow:
            overflow_html = "".join(
                _format_lineage_row_html(
                    item, root_title_folded, singular_label, current_id=current_id, highlight_terms=highlight_terms
                )
                for item in overflow
            )
            parts.append(
                f'<details class="text-card-more"><summary>+ {len(overflow)} weitere anzeigen</summary>'
                f'<div class="text-card-rows">{overflow_html}</div></details>'
            )

    parts.append("</article>")
    with st.container(key=f"{key_prefix}-{entry['id']}"):
        st.html(_TEXT_CARD_CSS + "".join(parts))


def _render_text_connections(data: dict) -> None:
    if variants := sorted({row["title"] for row in data.get("titles") or [] if row["title"] != data["title"]}):
        st.subheader(_("Other titles"))
        for variant in variants:
            st.text(variant)
    other_credits = [
        (role_label(contribution.get("role")) or "Mitwirkung", person["name"], str(person["id"]))
        for contribution in data.get("contributions") or []
        if canonical_role(contribution.get("role")) != "author"
        and (person := contribution.get("person") or {}).get("id")
        and person.get("name")
    ]
    if other_credits:
        rows = "".join(
            f'<div class="text-card-row"><span class="text-card-row-main">'
            f"{entity_anchor(name, 'person', pid, path='detail')}</span>"
            f'<span class="text-card-row-count">{escape(role)}</span></div>'
            for role, name, pid in other_credits
        )
        with st.container(key=f"text-card-credits-{data['id']}"):
            st.html(
                _TEXT_CARD_CSS + '<article class="text-card"><div class="text-card-section-title">Mitwirkende '
                f'<span class="text-card-section-count">{len(other_credits)}</span></div>'
                f'<div class="text-card-rows">{rows}</div></article>'
            )


def _render_text_lineage(data: dict, families: list[dict]) -> None:
    """Render the shared research-grade lineage card for this text's work family."""
    text_id = str(data["id"])
    linked_families = [
        family
        for family in families
        if (family.get("translations") or family.get("adaptations") or family.get("other_linked"))
    ]
    if not linked_families:
        return
    st.subheader("Werkfamilie & Fassungen", anchor=False)
    for family in linked_families:
        is_root = str(family["id"]) == text_id
        render_text_family_card(
            family,
            preview_limit=8,
            current_id=text_id,
            show_header=not is_root,
            key_prefix="text-card-detail",
        )


def _text_heading(data: dict, families: list[dict]) -> tuple[str, str]:
    family = next((entry for entry in families if str(entry["id"]) == str(data["id"])), None)
    title, original_title = _family_heading(family) if family else (data["title"], "")
    if not family and "de" in (data.get("languages") or []):
        originals = {
            entry["title"]
            for entry in families
            if any(str(item["id"]) == str(data["id"]) for item in entry.get("translations") or [])
            and fold_search(entry["title"]) != fold_search(title)
        }
        if len(originals) == 1:
            original_title = originals.pop()
    return title, original_title


def render_text_page(data: dict) -> None:
    """Show one text version publicly."""
    families = get_text_family_cards(str(data["id"]))
    title, original_title = _text_heading(data, families)
    render_entity_title(
        title,
        "text",
        data.get("id"),
        quality_verified_at=data.get("quality_verified_at"),
    )
    if original_title:
        st.html(f"<div>Originaltitel: <em>{escape(original_title)}</em></div>")
    if authors := author_links(data):
        st.html(_TEXT_CARD_CSS + f'<div class="text-detail-authors">{" · ".join(authors)}</div>')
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
    upstream_links = [
        f"{escape(LINEAGE_LABELS.get(lineage.get('relation') or '', 'Bezug'))} von "
        f"{entity_anchor(source['title'], 'text', source['id'], path='detail')}"
        for lineage in data.get("lineages_as_derived") or []
        if (source := lineage.get("source_text")) and source.get("id")
    ]
    origin_parts = [*upstream_links]
    if original_authors:
        origin_parts.append(f"Vorlage: {' · '.join(original_authors)}")
    if origin_parts:
        st.html(_TEXT_CARD_CSS + f'<div class="text-detail-origin">{" · ".join(origin_parts)}</div>')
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
    _render_text_tabs(data, families, rows)


def _render_text_tabs(data: dict, families: list[dict], rows: list[dict]) -> None:
    overview, family, productions, sources = st.tabs(
        [
            "Details",
            "Werkfamilie & Fassungen",
            f"Produktionen :grey-badge[{len(rows)}]",
            f"Quellen & Nachweise :grey-badge[{len(data.get('sources') or [])}]",
        ],
        key=f"text_tabs_{data['id']}",
        bind="query-params",
        on_change="rerun",
    )
    if overview.open:
        with overview:
            if description := localized_field(data, "description"):
                st.subheader(_("Description"))
                render_description(description, "text", data.get("id"))
            _render_text_details(data)
    if family.open:
        with family:
            _render_text_lineage(data, families)
            _render_text_connections(data)
    if productions.open:
        with productions:
            st.subheader(_("Where is this text staged?"))
            if rows:
                _render_staging_browser(rows, data["id"], data["title"])
            else:
                render_stagings(rows)
    if sources.open:
        with sources:
            render_sources(data.get("sources") or [], compact=True)
