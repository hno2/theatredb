from calendar import Calendar
from collections import Counter, defaultdict
from datetime import date, datetime
from html import escape

import altair as alt
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from backend.config import canonical_role, role_label
from backend.models import TagLayer, TagStatus
from backend.orif import orif_documents
from backend.taxonomy import FACETS, ORIGIN_LABELS, unmapped_source_tags
from frontend.public_data import get_people_productions
from frontend.views.helpers import entity_anchor, render_entity_title, render_orif_download, render_tags, theatre_label
from frontend.views.mentions import render_description
from frontend.views.organization import (
    domain_date_interval,
    domain_date_label,
    historical_organization_name,
    is_theapolis_url,
    premiere_label,
    render_sources,
    render_web_link,
    upcoming_performance_text,
    web_url,
)
from frontend.views.personal import render_actions
from frontend.views.together import render_together

RELATED_LIMIT = 5
MONTHS = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


def _organization_anchor(label: str, organization: dict) -> str:
    verified = (
        organization.get("general_verified_at") is not None
        and organization.get("general_verification_evidence") is not None
        and organization.get("update_scope") in (None, "productions")
    )
    return entity_anchor(
        label, "organization", organization["id"], include_unverified=not verified, name=organization["name"]
    )


def _director_ids(data: dict) -> set[str]:
    return {
        str(person_id)
        for credit in data.get("memberships") or []
        if canonical_role(credit.get("role_name")) == "director"
        and (person_id := credit.get("person_id") or (credit.get("person") or {}).get("id"))
    }


def _named_credits(credits: list[dict]) -> list[dict]:
    return [credit for credit in credits if (person := credit.get("person") or {}).get("id") and person.get("name")]


def _role_order(role: str) -> tuple[int, str]:
    return {"Text": 0, "Regie": 1, "Schauspiel": 2}.get(role, 3), role.casefold()


def _production_texts(data: dict) -> list[dict]:
    texts = list(data.get("texts") or [])
    if not texts and (legacy := data.get("text")):
        texts = [legacy]
    return texts


def _render_cast(memberships: list[dict], texts: list[dict]) -> None:
    people: dict[str, str] = {}
    roles: dict[str, dict[str, dict[str, None]]] = {}
    cast_ids = {credit["person"]["id"] for credit in memberships}
    text_credits = [
        credit
        for text in texts
        for credit in _named_credits(text.get("contributions") or [])
        if credit["person"]["id"] in cast_ids
    ]
    for credits, fallback in [(memberships, "Mitwirkung"), (text_credits, "Mitwirkung am Text")]:
        for credit in credits:
            person = credit["person"]
            person_id = person["id"]
            people[person_id] = person["name"]
            # Production memberships use ORIF's role_name; text contributions keep role.
            role = role_label(credit.get("role_name") or credit.get("role")) or fallback
            characters = roles.setdefault(role, {}).setdefault(person_id, {})
            if character := credit.get("character_name"):
                characters[character] = None
    if not roles:
        return
    st.subheader("Besetzung")
    lines = []
    for role, cast in sorted(roles.items(), key=lambda item: _role_order(item[0])):
        same_characters = len(cast) > 1 and len({frozenset(characters) for characters in cast.values()}) == 1
        names = []
        for person_id in sorted(cast, key=lambda pid: (people[pid].casefold(), pid)):
            name = entity_anchor(people[person_id], "person", person_id)
            if (characters := cast[person_id]) and not same_characters:
                name += f" ({', '.join(map(escape, characters))})"
            names.append(name)
        lines.append(f"<p><strong>{escape(role)}</strong>: {', '.join(names)}</p>")
    st.markdown("\n".join(lines), unsafe_allow_html=True)


def _premiere_year(production: dict) -> int | None:
    interval = domain_date_interval(production, "premiere")
    return interval[0].year if interval else production.get("premiere_year")


def _related_productions(entries: list[dict], current_id: str) -> list[dict]:
    unique = {entry["id"]: entry for entry in entries if entry["id"] != current_id}
    return sorted(
        unique.values(),
        key=lambda entry: (-(_premiere_year(entry) or 0), entry["name"].casefold(), entry["id"]),
    )


