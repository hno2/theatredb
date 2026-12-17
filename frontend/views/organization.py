import ipaddress
import logging
import re
import socket
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from html import escape
from operator import itemgetter
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.response import addinfourl
from uuid import UUID
from zoneinfo import ZoneInfo

import streamlit as st

from backend.config import PERFORMER_ROLES, PRODUCTION_CARD_COLORS, canonical_role, role_label
from backend.data_quality import public_summary
from backend.date_precision import DatePrecision, date_interval, format_date, intervals_overlap
from backend.date_precision import parse_date as parse_domain_date
from backend.entity_management import entities_by_ids, get_organization_profile
from backend.models import Source
from backend.orif import orif_document
from frontend.focus import focused
from frontend.management.filters import (
    filter_panel,
    render_active_filters,
    render_form_filter_colors,
    render_sort,
)
from frontend.public_data import public_cache, public_facet_options
from frontend.views.catalog_map import theatre_map
from frontend.views.helpers import (
    entity_anchor,
    entity_link,
    has_coordinates,
    render_entity_title,
    render_orif_download,
    render_tags,
    theatre_city,
    theatre_label,
)
from frontend.views.mentions import render_description
from frontend.views.personal import render_card_actions, render_rating_summary
from frontend.views.settings import SHARED_FORMS
from frontend.views.together import render_follow

LOG = logging.getLogger(__name__)

_PRODUCTION_CARD_CSS = """
<style>
:is([class*="st-key-production-card-"], [class*="st-key-theatre-card-"]) {
    padding: 1rem; height: 100%; box-sizing: border-box; gap: .25rem; justify-content: space-between;
    border: 1px solid color-mix(in srgb, currentColor 20%, transparent); border-left-width: 5px; border-radius: 2px;
}
[class*="st-key-production-card-"] button { min-height: 0; padding: 0; line-height: 1; }
:is([class*="st-key-production-card-"], [class*="st-key-theatre-card-"]):has(.production-card-title a:hover),
:is([class*="st-key-production-card-"], [class*="st-key-theatre-card-"]):has(.production-card-title a:focus-visible) {
    border-top-color: currentColor; border-right-color: currentColor; border-bottom-color: currentColor;
}
[class*="st-key-theatre-card-"] { border-left-color: var(--st-green-color, #1d5c4a); }
.production-card { position: relative; }
.production-card-title { display: flex; align-items: start; gap: 1rem; margin-bottom: .75rem; }
.production-card-title h4 { margin: 0; padding: 0; font-size: 1.35rem; line-height: 1.35; }
.production-card-title a { color: inherit; text-decoration: none; overflow-wrap: anywhere; }
.production-card-title a::after { content: ""; position: absolute; inset: 0; z-index: 1; }
.production-card-chevron { margin-left: auto; font-size: 1.75rem; line-height: 1; }
.production-card p { margin: .5rem 0 0; }
.production-card-meta { font-size: .9rem; opacity: .8; }
[class*="st-key-production-card-"] .rating-summary[data-average="true"] :is(.rating-value, .rating-count) {
    display: none;
}
.production-card-theatre a, .production-card details { position: relative; z-index: 2; }
.production-card-theatre a { color: inherit; }
.production-card details { margin-top: .75rem; }
.production-card summary { cursor: pointer; }
.production-card-copy { white-space: pre-line; }
.production-card-tags { display: flex; flex-wrap: wrap; gap: .35rem; }
.production-card-tags span {
    padding: .1rem .35rem; font-size: .8rem;
    background: color-mix(in srgb, currentColor 8%, transparent);
}
.production-card-premiere {
    display: inline-block; padding: .1rem .5rem; border-radius: 999px; font-size: .85rem;
    background: color-mix(in srgb, currentColor 8%, transparent);
}
.production-card-premiere.blue { color: #2464be; background: #2464be20; }
.production-card-premiere.green { color: #1d5c4a; background: #1d5c4a20; }
</style>
"""

_PRODUCTION_CARD_CSS += (
    "<style>"
    + "".join(
        f'[class*="st-key-production-card-"]:has(.production-type-{kind}) {{ border-left-color: {color}; }}'
        for kind, (color, _) in PRODUCTION_CARD_COLORS.items()
    )
    + "</style>"
)


THEATRE_PRODUCTION_SORTS = {"premiere": ("Premiere", True), "name": ("Titel", False)}


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: object, code: int, msg: str, headers: object, newurl: str
    ) -> Request | None:
        return None


@public_cache
def load_organization_profile(entity_id: str, *, verified_only: bool = False) -> dict:
    """Reuse detached public profile data across reruns, for at most 30 seconds."""
    return get_organization_profile(entity_id, verified_only=verified_only, focused=focused())


