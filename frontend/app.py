from pathlib import Path

import streamlit as st

from frontend.analytics import render_tracker
from frontend.auth import current_user, login_button, restore_login_intent
from frontend.i18n import gettext_text as _
from frontend.navigation import entity_route, render_history
from frontend.views.settings import theatre_filter_link_params

_STATIC = Path(__file__).parent / "static"
st.set_page_config(page_title="Abendzettel", page_icon=str(_STATIC / "abendzettel-favicon.svg"), layout="wide")
st.logo(str(_STATIC / "abendzettel-wordmark.svg"), size="large")
st.html("""
    <style>
    /* shortcut: Streamlit has no content-padding API; recheck this selector after upgrades. */
    [data-testid="stMainBlockContainer"] { padding-top: 4rem; }
    nav[data-entity-navigation] {
        display: flex; align-items: center; justify-content: space-between;
        gap: 1rem; margin-bottom: .5rem; font-size: .875rem;
    }
    nav[data-entity-navigation] a[data-entity-back] {
        display: inline-flex; align-items: center; min-height: 2.5rem;
        padding: .375rem 0; border-radius: 2px;
        color: color-mix(in srgb, currentColor 75%, transparent);
        text-decoration: none; overflow-wrap: anywhere;
    }
    nav[data-entity-navigation] a[data-entity-back]:hover {
        text-decoration: underline;
    }
    nav[data-entity-navigation] a[data-entity-back]:focus-visible {
        outline: 2px solid currentColor; outline-offset: 3px;
    }
    nav[data-entity-navigation] > span {
        flex-shrink: 0; font-size: .75rem; letter-spacing: .08em; text-transform: uppercase;
        color: color-mix(in srgb, currentColor 65%, transparent);
    }
    .production-theatre {
        margin: 0; font-size: .9375rem;
    }
    .production-theatre > span {
        color: color-mix(in srgb, currentColor 70%, transparent); margin-right: .5rem;
    }
    @media (max-width: 640px) {
        nav[data-entity-navigation] { flex-wrap: wrap; gap: .5rem; }
    }
    </style>
""")

user = current_user()
st.session_state["_principal"] = user
if "_flash" in st.session_state:
    st.toast(st.session_state.pop("_flash"), icon=":material/check:")
pages = {
    _("Discover"): [
        st.Page("views/overview.py", title=_("Home"), icon=":material/map:", default=True),
        st.Page("views/search.py", title=_("Search"), icon=":material/search:", url_path="suche"),
        st.Page("views/catalog_theater.py", title=_("Theatres"), icon=":material/event_seat:", url_path="theater"),
        st.Page(
            "views/catalog_productions.py",
            title=_("Productions"),
            icon=":material/local_activity:",
            url_path="produktionen",
        ),
        st.Page("views/catalog_people.py", title=_("People"), icon=":material/person:", url_path="personen"),
        st.Page("views/catalog_texts.py", title=_("Texts"), icon=":material/menu_book:", url_path="texte"),
        st.Page(
            "views/statistics.py",
            title=_("Statistics"),
            icon=":material/bar_chart:",
            url_path="statistiken",
        ),
        st.Page("views/collection.py", title=_("My collection"), icon=":material/bookmarks:", url_path="sammlung"),
        st.Page("views/social.py", title=_("Friends"), icon=":material/group:", url_path="freunde"),
        st.Page(
            "views/profile.py", title=_("Profile"), icon=":material/person:", url_path="profil", visibility="hidden"
        ),
        st.Page("views/detail.py", title=_("Details"), url_path="detail", visibility="hidden"),
        st.Page("views/public_profile.py", title="Nutzerprofil", url_path="nutzer", visibility="hidden"),
        st.Page("views/legal.py", title="Impressum & Datenschutz", url_path="rechtliches", visibility="hidden"),
    ],
    # Pages left out of st.navigation cannot be opened, so this is the access check for management.
    _("Management"): [
        st.Page(
            "management/overview.py",
            title=_("Overview"),
            icon=":material/dashboard:",
            url_path="verwaltung-uebersicht",
        ),
        st.Page("management/reconciliation.py", title=_("Reconciliation & duplicates"), icon=":material/merge:"),
        st.Page("management/authority_bulk.py", title=_("Authority matching"), icon=":material/verified:"),
        st.Page("management/organizations.py", title=_("Organizations"), icon=":material/event_seat:"),
        st.Page("management/venues.py", title="Spielstätten", icon=":material/location_on:"),
        st.Page("management/persons.py", title=_("People"), icon=":material/person:"),
        st.Page("management/productions.py", title=_("Productions"), icon=":material/local_activity:"),
        st.Page("management/texts.py", title=_("Texts"), icon=":material/menu_book:"),
        st.Page("management/awards.py", title=_("Awards"), icon=":material/trophy:"),
        st.Page("management/achievements.py", title=_("Achievements"), icon=":material/emoji_events:"),
        st.Page("management/sources.py", title=_("Sources"), icon=":material/book:"),
    ],
}
if not (user and user.is_admin):
    del pages[_("Management")]
route = entity_route(st.context.url)
st.session_state["_entity_route"] = route
if route:
    pages[_("Discover")].append(st.Page("views/detail.py", title=_("Details"), url_path=route[0], visibility="hidden"))
nav = st.navigation(pages)
intent = restore_login_intent()
if intent:
    if intent["kind"] == "collection":
        st.switch_page("views/collection.py")
    if intent["kind"] == "profile":
        st.switch_page("views/public_profile.py", query_params={"name": intent["target"]})
    st.session_state["_collection_intent"] = intent["action"]
    st.switch_page("views/detail.py", query_params={"kind": intent["kind"], "id": intent["target"]})
render_tracker()
with st.sidebar:
    if user is None:
        st.caption(_("Keep your watchlist, stars and lists?"))
        login_button("sidebar_login")
        st.page_link("views/profile.py", label=_("Settings"), icon=":material/settings:")
    else:
        st.page_link("views/profile.py", label=user.name, icon=":material/person:")
        if user.dev:
            st.caption(_(":orange-badge[:material/developer_mode: Development access]"))
        if st.user.get("is_logged_in"):
            st.button(_("Sign out"), icon=":material/logout:", on_click=st.logout)
    st.page_link("views/legal.py", label="Impressum · Datenschutz · Nutzungsbedingungen")
nav.run()
render_history(theatre_filter_link_params())
