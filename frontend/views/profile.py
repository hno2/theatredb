import logging

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend import library
from backend.user_management import get_session
from frontend.auth import login_button, principal
from frontend.i18n import gettext_text as _
from frontend.views.settings import render_verified_toggle

logger = logging.getLogger(__name__)

st.title(_("Profile"))
user = principal()
if st.session_state.get("_account_deleted"):
    st.success(_("Your account and private collection have been deleted."))

account, settings = st.tabs([_("Account"), _("Settings")])
with account:
    if user is None:
        st.info(_("Sign in to manage your account and private collection."))
        login_button("profile_login")
    else:
        st.text(user.name)
        st.caption(_("Your collection, ratings and reviews are private."))
        st.page_link("views/collection.py", label=_("My collection"), icon=":material/bookmarks:")

with settings:
    st.toggle("English", key="_language_english", persist_state="session")
    st.toggle(
        "Schauspiel · Jugend · Performance",
        key="focus",
        bind="query-params",
        help=_("Hide other categories and productions tagged Oper & Operette."),
    )
    render_verified_toggle("_profile_verified_only")

    if user is not None:
        st.subheader(_("Delete account"))
        st.warning(
            _(
                "This permanently deletes your Abendzettel account, watchlist, visits, readings, "
                "ratings, reviews and lists. This cannot be undone. "
                "Catalogue records and your external sign-in provider account are not deleted."
            )
        )
        st.caption(_("This deletes live account data, not backups or catalogue change records."))
        confirmed = st.checkbox(
            _("I want to permanently delete my account and private collection."),
            key="delete_account_confirm",
        )
        if st.button(_("Delete account permanently"), key="delete_account", disabled=not confirmed):
            if not confirmed:
                st.error(_("Please confirm account deletion."))
                st.stop()
            try:
                with get_session() as session:
                    library.delete_account(session, user.id)
                    session.commit()
            except ValueError as error:
                st.error(_(str(error)))
            except SQLAlchemyError:
                logger.exception("Account deletion failed")
                st.error(_("Account deletion failed. Please reload and try again."))
            else:
                st.session_state.clear()
                st.session_state["_account_deleted"] = True
                if st.user.get("is_logged_in"):
                    st.logout()
                st.rerun()