def parse_date(value: str | None) -> date | None:
    """Read an ISO date or timestamp without shifting its calendar date."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None


def domain_date_interval(record: dict, field: str) -> tuple[datetime, datetime | None] | None:
    """Resolve a domain date without treating its start as an exact date."""
    value = record.get(field)
    if not value:
        return None
    try:
        parsed, inferred = parse_domain_date(value)
        return date_interval(parsed, DatePrecision(record.get(f"{field}_precision") or inferred))
    except ValueError:
        return None


def domain_date_label(record: dict, field: str) -> str:
    """Display only the precision recorded for a date."""
    value = record.get(field)
    if not value:
        return "Nicht hinterlegt"
    try:
        parsed, inferred = parse_domain_date(value)
        if f"{field}_precision" not in record and inferred == DatePrecision.MINUTE:
            inferred = DatePrecision.DAY
        return format_date(parsed, DatePrecision(record.get(f"{field}_precision") or inferred))
    except ValueError:
        return "Ungültiges Datum"


def historical_organization_name(organization: dict, production: dict) -> str | None:
    """Choose a historical name only when the complete premiere interval is certain."""
    premiere = domain_date_interval(production, "premiere")
    if not premiere or premiere[1] is None:
        return None
    names = set()
    for name in organization.get("alternative_names") or []:
        if name.get("kind") != "historical":
            continue
        start = domain_date_interval(name, "start_date")
        end = domain_date_interval(name, "end_date")
        if not start or not end:
            continue
        start_precision = name.get("start_date_precision") or parse_domain_date(name["start_date"])[1]
        end_precision = name.get("end_date_precision") or parse_domain_date(name["end_date"])[1]
        certain_start = start[1] if start_precision in ("year", "month") else start[0]
        certain_end = end[0] if end_precision in ("year", "month") else end[1]
        if (
            certain_start is not None
            and certain_end is not None
            and certain_start <= premiere[0]
            and premiere[1] <= certain_end
        ):
            names.add(name["name"])
    return next(iter(names)) if len(names) == 1 else None


def web_url(value: str | None) -> str | None:
    """Allow only absolute HTTP(S) links from source data."""
    if not value:
        return None
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not any(char.isspace() for char in value):
            return value
    except ValueError:
        return None
    return None


def favicon_url(value: str | None) -> str | None:
    """Build a favicon URL from a valid source URL without carrying its path or credentials."""
    if not (url := web_url(value)):
        return None
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname
    if not host:
        return None
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}/favicon.ico"


@st.cache_data(ttl=3600, max_entries=256)
def load_favicon(url: str) -> bytes | None:
    """Cache failures temporarily while keeping successful downloads on disk."""
    try:
        return _download_favicon(url)
    except OSError as error:
        LOG.warning("%s", error)
        return None


@st.cache_data(persist="disk", max_entries=256)
def _download_favicon(url: str) -> bytes | None:
    """Fetch a public favicon and persist successful downloads in Streamlit's disk cache."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.path != "/favicon.ico":
        return None
    addresses: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        for result in socket.getaddrinfo(parsed.hostname, port):
            address = result[4][0]
            if not isinstance(address, str):
                raise TypeError(f"Unexpected socket address for {parsed.hostname}")
            addresses.add(ipaddress.ip_address(address.split("%", maxsplit=1)[0]))
    except (OSError, TypeError, ValueError) as error:
        raise OSError(f"Cannot resolve favicon host {parsed.hostname}") from error
    if not addresses or any(not address.is_global for address in addresses):
        raise OSError(f"Skipping favicon from non-public host {parsed.hostname}")
    opener = build_opener(_NoRedirectHandler(), ProxyHandler({}))
    try:
        # ruff: ignore[suspicious-url-open-usage] - scheme validated above
        request = Request(url, headers={"User-Agent": "TheatreDB/0.1"})
        with opener.open(request, timeout=5) as response:
            return _favicon_image(response, parsed.hostname)
    except OSError as error:
        raise OSError(f"Cannot load favicon from {parsed.hostname}: {error}") from error


def _favicon_image(response: addinfourl, host: str) -> bytes:
    if not response.headers.get_content_type().startswith("image/"):
        raise OSError(f"Ignoring non-image favicon response from {host}")
    image = response.read(64 * 1024 + 1)
    if len(image) > 64 * 1024:
        raise OSError(f"Ignoring oversized favicon response from {host}")
    return image


def production_dates(productions: list[dict]) -> tuple[list[tuple[date, dict]], list[dict]]:
    """Separate dated productions from entries without a usable premiere date."""
    dated = []
    undated = []
    for production in productions:
        premiere = parse_date(production.get("premiere"))
        if premiere is None and production.get("premiere_year"):
            premiere = date(production["premiere_year"], 1, 1)
        if premiere is None:
            undated.append(production)
        else:
            dated.append((premiere, production))
    return dated, undated


def premiere_label(production: dict) -> str:
    """Display actual precision, never a made-up day for a year-only premiere."""
    if production.get("premiere"):
        label = domain_date_label(production, "premiere")
        return "Nicht hinterlegt" if label == "Ungültiges Datum" else label
    return str(production["premiere_year"]) if production.get("premiere_year") else "Nicht hinterlegt"


