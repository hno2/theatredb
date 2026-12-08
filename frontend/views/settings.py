import streamlit as st

from frontend.focus import focused
from frontend.i18n import gettext_text as _
from frontend.public_data import public_facet_options

VERIFIED_ONLY = "verified_only"
SHARED_FORMS = "_shared_production_forms"


def verified_only() -> bool:
    """Keep the theatre filter across pages, including direct links that start a new session."""
    return st.session_state.setdefault(VERIFIED_ONLY, st.query_params.get(VERIFIED_ONLY) != "0")


def theatre_filter_link_params() -> dict[str, str | list[str]]:
    """Carry shared filters on links that reload the app."""
    params: dict[str, str | list[str]] = {} if verified_only() else {VERIFIED_ONLY: "0"}
    if focused():
        params["focus"] = "true"
    forms = st.query_params.get_all("tag_form")
    if "tag_form" in st.query_params:
        codes = {label: code for code, label in public_facet_options().get("form", [])}
        st.session_state[SHARED_FORMS] = [codes[label] for label in forms if label in codes]
    elif selected := st.session_state.get(SHARED_FORMS):
        labels = dict(public_facet_options().get("form", []))
        forms = [labels[code] for code in selected if code in labels]
    if forms:
        params["tag_form"] = forms
    return params


def _update_verified_only(key: str) -> None:
    st.session_state[VERIFIED_ONLY] = st.session_state[key]


def render_verified_toggle(key: str) -> None:
    """Render a control synchronized with the shared theatre filter."""
    st.session_state[key] = verified_only()
    st.toggle(
        _("Verified theatres only"),
        key=key,
        on_change=_update_verified_only,
        args=(key,),
    )
