from pathlib import Path

import streamlit as st

from frontend.analytics import render_tracker
from frontend.auth import current_user, login_button
from frontend.i18n import gettext_text as _
from frontend.version import render_github_link
from frontend.views.settings import render_verified_toggle

_STATIC = Path(__file__).parent / "static"
st.set_page_config(page_title="Abendzettel", page_icon=str(_STATIC / "abendzettel-favicon.svg"), layout="wide")
st.logo(str(_STATIC / "abendzettel-wordmark.svg"), size="large")

with st.sidebar:
    st.toggle("English", key="_language_english")

user = current_user()
st.session_state["_principal"] = user
with st.sidebar:
    if user is None:
        st.caption(_("Keep your watchlist, stars and lists?"))
        login_button("sidebar_login")
    else:
        st.caption(f":material/person: {user.name}")
        if user.dev:
            st.caption(_(":orange-badge[:material/developer_mode: Development access]"))
        if st.user.get("is_logged_in"):
            st.button(_("Sign out"), icon=":material/logout:", on_click=st.logout)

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
        st.Page("views/detail.py", title=_("Details"), url_path="detail", visibility="hidden"),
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
        st.Page("management/persons.py", title=_("People"), icon=":material/person:"),
        st.Page("management/productions.py", title=_("Productions"), icon=":material/local_activity:"),
        st.Page("management/texts.py", title=_("Texts"), icon=":material/menu_book:"),
        st.Page("management/awards.py", title=_("Awards"), icon=":material/trophy:"),
        st.Page("management/sources.py", title=_("Sources"), icon=":material/book:"),
    ],
}
if not (user and user.is_admin):
    del pages[_("Management")]
nav = st.navigation(pages)
render_tracker()
if nav.url_path in {"", "detail", "theater"}:
    with st.sidebar:
        st.subheader(_("Settings"))
        render_verified_toggle("_sidebar_verified_only")
with st.sidebar:
    render_github_link()
    st.page_link("views/legal.py", label="Impressum · Datenschutz · Nutzungsbedingungen")
nav.run()