def _related_line(entry: dict, *, context_field: str | None) -> str:
    organization = entry.get("organization") or {}
    parts = [entry["name"]]
    theatre = theatre_label(organization.get("name") or "", organization.get("address_locality"))
    context = (organization.get("address_locality") or theatre) if context_field == "city" else theatre
    if context_field and context:
        parts.append(context)
    if year := _premiere_year(entry):
        parts.append(str(year))
    return entity_anchor(" · ".join(parts), "production", entry["id"])


def _render_history(label: str, entries: list[tuple[int | None, str]], *, publications: bool = False) -> None:
    titles_by_year: dict[int, list[str]] = defaultdict(list)
    for year, title in entries:
        if year is not None:
            titles_by_year[year].append(title)
    if not titles_by_year:
        return

    axis = "Erscheinungsjahr" if publications else "Premierenjahr"
    count_label = "Texte" if publications else "Premieren"
    rows = []
    for year in range(min(titles_by_year), max(titles_by_year) + 1):
        titles = sorted(titles_by_year.get(year, []), key=str.casefold)
        rows.append({"year": year, "count": len(titles), "titles": " · ".join(titles) or "—"})
    chart = (
        alt.Chart(alt.InlineData(values=rows))
        .mark_bar()
        .encode(
            x=alt.X("year:O", title=axis, axis=alt.Axis(labelAngle=0, labelOverlap="greedy")),
            y=alt.Y("count:Q", title=count_label, axis=alt.Axis(tickMinStep=1, tickCount=3)),
            tooltip=[
                alt.Tooltip("year:O", title=axis),
                alt.Tooltip("count:Q", title=count_label, format="d"),
                alt.Tooltip("titles:N", title="Titel" if publications else "Produktionen"),
            ],
        )
    )
    total = sum(map(len, titles_by_year.values()))
    singular, plural = (
        ("Text mit Erscheinungsjahr", "Texte mit Erscheinungsjahr")
        if publications
        else ("erfasste Premiere", "erfasste Premieren")
    )
    st.caption(f"{total} {singular if total == 1 else plural}")
    st.altair_chart(chart, height=145, alt=f"{label}: {count_label} pro Jahr")


def _render_related_card(title: str, rows: list[dict], context: str | None, footer: str, current: dict) -> None:
    with st.container(border=True, gap="xsmall"):
        st.markdown(f"#### {title}")
        lines = [_related_line(entry, context_field=context) for entry in rows]
        st.markdown(f"<p>{'<br>'.join(lines[:RELATED_LIMIT])}</p>", unsafe_allow_html=True)
        if context == "city" and (remaining := lines[RELATED_LIMIT:]):
            label = "1 weitere Produktion" if len(remaining) == 1 else f"{len(remaining)} weitere Produktionen"
            with st.expander(label, type="compact"):
                st.markdown(f"<p>{'<br>'.join(remaining)}</p>", unsafe_allow_html=True)
        if footer:
            st.caption(f"<p>{footer}</p>", unsafe_allow_html=True)
        if context is not None:
            _render_history(title, [(_premiere_year(entry), entry["name"]) for entry in [*rows, current]])


def _related_texts(texts: list[dict]) -> list[tuple[int | None, str]]:
    own_ids = {text["id"] for text in texts if text.get("id")}
    related = {}
    for text in texts:
        for direction, endpoint in (("source", "derived_text"), ("derived", "source_text")):
            for lineage in text.get(f"lineages_as_{direction}") or []:
                if (
                    lineage["relation"] in {"translation", "adaptation"}
                    and (entry := lineage.get(endpoint))
                    and entry["id"] not in own_ids
                ):
                    related[entry["id"]] = entry
    rows = []
    for entry in related.values():
        interval = domain_date_interval(entry, "published")
        rows.append((interval[0].year if interval else entry.get("published_year"), entry["title"]))
    return sorted(rows, key=lambda row: (-(row[0] or 0), row[1].casefold()))