def upcoming_performance_text(production: dict, *, now: datetime | None = None) -> str | None:
    """Summarize the next two future performances without repeating the premiere."""
    local_now = now or datetime.now(ZoneInfo("Europe/Berlin"))
    if local_now.tzinfo is not None:
        local_now = local_now.astimezone(ZoneInfo("Europe/Berlin")).replace(tzinfo=None)

    premiere_value = production.get("premiere")
    premiere = parse_date(premiere_value) if isinstance(premiere_value, str) and len(premiere_value) >= 10 else None
    performances = []
    for value in production.get("performance_dates") or []:
        try:
            performance = datetime.fromisoformat(value)
        except TypeError, ValueError:
            LOG.warning("Invalid performance date: %r", value)
            continue
        if performance.tzinfo is not None:
            performance = performance.astimezone(ZoneInfo("Europe/Berlin")).replace(tzinfo=None)
        if performance.date() == premiere:
            continue
        if performance.date() < local_now.date():
            continue
        if "T" in value and performance < local_now:
            continue
        performances.append((performance, "T" in value))

    performances.sort(key=itemgetter(0))
    if not performances:
        return None

    labels = [
        performance.strftime("%d.%m.%Y %H:%M" if has_time else "%d.%m.%Y") for performance, has_time in performances[:2]
    ]
    remaining = len(performances) - len(labels)
    suffix = f" (+{remaining} weitere)" if remaining else ""
    return f"{', '.join(labels)}{suffix}"


def is_theapolis_url(url: str) -> bool:
    """Identify archive links that should not be labeled as official theatre sites."""
    host = urlsplit(url).hostname or ""
    return host == "theapolis.de" or host.endswith(".theapolis.de")


def render_web_link(label: str, value: str | None, *, official: bool = False) -> None:
    """Render a source-provided URL or explicitly flag an unusable one."""
    if url := web_url(value):
        if official and is_theapolis_url(url):
            st.link_button("Theapolis-Quelle", url, icon=":material/open_in_new:")
            return
        st.link_button(label, url, icon=":material/open_in_new:")
    elif value:
        st.warning(f"{label}: Kein gültiger HTTP(S)-Link hinterlegt.")


def render_location(data: dict) -> None:
    """Show an address and map, keeping missing location data explicit."""
    st.subheader("Standort")
    st.caption("Adresse der Organisation; nicht zwingend eine Spielstätte.")
    address_column, map_column = st.columns([1, 2], gap="large")
    with address_column:
        if data.get("street_address"):
            st.text(data["street_address"])
        locality = " ".join(str(data[field]) for field in ("postal_code", "address_locality") if data.get(field))
        if locality:
            st.text(locality)
        if data.get("region") and data["region"] != data.get("address_locality"):
            st.text(data["region"])
        if data.get("address_country"):
            st.text(data["address_country"])
        if not any(
            data.get(field)
            for field in ("street_address", "postal_code", "address_locality", "region", "address_country")
        ):
            st.caption("Noch keine Adresse hinterlegt.")
        render_web_link("Website", data.get("url"), official=True)
        render_web_link("Spielplan", data.get("url_plays"), official=True)
    with map_column:
        if has_coordinates(data.get("latitude"), data.get("longitude")):
            theatre_map(
                [{"id": str(data["id"]), "name": data["name"], "lat": data["latitude"], "lon": data["longitude"]}],
                key="organization_location_map",
                zoom=12,
                height=300,
                label=f"Standort: {data['name']}",
            )
        else:
            st.info("Für dieses Theater sind noch keine gültigen Standortkoordinaten hinterlegt.")
    if data.get("description"):
        render_description(data["description"], "organization", data.get("id"))


def production_card_heading(label: str, production_id: str, *, name: str | None = None) -> str:
    """Reuse the stretched production link and chevron in compact staging cards."""
    title = entity_anchor(label, "production", production_id, path="detail", name=name)
    return (
        f'<div class="production-card-title"><h4>{title}</h4>'
        '<span class="production-card-chevron" aria-hidden="true">&#8250;</span></div>'
    )


def render_production_card_content(
    production_id: str,
    content: str,
    tags: list[str] | None = None,
    *,
    card_tags: list[str] | None = None,
    actions: Callable[[], None] | None = None,
) -> None:
    """Share card styling and personal controls across production previews."""
    normalized = {" ".join(tag.casefold().split()) for tag in (card_tags if card_tags is not None else tags or [])}
    kind = next(
        (
            kind
            for kind, (_, aliases) in PRODUCTION_CARD_COLORS.items()
            if normalized.intersection(a.casefold() for a in aliases)
        ),
        None,
    )
    if kind and card_tags is not None:
        aliases = {alias.casefold() for alias in PRODUCTION_CARD_COLORS[kind][1]}
        if not any(" ".join(tag.casefold().split()) in aliases for tag in tags or []):
            tags = [*(tags or []), next(tag for tag in card_tags if " ".join(tag.casefold().split()) in aliases)]
    with st.container(key=f"production-card-{production_id}"):
        marker = f'<span class="production-type-{kind}" hidden></span>' if kind else ""
        st.html(_PRODUCTION_CARD_CSS + content + marker)
        if actions is not None:
            if tags:
                render_tags(tags)
            actions()
        else:
            render_rating_summary("production", production_id)
            with st.container(horizontal=True, horizontal_alignment="right", vertical_alignment="center"):
                if tags:
                    badges = "".join(f"<span>{escape(tag)}</span>" for tag in dict.fromkeys(tags))
                    st.html(f'<div class="production-card-tags">{badges}</div>')
                render_card_actions(production_id)


