"""Stable readable entity routes and browser-local return navigation."""

import re
from html import escape
from pathlib import Path
from unicodedata import normalize
from urllib.parse import quote, urlsplit

import streamlit as st
import streamlit.components.v2 as components

ENTITY_ROUTES = {
    "organization": "theater",
    "production": "produktion",
    "person": "person",
    "text": "text",
}
_ENTITY_PATH = re.compile(
    r"(?P<route>theater|produktion|person|text)-[a-z0-9-]+-"
    r"(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)


def entity_path(kind: str, entity_id: str, name: str) -> str:
    """Keep identity in the URL so duplicate names and later renames remain safe."""
    name = name.casefold().translate(str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"}))
    ascii_name = normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")[:80].rstrip("-") or "eintrag"
    return f"{ENTITY_ROUTES[kind]}-{slug}-{quote(entity_id, safe='')}"


def entity_route(url: str | None) -> tuple[str, str, str] | None:
    """Recognize a readable route, including apps served under a base URL path."""
    if not url:
        return None
    for path in reversed(urlsplit(url).path.split("/")):
        if match := _ENTITY_PATH.fullmatch(path):
            kind = next(kind for kind, route in ENTITY_ROUTES.items() if route == match["route"])
            return path, kind, match["id"]
    return None


def render_back_link(url: str, label: str, *, current_label: str = "") -> None:
    """Offer a real, keyboard-accessible fallback before browser history is available."""
    st.markdown(
        '<nav aria-label="Zurück" data-entity-navigation>'
        "<a data-entity-back "
        f'href="{escape(url, quote=True)}" target="_self">← Zurück zu {escape(label)}</a>'
        f"<span>{escape(current_label)}</span></nav>",
        unsafe_allow_html=True,
    )


_HISTORY = components.component(
    "navigation_history",
    js=(Path(__file__).with_name("navigation.js")).read_text(),
)


def render_history(filters: dict[str, str | list[str]]) -> None:
    """Remember navigation in this tab only, never on the server or in shared URLs."""
    route = st.session_state.get("_entity_route")
    kind, entity_id = (route[1], route[2]) if route else (st.query_params.get("kind"), st.query_params.get("id"))
    _HISTORY(
        key="navigation_history",
        data={
            "url": st.context.url,
            "query": st.query_params.to_dict(),
            "entity": f"{kind}:{entity_id}" if kind in ENTITY_ROUTES and entity_id else None,
            "filters": {key: value for key, value in filters.items() if key in {"verified_only", "focus"}},
        },
    )