def _render_related_text_card(rows: list[tuple[int | None, str]]) -> None:
    title = "Verwandte Texte"
    lines = [
        f"{escape(name)} · {year}" if year is not None else f"{escape(name)} · Erscheinungsjahr unbekannt"
        for year, name in rows
    ]
    with st.container(border=True, gap="xsmall"):
        st.markdown(f"#### {title}")
        st.caption("Übersetzungen und Bearbeitungen")
        st.markdown(f"<p>{'<br>'.join(lines[:RELATED_LIMIT])}</p>", unsafe_allow_html=True)
        if remaining := lines[RELATED_LIMIT:]:
            label = "1 weiterer Text" if len(remaining) == 1 else f"{len(remaining)} weitere Texte"
            with st.expander(label, type="compact"):
                st.markdown(f"<p>{'<br>'.join(remaining)}</p>", unsafe_allow_html=True)
        _render_history(title, rows, publications=True)


def _render_connections(data: dict) -> None:
    organization = data.get("organization") or {}
    texts = _production_texts(data)
    director_ids = _director_ids(data)
    directed = (
        [entry for entry in get_people_productions(sorted(director_ids)) if _director_ids(entry) & director_ids]
        if director_ids
        else []
    )
    director_links = list(
        dict.fromkeys(
            entity_anchor(f"Mehr von {person['name']} →", "person", person["id"], name=person["name"])
            for credit in data.get("memberships") or []
            if canonical_role(credit.get("role_name")) == "director"
            and (person := credit.get("person") or {}).get("id")
            and person.get("name")
        )
    )
    same_text = [entry for text in texts for entry in (text.get("productions") or [])]
    groups = [
        ("Gleiche Textgrundlage", same_text, "city", ""),
        (
            "Am selben Theater",
            organization.get("productions") or [],
            None,
            _organization_anchor("Mehr vom Theater →", organization) if organization.get("id") else "",
        ),
        ("Dieselbe Regie", directed, "name", "<br>".join(director_links)),
    ]
    cards = [
        (title, rows, context_field, footer)
        for title, entries, context_field, footer in groups
        if (rows := _related_productions(entries, data["id"]))
    ]
    related_texts = _related_texts(texts)
    if not cards and not related_texts:
        return
    st.header("Weitere Produktionen und Texte" if related_texts else "Weitere Produktionen")
    with st.grid(min(3, len(cards) + bool(related_texts)), min_column_width=320):
        for title, rows, context_field, footer in cards:
            _render_related_card(title, rows, context_field, footer, data)
        if related_texts:
            _render_related_text_card(related_texts)


def _render_text_credit(text: dict, production_title: str, cast_ids: set[str]) -> None:
    title = (text.get("title") or "").strip()
    languages = ", ".join(text.get("languages") or []) or text.get("language")
    published = domain_date_label(text, "published") if text.get("published") else text.get("published_year")
    details = [f"Sprache: {languages}" if languages else "", f"Erschienen: {published}" if published else ""]
    credits: dict[str, dict[str, None]] = {}
    for contribution in text.get("contributions") or []:
        person = contribution.get("person") or {}
        role = role_label(contribution.get("role")) or "Mitwirkung am Text"
        if person.get("id") and person.get("name"):
            if person["id"] not in cast_ids:
                name = entity_anchor(person["name"], "person", person["id"])
                credits.setdefault(name, {})[role] = None
        else:
            details.append(f"{role}: Person nicht verknüpft")

    authors = ", ".join(name for name, roles in credits.items() if roles.keys() == {"Text"})
    title_link = (
        entity_anchor(title, "text", str(text["id"]), name=title) if title and text.get("id") else escape(title)
    )
    if title and title.casefold() != production_title.strip().casefold():
        credit = f"Nach „{title_link}“" + (f" von {authors}" if authors else "")
    else:
        credit = f"Text: „{title_link}“" if title_link else ""
        if authors:
            credit += f" von {authors}" if credit else f"Von {authors}"
    parts = [credit] if credit else []
    for name, roles in credits.items():
        if roles.keys() != {"Text"}:
            parts.append(f"{escape(', '.join(sorted(roles, key=_role_order)))}: {name}")
    help_text = "\n\n".join(filter(None, details)) or None
    if not parts and not title:
        return
    line = " · ".join(parts)
    if help_text:
        line = f'<span tabindex="0" title="{escape(help_text, quote=True)}">{line}</span>'
    st.caption(f"<p>{line}</p>", unsafe_allow_html=True)


