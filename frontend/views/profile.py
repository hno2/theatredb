import logging

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend import library, social
from backend.models import User
from backend.user_management import get_session
from frontend.auth import login_button, principal
from frontend.i18n import gettext_text as _
from frontend.views.personal import save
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
        with get_session() as session:
            account_row = session.get(User, user.id)
        with st.form("profile_form", border=False):
            handle = st.text_input(
                "Nutzername",
                value=account_row.handle or "" if account_row else "",
                max_chars=31,
                placeholder="z. B. theaterfan",
                help="Öffentlich und eindeutig. Freundinnen und Freunde finden dich nur über den genauen Nutzernamen.",
            )
            display_name = st.text_input(
                "Anzeigename",
                value=account_row.display_name or "" if account_row else "",
                max_chars=80,
                help="So sehen dich deine Freundinnen und Freunde.",
            )
            share = st.toggle(
                "Mit Freundinnen und Freunden teilen",
                value=bool(account_row and account_row.share_with_friends),
                help="Besuche, Sterne, Merkliste und Erfolge für bestätigte Freunde sichtbar machen. "
                "Rezensionen bleiben immer privat.",
            )
            if st.form_submit_button("Profil speichern", icon=":material/save:"):
                save(
                    social.update_profile,
                    user.id,
                    handle,
                    display_name,
                    share,
                    done="Profil gespeichert",
                )
        st.caption(
            _("Your collection, ratings and reviews are private.")
            if not (account_row and account_row.share_with_friends)
            else "Bestätigte Freunde sehen deine Besuche, Sterne, Merkliste und Erfolge. Rezensionen bleiben privat."
        )
        st.page_link("views/collection.py", label=_("My collection"), icon=":material/bookmarks:")
        st.page_link("views/social.py", label=_("Friends"), icon=":material/group:")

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