def render_production_card(
    production: dict, *, show_organization: bool = True, person_profile: bool = False, theatre_profile: bool = False
) -> None:
    """Make the card a detail link while keeping theatre links independently usable."""
    parts = [
        '<article class="production-card">',
        production_card_heading(production["name"], str(production["id"])),
    ]
    organization = production.get("organization") or {}
    if organization and show_organization:
        label = theatre_label(organization["name"], organization.get("address_locality"))
        theatre = entity_anchor(label, "organization", organization["id"], path="detail")
        parts.append(f'<p class="production-card-theatre">{theatre}</p>')
    if theatre_profile:
        if credits := production_credit_line(production, html=True):
            parts.append(f'<p class="production-card-meta">{credits}</p>')
        parts.append(_production_premiere_html(production))
        details = []
        if production.get("suggested_min_age") is not None:
            details.append(f"Ab {production['suggested_min_age']} Jahren")
        if production.get("duration") is not None:
            details.append(f"{production['duration']} Minuten")
        if details:
            parts.append(f'<p class="production-card-meta">{escape(" · ".join(details))}</p>')
    elif person_profile:
        parts.append(_production_premiere_html(production))
        directors = {
            str(person.get("id") or person["name"]): person["name"]
            for membership in production.get("memberships") or []
            if canonical_role(membership.get("role_name")) == "director"
            and (person := membership.get("person") or {}).get("name")
        }
        if directors:
            parts.append(f'<p class="production-card-meta">Regie: {escape(", ".join(directors.values()))}</p>')
    else:
        parts.extend(_production_summary_html(production))
        if critics := production.get("critics"):
            reviews = "".join(f'<p class="production-card-copy">{escape(critic)}</p>' for critic in critics)
            parts.append(f"<details><summary>Kritiken</summary>{reviews}</details>")
    parts.append("</article>")
    render_production_card_content(
        str(production["id"]), "".join(parts), production.get("tags"), card_tags=production.get("card_tags")
    )


def _production_premiere_html(production: dict) -> str:
    premiere = parse_date(production.get("premiere"))
    if premiere or production.get("premiere_year"):
        label = f"Premiere: {premiere_label(production)}"
    elif production.get("premiere"):
        label = f"Ungültiges Premierendatum: {production['premiere']}"
    else:
        label = "Premiere nicht hinterlegt"
    performances = upcoming_performance_text(production)
    content = " · ".join(filter(None, (label, performances)))
    attributes = 'role="alert"' if production.get("premiere") and not premiere else 'class="production-card-meta"'
    return f"<p {attributes}>{escape(content)}</p>"


def _production_summary_html(production: dict) -> list[str]:
    parts = [_production_premiere_html(production)]
    details = []
    if production.get("duration") is not None:
        details.append(f"{production['duration']} Minuten")
    if production.get("suggested_min_age") is not None:
        details.append(f"Ab {production['suggested_min_age']} Jahren")
    if details:
        parts.append(f'<p class="production-card-meta">{escape(" · ".join(details))}</p>')
    texts = production.get("texts") or ([production["text"]] if production.get("text") else [])
    text_titles = [text["title"] for text in texts if text.get("title")]
    if text_titles:
        label = "Textgrundlagen" if len(text_titles) > 1 else "Textgrundlage"
        parts.append(f'<p class="production-card-meta">{label}: {escape(", ".join(text_titles))}</p>')
    credits = dict.fromkeys(
        (role_label(membership.get("role_name")), membership["person"]["name"])
        for membership in production.get("memberships") or []
        if (membership.get("person") or {}).get("name") and membership.get("role_name")
    )
    if credits:
        parts.append(
            '<p class="production-card-meta">'
            + escape(" · ".join(f"{role}: {name}" for role, name in credits))
            + "</p>"
        )
    return parts


def production_credit_line(production: dict, *, html: bool = False) -> str:
    """Group distinct directors first, followed by performers, preserving source order."""
    groups: dict[str, dict[str, str]] = {"director": {}, "actor": {}}
    for membership in production.get("memberships") or []:
        role = canonical_role(membership.get("role_name"))
        if role in PERFORMER_ROLES:
            role = "actor"
        person = membership.get("person") or {}
        if role in groups and person.get("name"):
            name = escape(person["name"]) if html else re.sub(r"([\\`*_{}\[\]()<>#!|])", r"\\\1", person["name"])
            groups[role].setdefault(str(person.get("id") or person["name"]), name)
    parts = []
    if groups["director"]:
        parts.append(
            "Regie: "
            + ", ".join(f"<strong>{name}</strong>" if html else f"**{name}**" for name in groups["director"].values())
        )
    if groups["actor"]:
        parts.append("mit " + ", ".join(groups["actor"].values()))
    return " · ".join(parts)