def _render_heading(data: dict, organization: dict, memberships: list[dict]) -> DeltaGenerator:
    render_entity_title(
        data["name"],
        "production",
        data.get("id"),
        quality_verified_at=data.get("quality_verified_at"),
    )
    if organization.get("id"):
        historical_name = historical_organization_name(organization, data)
        name = f"{historical_name} (heute: {organization['name']})" if historical_name else organization["name"]
        theatre = _organization_anchor(theatre_label(name, organization.get("address_locality")), organization)
        st.markdown(
            '<p class="production-theatre"><span title="Produzierende Organisation" '
            'aria-label="Produzierende Organisation" role="img">'
            '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
            '<path d="M12 2 2 7v2h20V7L12 2ZM4 10v8H2v2h20v-2h-2v-8h-2v8h-3v-8h-2v8h-2v-8H9v8H6v-8H4Z"/>'
            f"</svg></span>{theatre}</p>",
            unsafe_allow_html=True,
        )
    actions = st.container(key="production-actions")
    premiere = premiere_label(data)
    upcoming = upcoming_performance_text(data)
    facts = [
        f"Premiere: {premiere}" if premiere != "Nicht hinterlegt" else "",
        f"Vorstellungen: {upcoming}" if upcoming else "",
        f"{data['duration']} Minuten" if data.get("duration") is not None else "",
        f"Ab {data['suggested_min_age']} Jahren" if data.get("suggested_min_age") is not None else "",
    ]
    if any(facts):
        st.markdown(
            '<span tabindex="0" title="Die Premiere ist kein aktueller Aufführungstermin.">'
            + escape(" · ".join(filter(None, facts)))
            + "</span>",
            unsafe_allow_html=True,
        )
    if data.get("premiere") and premiere == "Nicht hinterlegt":
        st.warning(f"Ungültiges Premierendatum: {data['premiere']}")
    cast_ids = {credit["person"]["id"] for credit in memberships}
    for text in _production_texts(data):
        _render_text_credit(text, data["name"], cast_ids)
    _render_taxonomy(data)
    return actions


def _render_taxonomy(data: dict) -> None:
    assignments = data.get("taxonomy") or []
    rows = [row for row in assignments if row["status"] == TagStatus.PUBLISHED]
    if not assignments:
        # Before the legacy backfill ran, keep showing the source's free-text tags.
        render_tags(data.get("tags") or [])
        return
    for facet, (layer, label) in FACETS.items():
        if facet == "form":
            continue
        if layer_rows := [row for row in rows if row["facet"] == facet]:
            with st.container(horizontal=True, gap="xsmall", vertical_alignment="center", width="content"):
                st.caption(label, width="content")
                for row in layer_rows:
                    st.badge(
                        row["label"],
                        color="blue" if layer == TagLayer.PROFILE else "violet",
                        help=f"{FACETS[row['facet']][1]} · {ORIGIN_LABELS[row['origin']]}"
                        + (f" · {row['evidence']}" if row["evidence"] else ""),
                    )
    render_tags(unmapped_source_tags(data.get("tags") or []))


def _render_overview(data: dict, memberships: list[dict]) -> None:
    description = data.get("description")
    if description and memberships:
        layout = st.grid(2, min_column_width=320, gap="medium")
        overview, cast = layout.cell(), layout.cell()
    else:
        overview = cast = st.container()
    with overview:
        if description:
            st.subheader("Beschreibung")
            render_description(description, "production", data.get("id"))
        if critics := data.get("critics"):
            st.subheader("Kritiken")
            for critic in critics:
                st.markdown(critic)
    with cast:
        _render_cast(memberships, _production_texts(data))


def _render_performances(data: dict) -> None:
    venues = {row["date"]: row.get("venue") for row in data.get("performances") or []}
    dates = sorted(set(data.get("performance_dates") or []) | venues.keys())
    if not dates:
        return
    labels = data.get("performance_venues") or {}
    st.subheader("Vorstellungen")
    counts: Counter[date] = Counter()
    for value in dates:
        try:
            counts[datetime.fromisoformat(value).date()] += 1
        except ValueError:
            continue
    with st.grid(2, min_column_width=280):
        with st.container():
            if counts:
                _render_performance_calendar(counts)
        with st.container():
            for value in dates:
                try:
                    formatted = datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M" if "T" in value else "%d.%m.%Y")
                except ValueError:
                    formatted = value
                venue = venues.get(value) or {}
                venue_name = venue.get("name") or labels.get(value) or labels.get(value[:10])
                parts = [escape(formatted)]
                if venue_name:
                    parts.append(escape(venue_name))
                if city := venue.get("address_locality"):
                    parts.append(escape(city))
                if owner := venue.get("organization"):
                    parts.append(entity_anchor(owner["name"], "organization", owner["id"]))
                st.markdown(" · ".join(parts), unsafe_allow_html=True)


