import streamlit as st

from backend.config import DISCOVERY_KINDS
from backend.entity_management import verified_organization_filter
from backend.models import Production
from frontend.public_data import catalog_page
from frontend.views.helpers import entity_link, theatre_city
from frontend.views.mentions import render_description
from frontend.views.organization import render_production_card
from frontend.views.settings import VERIFIED_ONLY, verified_only

PAGE_SIZE = 12


def _sync_page(source: str, target: str) -> None:
    st.session_state[target] = st.session_state[source]


def _reset_search(key: str, *, clear_verified: bool = False) -> None:
    st.session_state[key] = ""
    if clear_verified:
        st.session_state[VERIFIED_ONLY] = False
        st.query_params[VERIFIED_ONLY] = "0"


def render_pagination(page: int, pages: int, page_key: str, position: str) -> None:
    """Keep native pagination above and below results in sync."""
    if pages <= 1:
        return
    bottom_key = f"{page_key}_bottom"
    key, other_key = (page_key, bottom_key) if position == "top" else (bottom_key, page_key)
    st.pagination(pages, key=key, default=page, on_change=_sync_page, args=(key, other_key))
    st.caption(f"Seite {page} von {pages}")


@st.fragment
def render_discovery(initial_kind: str = "organization") -> None:
    """Offer direct detail links without requiring an entity selection first."""
    st.title("Theater und Produktionen entdecken")
    st.write("Einträge direkt öffnen oder nach Titel, Theater und Ort suchen.")
    kinds = list(DISCOVERY_KINDS)
    kind = st.radio(
        "Entdecken",
        kinds,
        index=kinds.index(initial_kind) if initial_kind in kinds else 0,
        format_func=lambda value: DISCOVERY_KINDS[value][0],
        horizontal=True,
    )
    label, model = DISCOVERY_KINDS[kind]
    query = st.text_input(
        "Person suchen" if kind == "person" else "Titel, Theater oder Ort suchen",
        key=f"discovery_search_{kind}",
        type="search",
        live="500ms",
    ).strip()
    if query:
        st.button(
            "Suche und Theaterfilter zurücksetzen" if kind == "organization" else "Suche zurücksetzen",
            key=f"discovery_reset_{kind}",
            on_click=_reset_search,
            kwargs={"clear_verified": kind == "organization"},
            args=(f"discovery_search_{kind}",),
        )
    only_verified = kind == "organization" and verified_only()
    page_key = f"discovery_page_{kind}_{only_verified}_{query}"
    page = st.session_state.get(page_key, 1)
    entries, total = catalog_page(
        model,
        query,
        [verified_organization_filter()] if only_verified else [],
        limit=PAGE_SIZE,
        offset=(page - 1) * PAGE_SIZE,
        sort_by="premiere" if model is Production else "name",
        descending=model is Production,
    )
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if page > pages:
        st.session_state[page_key] = pages
        st.rerun()
    st.caption(
        f"{total} Treffer · {label}. "
        + ("Neueste Premieren zuerst." if kind == "production" else "Nach Name sortiert.")
    )
    render_pagination(page, pages, page_key, "top")
    if not entries:
        if only_verified:
            st.info(
                "Keine geprüften Theater gefunden. Ändere die Suche oder deaktiviere den Filter in den Einstellungen."
            )
        else:
            st.info(
                "Keine Einträge gefunden. Versuche einen anderen Suchbegriff."
                if query
                else "Noch keine Einträge erfasst."
            )
    for entry in entries:
        if kind == "production":
            render_production_card(entry)
            continue
        with st.container(border=True):
            entity_link(entry["name"], kind, entry["id"])
            if kind == "organization":
                context = [
                    theatre_city(entry["name"], entry.get("address_locality")),
                    entry.get("address_country"),
                    entry.get("type"),
                ]
            else:
                context = [*(entry.get("type") or []), entry.get("nationality")]
            if any(context):
                st.text(" · ".join(filter(None, context)))
            if entry.get("description"):
                with st.expander("Beschreibung"):
                    render_description(entry["description"], kind, entry.get("id"))
    render_pagination(page, pages, page_key, "bottom")