def age_label(production: dict) -> str:
    """Label missing age guidance distinctly from an age-zero recommendation."""
    age = production.get("suggested_min_age")
    return f"Ab {age} Jahren" if age is not None else "Nicht hinterlegt"


def filter_productions(
    productions: list[dict],
    search: str,
    person: str,
    ages: list[str],
    premiere_range: tuple[date, ...],
    tags: list[str] | None = None,
    forms: list[str] | None = None,
) -> list[dict]:
    """Combine literal title, credited-person, age and inclusive premiere filters."""
    matching = []
    for production in productions:
        if search.casefold() not in production["name"].casefold():
            continue
        if (
            (ages and age_label(production) not in ages)
            or (tags and not set(tags).intersection(production.get("tags") or []))
            or (forms and not set(forms).intersection(production.get("form_codes") or []))
        ):
            continue
        texts = production.get("texts") or ([production["text"]] if production.get("text") else [])
        contributors = [
            *(production.get("memberships") or []),
            *(contribution for text in texts for contribution in (text.get("contributions") or [])),
        ]
        if person and not any(
            person.casefold() in (contribution.get("person") or {}).get("name", "").casefold()
            for contribution in contributors
        ):
            continue
        premiere = domain_date_interval(production, "premiere")
        if len(premiere_range) == 2:
            if premiere is not None:
                start = datetime.combine(premiere_range[0], time.min)
                end = (
                    datetime.combine(premiere_range[1] + timedelta(days=1), time.min)
                    if premiere_range[1] < date.max
                    else None
                )
                if not intervals_overlap(premiere, (start, end)):
                    continue
            elif year := production.get("premiere_year"):
                if not premiere_range[0].year <= year <= premiere_range[1].year:
                    continue
            else:
                continue
        matching.append(production)
    return matching


def filter_and_sort_productions(
    productions: list[dict],
    scope_id: str,
    *,
    empty_message: str = "Keine Produktionen gefunden. Setze die Filter zurück oder ändere die Suche.",
    theatre_profile: bool = False,
) -> tuple[list[dict], str]:
    """Render the shared production filters and return ordered results and a pagination key."""
    search = st.text_input(
        "Produktionen durchsuchen",
        placeholder="Nach Titel suchen",
        key=f"production_search_{scope_id}",
        bind="query-params",
        type="search",
        live="500ms",
    ).strip()
    keys = {
        "Altersempfehlung": f"production_ages_{scope_id}",
        "Schlagworte": f"production_tags_{scope_id}",
        "Premiere im Zeitraum": f"production_dates_{scope_id}",
        "Person": f"production_person_{scope_id}",
    }
    if theatre_profile:
        keys["Sparte"] = "tag_form"
    toolbar = st.container(horizontal=True, vertical_alignment="top", gap="medium")
    with toolbar, filter_panel(f"production_filters_{scope_id}", len(keys)) as grid:
        ratings = sorted({row["suggested_min_age"] for row in productions if row.get("suggested_min_age") is not None})
        age_options = [f"Ab {age} Jahren" for age in ratings]
        if any(row.get("suggested_min_age") is None for row in productions):
            age_options.append("Nicht hinterlegt")
        with grid.cell():
            ages = st.multiselect("Altersempfehlung", age_options, key=keys["Altersempfehlung"], bind="query-params")
        with grid.cell():
            tags = st.multiselect(
                "Schlagworte",
                sorted({tag for row in productions for tag in row.get("tags") or []}),
                key=keys["Schlagworte"],
                bind="query-params",
                help="Ein Treffer muss mindestens eines der gewählten Schlagworte haben.",
            )
        dated, _ = production_dates(productions)
        dates = [premiere for premiere, _ in dated]
        dates.extend(
            (interval[1] - timedelta(microseconds=1)).date() if interval[1] else date.max
            for row in productions
            if (interval := domain_date_interval(row, "premiere"))
        )
        dates.extend(
            date(row["premiere_year"], 12, 31)
            for row in productions
            if row.get("premiere_year") and parse_date(row.get("premiere")) is None
        )
        with grid.cell():
            premiere_range = st.date_input(
                "Premiere im Zeitraum",
                value=[],
                min_value=min(dates) if dates else None,
                max_value=max(dates) if dates else None,
                format="DD.MM.YYYY",
                key=keys["Premiere im Zeitraum"],
                bind="query-params",
                disabled=not dates,
                help="Start- und Enddatum einschließen. Ohne Auswahl bleiben auch undatierte Produktionen sichtbar.",
            )
        with grid.cell():
            person = st.text_input(
                "Person suchen",
                placeholder="Name aus Besetzung, Team oder Textbeiträgen",
                key=keys["Person"],
                bind="query-params",
                type="search",
                live="500ms",
            ).strip()
        forms: list[str] = []
        form_labels = dict(public_facet_options().get("form", [])) if theatre_profile else {}
        if theatre_profile:
            with grid.cell():
                render_form_filter_colors(form_labels)
                forms = st.multiselect(
                    "Profil: Sparte",
                    list(form_labels),
                    key="tag_form",
                    bind="query-params",
                    format_func=lambda code: form_labels.get(code, code),
                    placeholder="Auswählen",
                    help="Mindestens eines der gewählten Merkmale; mehrere Merkmalsgruppen müssen alle zutreffen.",
                )
            previous_forms = st.session_state.get(SHARED_FORMS)
            st.session_state[SHARED_FORMS] = forms
            if previous_forms is not None and previous_forms != forms:
                st.rerun()
        active = {
            label: value
            for label, value in zip(
                keys,
                (ages, tags, premiere_range, person, forms)
                if theatre_profile
                else (ages, tags, premiere_range, person),
                strict=True,
            )
            if value
        }
    with toolbar:
        sort_by, descending = render_sort(
            THEATRE_PRODUCTION_SORTS, key=f"production_order_{scope_id}", shareable=True, label_visibility="collapsed"
        )
    if len(premiere_range) == 1:
        st.info("Bitte auch das Enddatum wählen. Der Zeitraumfilter ist noch nicht aktiv.")
    matching = filter_productions(productions, search, person, ages, premiere_range, tags, forms)
    dated, undated = production_dates(matching)
    dated.sort(key=lambda item: (item[0], item[1]["name"].casefold()), reverse=descending)
    ordered = [row for _, row in dated] + sorted(undated, key=lambda row: row["name"].casefold())
    if sort_by == "name":
        ordered.sort(key=lambda row: row["name"].casefold(), reverse=descending)
    resets = {label: {keys[label]: "" if label == "Person" else []} for label in active}
    if search:
        active["Suche"] = search
        resets["Suche"] = {f"production_search_{scope_id}": ""}
    render_active_filters(
        active,
        resets,
        key=f"production_filters_{scope_id}",
        count=f"{len(matching)} von {len(productions)} Produktionen",
    )
    if not matching:
        st.info(empty_message)
    page_key = (
        f"theatre_page_{scope_id}_{search}_{person}_{ages}_{premiere_range}_{tags}_{forms}_{sort_by}_{descending}"
    )
    return ordered, page_key