def _render_performance_calendar(counts: Counter[date]) -> None:
    months = sorted({day.replace(day=1) for day in counts})
    current = date.today().replace(day=1)
    default = next((month for month in months if month >= current), months[-1])
    month = st.selectbox(
        "Monat",
        months,
        index=months.index(default),
        format_func=lambda value: f"{MONTHS[value.month - 1]} {value.year}",
        key="production_performance_month",
    )
    cells = [
        {"day": day, "weekday": WEEKDAYS[weekday], "week": week, "count": counts[date(month.year, month.month, day)]}
        for week, days in enumerate(Calendar().monthdayscalendar(month.year, month.month))
        for weekday, day in enumerate(days)
        if day
    ]
    base = alt.Chart(alt.InlineData(values=cells)).encode(
        x=alt.X("weekday:N", sort=list(WEEKDAYS), axis=alt.Axis(title=None, orient="top", labelAngle=0, ticks=False)),
        y=alt.Y("week:O", axis=None),
    )
    maximum = max(2, *counts.values())
    heatmap = base.mark_rect(cornerRadius=4, stroke="#f8faf8", strokeWidth=2).encode(
        color=alt.Color("count:Q", scale=alt.Scale(domain=[0, maximum], range=["#f1f5f2", "#1d5c4a"]), legend=None),
        tooltip=[alt.Tooltip("day:O", title="Tag"), alt.Tooltip("count:Q", title="Vorstellungen")],
    )
    numbers = base.mark_text().encode(
        text=alt.Text("day:O"),
        color=alt.condition(alt.datum.count > maximum / 2, alt.value("white"), alt.value("#172a21")),
    )
    st.altair_chart(
        (heatmap + numbers).properties(height=180),
        width="stretch",
        alt=f"Vorstellungen im {MONTHS[month.month - 1]} {month.year}",
    )


