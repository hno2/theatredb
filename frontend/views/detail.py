from urllib.parse import urlencode

import streamlit as st

from backend.config import DISCOVERY_KINDS
from backend.models import Text
from frontend.navigation import render_back_link
from frontend.public_data import get_entity_graph, get_production_taxonomy
from frontend.views.catalog import CATALOG_ROUTES, CATALOGS
from frontend.views.discovery import render_discovery
from frontend.views.organization import load_organization_profile, render_organization
from frontend.views.person import render_person
from frontend.views.production import render_production
from frontend.views.settings import theatre_filter_link_params, verified_only
from frontend.views.text import render_text_page

params = st.query_params.to_dict()
if route := st.session_state.get("_entity_route"):
    params.update(kind=route[1], id=route[2])


def _render_directory_link(kind: str | None) -> None:
    filter_query = urlencode(theatre_filter_link_params(), doseq=True)
    path = CATALOG_ROUTES.get(kind or "", "detail")
    label = CATALOGS[kind][1] if kind in CATALOGS else "Übersicht"
    directory_url = f"{path}?{filter_query}" if filter_query else path
    current_label = {"organization": "Theater", "person": "Person", "production": "Produktion", "text": "Text"}
    render_back_link(directory_url, label, current_label=current_label.get(kind or "", "Details"))


if params.get("id"):
    kind = params.get("kind")
    _render_directory_link(kind)
    if kind == "text":
        try:
            text = get_entity_graph(Text, params["id"], max_depth=2)
        except ValueError:
            st.error("Text nicht gefunden.")
            st.stop()
        render_text_page(text)
    elif kind not in DISCOVERY_KINDS:
        st.error("Unknown entity type.")
    else:
        _label, model = DISCOVERY_KINDS[kind]
        try:
            data = (
                load_organization_profile(params["id"], verified_only=verified_only())
                if kind == "organization"
                else get_entity_graph(model, params["id"], max_depth=1 if kind == "person" else 3)
            )
        except ValueError:
            if kind == "organization" and verified_only():
                st.info("Kein passendes Theater gefunden. Deaktiviere „Nur geprüfte Theater“ in den Einstellungen.")
            else:
                st.error("Not found")
            st.stop()
        else:
            if kind == "production":
                render_production({**data, "taxonomy": get_production_taxonomy(str(data["id"]))})
            elif kind == "organization":
                render_organization(data)
            else:
                render_person(data)
else:
    render_discovery(params.get("kind", "organization"))