@st.fragment
def render_production_list(productions: list[dict], organization_id: str) -> None:
    """Filter while typing without rerendering the theatre's map and other tabs."""
    st.subheader("Produktionen")
    st.caption(
        "Erfasste Produktionen, kein vollständiger Spielplan. Premieren sind keine aktuellen Aufführungstermine."
    )
    if not productions:
        st.info("Für dieses Theater sind noch keine Produktionen erfasst.")
        return
    ordered, page_key = filter_and_sort_productions(productions, organization_id, theatre_profile=True)
    if not ordered:
        return
    page = st.pagination((len(ordered) + 11) // 12, key=page_key, bind="query-params") if len(ordered) > 12 else 1
    grid = st.grid(3, min_column_width=280, gap="medium")
    for production in ordered[(page - 1) * 12 : page * 12]:
        with grid.cell():
            render_production_card(production, show_organization=False, theatre_profile=True)


def _render_compact_source(source: dict, name: str, url: str | None, metadata: list[str]) -> None:
    title = source.get("title") or name
    details = [] if source.get("link_only") else metadata
    if title != name and not source.get("link_only"):
        details = [name, *details]
    citation = escape(title)
    if url:
        citation = f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{citation}</a>'
    elif source.get("external_url"):
        details.append("Kein gültiger HTTP(S)-Link hinterlegt.")
    else:
        details.append("Kein direkter Quellenlink hinterlegt.")
    line = " · ".join([citation, *(escape(item) for item in details)])
    st.markdown(f"<p>{line}</p>", unsafe_allow_html=True)


def _render_source_with_icon(
    source: dict, name: str, icon: str | None, url: str | None, metadata: list[str], date_warning: str | None
) -> None:
    with st.container():
        icon_column, content_column = st.columns([1, 20], vertical_alignment="center")
        with icon_column:
            if icon:
                image = load_favicon(icon)
                if image:
                    st.image(image, width=24, alt=f"Favicon {name}")
        with content_column:
            st.text(name)
            if source.get("title") and source["title"] != name:
                st.caption(source["title"])
            if date_warning:
                st.warning(date_warning)
            st.caption(" · ".join(metadata))
            if url:
                st.link_button("Quelle öffnen", url, type="tertiary")
            else:
                render_web_link("Quelle öffnen", source.get("external_url"))
            if not source.get("external_url"):
                st.caption("Kein direkter Quellenlink hinterlegt.")


def _render_source(source: dict, source_record: Source | None, *, compact: bool) -> None:
    url = web_url(source.get("external_url"))
    name = (
        (source_record.name if source_record else None)
        or (urlsplit(url).hostname if url else None)
        or "Unbekannte Quelle"
    )
    metadata = ["Geprüft" if source.get("reviewed") else "Noch nicht geprüft"]
    date_warning = None
    if source.get("sourced_at"):
        sourced_at = parse_date(source["sourced_at"])
        if sourced_at is not None:
            metadata.append(f"Erfasst am {sourced_at:%d.%m.%Y}")
        else:
            date_warning = f"Ungültiges Erfassungsdatum: {source['sourced_at']}"
    if compact:
        _render_compact_source(source, name, url, [*metadata, date_warning] if date_warning else metadata)
    else:
        icon = favicon_url(source_record.base_url if source_record else None) or favicon_url(url)
        _render_source_with_icon(source, name, icon, url, metadata, date_warning)


def render_sources(sources: list[dict], *, compact: bool = False) -> None:
    """Show provenance as readable citations instead of serialized source records."""
    st.subheader("Quellen & Nachweise")
    if not compact:
        st.caption(
            "Externe Belege zu diesem Eintrag. „Geprüft“ bezeichnet die Prüfung des verknüpften Quelldatensatzes."
        )
    if not sources:
        st.info("Für diesen Eintrag sind noch keine Quellen hinterlegt.")
        return
    source_records = {
        str(source.id): source
        for source in entities_by_ids(
            Source, {UUID(str(item["source_id"])) for item in sources if item.get("source_id")}
        )
    }
    with st.container(gap="xsmall" if compact else "small"):
        for source in sources:
            _render_source(source, source_records.get(str(source.get("source_id"))), compact=compact)


def render_organization(data: dict) -> None:
    """Render a German theatre profile with location, premiere timeline and citations."""
    render_entity_title(data["name"], "organization", data.get("id"))
    if data.get("id"):
        render_follow(data["id"])
    context = list(
        filter(
            None,
            (theatre_city(data["name"], data.get("address_locality")), data.get("address_country"), data.get("type")),
        )
    )
    if context:
        st.text(" · ".join(context))
    render_tags(data.get("tags") or [])
    history = []
    if data.get("founded"):
        history.append(f"Gegründet {domain_date_label(data, 'founded')}")
    elif data.get("founded_year") is not None:
        history.append(f"Gegründet {data['founded_year']}")
    if data.get("closed"):
        history.append(f"Geschlossen {domain_date_label(data, 'closed')}")
    elif data.get("closed_year") is not None:
        history.append(f"Geschlossen {data['closed_year']}")
    if history:
        st.caption(" · ".join(history))
    productions = data.get("productions") or []
    dated, _ = production_dates(productions)
    sources = data.get("sources") or []
    metrics = [
        ("Produktionen", len(productions)),
        ("Mit Premierendatum", len(dated)),
        ("Quellennachweise", len(sources)),
    ]
    for column, (label, value) in zip(st.columns(3), metrics, strict=True):
        column.metric(label, value)
    st.space("small")
    render_location(data)
    st.divider()
    season_years = {
        row["season_start_year"]
        for row in [*(data.get("season_people") or []), *(data.get("season_productions") or [])]
    }
    production_tab, season_tab, house_tab, source_tab = st.tabs(
        [
            f"Produktionen :grey-badge[{len(productions)}]",
            f"Spielzeiten :grey-badge[{len(season_years)}]",
            "Spielstätten & Menschen",
            f"Quellen & Nachweise :grey-badge[{len(sources)}]",
        ],
        key=f"organization_tabs_{data['id']}",
        bind="query-params",
    )
    with production_tab:
        render_production_list(productions, str(data["id"]))
    with season_tab:
        render_seasons(data)
    with source_tab:
        render_sources(sources)
    with house_tab:
        render_house(data)
    with st.expander("Technische Angaben"):
        st.caption("Interne Kennung dieses Eintrags")
        st.code(str(data["id"]), language=None)
        render_orif_download(orif_document(data, productions), data["name"], str(data["id"]))


def render_quality_summary(data: dict) -> None:
    """Show editorial coverage separately from programme freshness and source review."""
    summary = public_summary(data, data.get("season_checks") or [])
    with st.container(border=True):
        st.subheader("Datenqualität")
        st.text(summary["general_label"])
        st.text(summary["history_label"])
        st.text(summary["season_label"])
        if summary["update_reason"]:
            st.warning(summary["update_reason"])
        if summary["evidence"]:
            with st.expander("Belege zur Prüfung"):
                for evidence in dict.fromkeys(summary["evidence"]):
                    if url := web_url(evidence):
                        st.link_button("Prüfquelle öffnen", url)
                    else:
                        st.text(evidence)


def render_organization_names(names: list[dict]) -> None:
    """Show alternative and historical names with their recorded evidence."""
    if names:
        st.subheader("Weitere Namen")
        for name in names:
            st.text(name["name"])
            details = ["Historischer Name" if name["kind"] == "historical" else "Alternativname / Abkürzung"]
            for field, label in (("start_date", "ab"), ("end_date", "bis")):
                if name.get(field):
                    details.append(f"{label} {domain_date_label(name, field)}")
            st.caption(" · ".join(details))
            if name.get("evidence"):
                st.caption(f"Beleg: {name['evidence']}")


def render_house(data: dict) -> None:  # ruff: ignore[complex-structure]
    """Show recorded venues and memberships without claiming current employment."""
    render_organization_names(data.get("alternative_names") or [])
    if "physical_venues" in data:
        physical_venues = data["physical_venues"]
        st.subheader(f"Spielstätten :grey-badge[{len(physical_venues)}]")
        if not physical_venues:
            st.info("Noch keine Spielstätten hinterlegt.")
        for venue in physical_venues:
            with st.container(border=True):
                st.text(venue["name"])
                if (owner := venue.get("organization")) and owner["id"] != data["id"]:
                    st.markdown(
                        "Betrieben von " + entity_anchor(owner["name"], "organization", owner["id"]),
                        unsafe_allow_html=True,
                    )
                address = ", ".join(
                    filter(
                        None,
                        [
                            venue.get("street_address"),
                            " ".join(filter(None, [venue.get("postal_code"), venue.get("address_locality")])),
                            venue.get("address_country"),
                        ],
                    )
                )
                if address:
                    st.caption(address)
                st.caption(
                    f"Plätze: {venue['capacity']}"
                    if venue.get("capacity") is not None
                    else "Platzzahl nicht hinterlegt"
                )
    else:
        venues = data.get("venues") or []
        if isinstance(venues, dict):
            venues = [venues]
        st.subheader(f"Spielstätten :grey-badge[{sum(len(venue) for venue in venues)}]")
        if not venues:
            st.info("Noch keine Spielstätten hinterlegt.")
        for venue in venues:
            for name, seats in venue.items():
                with st.container(border=True):
                    st.text(name)
                    st.caption(f"Plätze: {seats}" if seats else "Platzzahl nicht hinterlegt")
    memberships = data.get("memberships") or []
    people = {person["id"] for membership in memberships if (person := membership.get("person") or {}).get("id")}
    st.subheader(f"Menschen am Theater :grey-badge[{len(people)}]")
    st.caption("Erfasste Zugehörigkeiten, keine vollständige oder automatisch aktuelle Ensembleliste.")
    if not memberships:
        st.info("Noch keine Zugehörigkeiten hinterlegt.")
    for membership in memberships:
        with st.container(border=True):
            render_membership(membership)


def render_seasons(data: dict) -> None:
    """Show explicitly recorded season programmes and people."""
    people = data.get("season_people") or []
    productions = data.get("season_productions") or []
    years = sorted({row["season_start_year"] for row in [*people, *productions]}, reverse=True)
    if not years:
        st.info("Noch keine Spielzeiten erfasst.")
        return
    year = st.selectbox(
        "Spielzeit",
        years,
        format_func=lambda value: f"{value}/{(value + 1) % 100:02d}",
        key=f"public_season_{data['id']}",
        bind="query-params",
    )
    st.caption("Nur ausdrücklich erfasste Einträge; keine vollständige Spielplan- oder Ensembleliste.")
    season_productions = [row for row in productions if row["season_start_year"] == year]
    st.subheader(f"Produktionen :grey-badge[{len(season_productions)}]")
    if not season_productions:
        st.info("Keine Produktionen für diese Spielzeit erfasst.")
    for row in season_productions:
        entity_link(row["name"], "production", row["production_id"])
        label = "Premiere" if row["kind"] == "premiere" else "Wiederaufnahme"
        st.caption(f"{label} · {date.fromisoformat(row['date']):%d.%m.%Y}" if row["date"] else label)
    season_people = [row for row in people if row["season_start_year"] == year]
    st.subheader(f"Ensemble & Leitung :grey-badge[{len(season_people)}]")
    if not season_people:
        st.info("Keine Personen für diese Spielzeit erfasst.")
    for row in season_people:
        entity_link(row["name"], "person", row["person_id"])
        labels = (["Ensemble"] if row["ensemble"] else []) + row["functions"]
        if labels:
            st.caption(" · ".join(labels))


def render_membership(membership: dict) -> None:
    """Link one recorded theatre membership and retain its documented dates."""
    person = membership.get("person") or {}
    if person.get("id"):
        entity_link(person["name"], "person", person["id"])
    else:
        st.warning("Zugehörigkeit ohne verknüpfte Person.")
    if membership.get("role"):
        st.text(role_label(membership["role"]))
    dates = []
    for field, label in (("start_date", "Beginn"), ("end_date", "Ende")):
        if membership.get(field):
            value = parse_date(membership[field])
            if value:
                dates.append(f"{label}: {domain_date_label(membership, field)}")
            else:
                st.warning(f"Ungültiges Datum: {membership[field]}")
    if dates:
        st.caption(" · ".join(dates))