def render_production(data: dict) -> None:
    """Show the production, cast, related productions and citations in one view."""
    organization = data.get("organization") or {}
    memberships = _named_credits(data.get("memberships") or [])
    st.html("""
        <style>
        .st-key-production-intro h1 {
            font-size: clamp(2.5rem, 5vw, 4rem); line-height: 1.05; letter-spacing: -.035em;
        }
        .st-key-production-intro .st-key-entity-title button { opacity: .65; }
        .st-key-production-intro .rating-summary[data-average="true"] { opacity: 1 !important; }
        .st-key-production-intro .rating-summary[data-average="true"] .rating-value {
            font-size: 1.75rem; font-weight: 700; color: var(--st-green-color, #1d5c4a);
        }
        .st-key-production-intro [data-testid="stMarkdownContainer"]:has(> .production-theatre) {
            margin-bottom: 0;
        }
        .st-key-production-intro .production-theatre {
            display: flex; align-items: center;
        }
        .st-key-production-intro .production-theatre > span {
            display: inline-flex; flex-shrink: 0; align-items: center;
        }
        .st-key-production-actions [class*="st-key-card-controls-"],
        .st-key-production-anonymous-actions {
            background: color-mix(in srgb, var(--st-green-color, #1d5c4a) 7%, var(--st-background-color, #fcfcfa));
            border: 1px solid color-mix(in srgb, var(--st-green-color, #1d5c4a) 18%, transparent);
            border-radius: .6rem; justify-content: flex-start;
            padding: 0; gap: 0;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] button,
        .st-key-production-intro .st-key-production-anonymous-actions [data-testid="stPopoverButton"] {
            width: auto; min-width: 36px; height: 44px; min-height: 44px; padding: 0 .75rem; border-radius: 0;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] > :first-child button,
        .st-key-production-intro .st-key-production-anonymous-actions > :first-child button {
            border-radius: .55rem 0 0 .55rem;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] > :last-child button,
        .st-key-production-intro .st-key-production-anonymous-actions > :last-child button {
            border-radius: 0 .55rem .55rem 0;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] button > div {
            gap: .35rem;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] button p,
        .st-key-production-intro .st-key-production-anonymous-actions [data-testid="stPopoverButton"] p {
            position: static; width: auto; height: auto; margin: 0;
            display: block; overflow: visible; clip-path: none; white-space: nowrap;
            font-size: .875rem; line-height: 1.25;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"]
        button span[aria-hidden="true"][translate="no"] {
            width: 1.25rem; height: 1.25rem; font-size: 1.25rem;
        }
        .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"]
        button span[aria-hidden="true"][translate="no"]::after { width: 1.25rem; height: 1.25rem; }
        .st-key-production-friends {
            border-top: 1px solid var(--st-border-color, #ddd); padding-top: 1rem;
        }
        .production-friend-name {
            display: flex; align-items: center; width: 3.25rem; overflow-wrap: anywhere;
        }
        .production-friend-name a {
            color: var(--st-green-color, #1d5c4a); text-decoration: none;
        }
        .production-friend-initial {
            display: grid; place-items: center; width: 2rem; height: 2rem;
            border-radius: 50%; background: #e7eee9; color: #1d5c4a; font-weight: 600; object-fit: cover;
        }
        .st-key-production-friends a:has(> .production-friend-initial) { text-decoration: none; }
        .st-key-production-friends .rating-summary { font-size: 1rem !important; }
        .st-key-production-own-rating [data-testid="stFeedback"] { margin-left: -.1rem; }
        .st-key-production-own-rating [data-testid="stFeedback"] [role="radiogroup"] { gap: 0; }
        .st-key-production-own-rating [data-testid="stFeedback"] button {
            color: var(--st-green-color, #1d5c4a); flex: 0 0 1rem; min-width: 0; padding: 0;
        }
        .st-key-production-own-rating [data-testid="stFeedback"] button > span { width: 1rem; height: 1rem; }
        .st-key-production-own-rating [data-testid="stFeedback"] button > span > span { font-size: 1rem; }
        :is(.st-key-production-anonymous-actions, .st-key-production-review) [data-testid="stPopoverButton"] {
            width: 24px; min-width: 24px; height: 24px; min-height: 24px; padding: 0;
        }
        :is(.st-key-production-anonymous-actions, .st-key-production-review) [data-testid="stPopoverButton"] p {
            position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
            overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0;
        }
        :is(.st-key-production-anonymous-actions, .st-key-production-review)
        [data-testid="stPopoverButton"] > div > div[aria-hidden="true"] { display: none; }
        @media (max-width: 640px) {
            .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] button,
            .st-key-production-intro .st-key-production-anonymous-actions [data-testid="stPopoverButton"] {
                width: 44px; min-width: 44px; padding: 0;
            }
            .st-key-production-intro .st-key-production-actions [class*="st-key-card-controls-"] button p,
            .st-key-production-intro .st-key-production-anonymous-actions [data-testid="stPopoverButton"] p {
                position: absolute; width: 1px; height: 1px; margin: -1px;
                overflow: hidden; clip-path: inset(50%);
            }
        }
        </style>
    """)
    with st.container(key="production-intro", gap="small"):
        with st.container(gap="xsmall"):
            actions = _render_heading(data, organization, memberships)
        render_actions("production", data["id"], action_slot=actions, extra_action=lambda: render_together(data["id"]))
    sources = list(data.get("sources") or [])
    for label, url in (("Offizielle Seite", data.get("url")), ("Theater-Website", organization.get("url"))):
        if (valid_url := web_url(url)) and is_theapolis_url(valid_url):
            if not any(web_url(source.get("external_url")) == valid_url for source in sources):
                sources.append({"title": "Theapolis-Quelle", "external_url": valid_url, "link_only": True})
        else:
            render_web_link(label, url)

    _render_overview(data, memberships)
    _render_performances(data)
    _render_connections(data)
    details = st.expander("Technische Angaben", key=f"production_technical_{data['id']}", on_change="rerun")
    if details.open:
        with details:
            render_orif_download(next(iter(orif_documents([data])), None), data["name"], str(data["id"]))
            st.json(data)
    if sources:
        render_sources(sources, compact=True)
