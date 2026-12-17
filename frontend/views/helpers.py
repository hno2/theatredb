import json
import math
import re
from html import escape
from unicodedata import normalize
from urllib.parse import urlencode

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend.data_quality import confirm_entity_quality
from backend.orif import ORIF_MEDIA_TYPE
from frontend.auth import principal
from frontend.i18n import gettext_text as _
from frontend.navigation import entity_path
from frontend.views.settings import theatre_filter_link_params


def render_entity_title(
    title: str,
    kind: str,
    entity_id: str | None,
    *,
    quality_verified_at: str | None = None,
) -> None:
    """Render a profile title with an admin-only edit shortcut."""
    st.set_page_config(page_title=f"{title} · Abendzettel")
    user = principal()
    if not (user and user.is_admin and entity_id):
        st.title(title)
        return
    st.html("""
        <style>
        .st-key-entity-title > div:first-child { flex: 0 1 fit-content; min-width: 0; }
        .st-key-edit_entity button p,
        .st-key-quality_confirm_entity button p {
            position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
            overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0;
        }
        </style>
    """)
    with st.container(key="entity-title", horizontal=True, vertical_alignment="center", gap="xsmall", wrap=False):
        st.title(title, width="content")
        if kind in {"production", "text"} and entity_id:
            label = "Prüfung erneut bestätigen" if quality_verified_at else "Datenqualität bestätigen"
            help_text = f"Zuletzt bestätigt: {quality_verified_at}" if quality_verified_at else label
            if st.button(
                label,
                icon=":material/fact_check:",
                help=help_text,
                type="tertiary",
                key="quality_confirm_entity",
                width=40,
            ):
                try:
                    confirm_entity_quality(kind, entity_id, str(user.id))
                except (ValueError, PermissionError, SQLAlchemyError) as exc:
                    st.error(f"Datenqualität konnte nicht bestätigt werden: {exc}")
                else:
                    st.rerun()
        if st.button(_("Edit"), icon=":material/edit:", help=_("Edit"), type="tertiary", key="edit_entity", width=40):
            page = {
                "organization": "organizations",
                "person": "persons",
                "production": "productions",
                "text": "texts",
            }[kind]
            st.switch_page(
                f"management/{page}.py",
                query_params={kind: entity_id, "tab": "Allgemein" if kind == "organization" else "Edit"},
            )


def render_orif_download(document: dict | list | None, name: str, entity_id: str) -> None:
    """Offer the entity as Open Repertoire (ORIF v2) JSON; ORIF requires a theatre per document."""
    if not document:
        st.caption("Kein Open-Repertoire-Export möglich: ORIF benötigt ein zugeordnetes Theater.")
        return
    slug = re.sub(r"\W+", "-", name).strip("-").lower() or entity_id
    st.download_button(
        "Open Repertoire (ORIF) herunterladen",
        json.dumps(document, ensure_ascii=False, indent=2),
        file_name=f"{slug}-orif.json",
        mime=ORIF_MEDIA_TYPE,
        icon=":material/download:",
        on_click="ignore",
        key=f"orif_{entity_id}",
        help="Open Repertoire Interchange Format v2 (https://buehnenverein.github.io/open-repertoire/)",
    )


def theatre_city(name: str, city: str | None) -> str:
    """Return the city only when it adds information to the theatre name."""
    city = (city or "").strip()
    normalized_city = normalize("NFC", " ".join(city.split())).casefold()
    normalized_name = normalize("NFC", " ".join(name.split())).casefold()
    adjective = {"münchen": "münchner", "bremen": "bremer", "dresden": "dresdner"}.get(normalized_city)
    return (
        ""
        if normalized_city in normalized_name or (adjective and re.search(rf"\b{adjective}\b", normalized_name))
        else city
    )


def theatre_label(name: str, city: str | None) -> str:
    """Format a theatre name with nonredundant city context."""
    return " · ".join(filter(None, (name, theatre_city(name, city))))


def render_tags(tags: list[str]) -> None:
    """Show source tags as wrapping, noninteractive pills."""
    if tags:
        with st.container(horizontal=True, gap="xsmall"):
            for tag in dict.fromkeys(tags):
                st.badge(tag, color="gray")


def has_coordinates(lat: float | None, lon: float | None) -> bool:
    """Accept only finite coordinates within geographic bounds, including zero."""
    return (
        lat is not None
        and lon is not None
        and math.isfinite(lat)
        and math.isfinite(lon)
        and -90 <= lat <= 90
        and -180 <= lon <= 180
    )


def entity_url(
    kind: str, entity_id: str, *, include_unverified: bool = False, path: str = "", name: str | None = None
) -> str:
    """Build the shared detail URL with current theatre filters."""
    filters = theatre_filter_link_params()
    if include_unverified:
        filters["verified_only"] = "0"
    if name:
        path = entity_path(kind, entity_id, name)
        query = urlencode(filters, doseq=True)
    else:
        query = urlencode({"kind": kind, "id": entity_id, **filters}, doseq=True)
    return f"{path}?{query}" if query else path


def entity_anchor(
    label: str,
    kind: str,
    entity_id: str,
    *,
    include_unverified: bool = False,
    path: str = "",
    name: str | None = None,
) -> str:
    """Build a same-tab entity link for use within a line of text."""
    url = entity_url(kind, entity_id, include_unverified=include_unverified, path=path, name=name or label)
    return f'<a href="{escape(url, quote=True)}" target="_self">{escape(label)}</a>'


def entity_link(label: str, kind: str, entity_id: str) -> None:
    """Link to an entity on the detail page, from any page."""
    st.markdown(entity_anchor(label, kind, entity_id, path="detail"), unsafe_allow_html=True)


def production_people(production: dict) -> dict[str, dict]:
    """Index credited people by identity, not role or display name."""
    return {
        str(membership["person"]["id"]): membership["person"]
        for membership in production.get("memberships") or []
        if (membership.get("person") or {}).get("id")
    }
