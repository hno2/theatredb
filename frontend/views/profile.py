import json
import logging
from urllib.parse import quote

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import select

from backend import library, profile_images, social
from backend.models import User
from backend.user_management import get_session
from frontend.auth import login_button, principal
from frontend.i18n import gettext_text as _
from frontend.views.settings import render_verified_toggle

logger = logging.getLogger(__name__)

st.title(_("Profile"))
user = principal()
if st.session_state.get("_account_deleted"):
    st.success(_("Your account and private collection have been deleted."))
    if st.session_state.get("_profile_image_delete_failed"):
        st.warning("Das Profilbild konnte nicht gelöscht werden. Bitte kontaktiere die Betreiber.")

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
                help="Ein Nutzername macht dein Profil mit Bild, Beschreibung, erreichten Erfolgen und "
                "den Listen „Angeschaut“, „Bewertet“ sowie freigegebenen eigenen Listen öffentlich. "
                "Leer lassen, um das öffentliche Profil zu deaktivieren.",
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
            bio = st.text_area(
                "Kurzbeschreibung (öffentlich)", value=account_row.bio or "" if account_row else "", max_chars=500
            )
            google_picture = (
                st.user.get("picture")
                if st.user.get("iss") in {"https://accounts.google.com", "accounts.google.com"}
                else None
            )
            choices = ["Beibehalten", "Entfernen", "Hochladen"]
            if isinstance(google_picture, str) and google_picture:
                choices.append("Google-Profilbild")
            image_choice = st.selectbox("Profilbild", choices)
            uploaded = st.file_uploader(
                "Neues Profilbild (JPEG, PNG oder WebP, max. 5 MB)",
                type=["jpg", "jpeg", "png", "webp"],
                max_upload_size=5,
            )
            st.caption("Das Google-Profilbild wird direkt von Google geladen; Google erhält dabei die IP-Adresse.")
            if st.form_submit_button("Profil speichern", icon=":material/save:"):
                new_image = None
                try:  # ruff: ignore[too-many-statements-in-try-clause]
                    with get_session() as session:
                        locked = session.exec(select(User).where(User.id == user.id).with_for_update()).first()
                        if locked is None:
                            raise ValueError("Konto nicht gefunden.")
                        old_image = locked.image_url
                        image_url = old_image or ""
                        if image_choice == "Entfernen":
                            image_url = ""
                        elif image_choice == "Google-Profilbild":
                            image_url = f"google:{google_picture}"
                        elif image_choice == "Hochladen":
                            if uploaded is None:
                                raise ValueError("Bitte ein Profilbild auswählen.")
                            new_image = profile_images.store_image(uploaded.getvalue())
                            image_url = new_image
                        social.update_profile(session, user.id, handle, display_name, share, bio, image_url)
                        session.commit()
                except (ValueError, SQLAlchemyError, OSError) as error:
                    if new_image:
                        try:
                            profile_images.remove_image(new_image)
                        except OSError:
                            logger.exception("Could not remove uncommitted profile image")
                    if isinstance(error, ValueError):
                        st.error(str(error))
                    else:
                        logger.exception("Profile save failed")
                        st.error("Speichern fehlgeschlagen. Bitte erneut versuchen.")
                else:
                    try:
                        if old_image != image_url:
                            profile_images.remove_image(old_image)
                    except OSError:
                        logger.exception("Could not remove replaced profile image")
                        st.warning("Profil gespeichert, aber das alte Profilbild konnte nicht gelöscht werden.")
                    else:
                        st.toast("Profil gespeichert", icon=":material/check:")
        st.caption(
            "Dein Tagebuch und Rezensionen bleiben privat. Sterne werden anonym ab vier Bewertungen zusammengefasst."
            if not (account_row and account_row.share_with_friends)
            else "Bestätigte Freunde sehen deine Besuche, Sterne, Merkliste und Erfolge. Rezensionen bleiben privat."
        )
        st.caption(
            "„Angeschaut“ und „Bewertet“ sind automatisch im öffentlichen Profil sichtbar. "
            "Eigene Listen kannst du unter Meine Sammlung → Listen einzeln für dein Profil freigeben. "
            "Rezensionen und Besuchsdaten werden dabei nicht veröffentlicht."
        )
        if account_row and account_row.handle:
            st.link_button(
                "Öffentliches Profil ansehen / teilen",
                f"nutzer?name={quote(account_row.handle)}",
                icon=":material/share:",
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
        st.subheader("Persönliche Daten exportieren")
        st.caption(
            "Private JSON-Datei mit Profil, Besuchen, Lektüren, Bewertungen, Rezensionen, Listen und Sozialdaten."
        )
        if st.button("Export vorbereiten", key="prepare_personal_export"):
            try:
                with get_session() as session:
                    data = library.export_personal_data(session, user.id)
                st.download_button(
                    "Private JSON-Datei herunterladen",
                    json.dumps(data, ensure_ascii=False, indent=2),
                    file_name="abendzettel-personal-data.json",
                    mime="application/json",
                    on_click="ignore",
                )
            except ValueError, SQLAlchemyError, OSError:
                logger.exception("Personal data export failed")
                st.error("Export fehlgeschlagen. Bitte erneut versuchen.")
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
                    locked = session.exec(select(User).where(User.id == user.id).with_for_update()).first()
                    old_image = locked.image_url if locked else None
                    library.delete_account(session, user.id)
                    session.commit()
            except ValueError as error:
                st.error(_(str(error)))
            except SQLAlchemyError:
                logger.exception("Account deletion failed")
                st.error(_("Account deletion failed. Please reload and try again."))
            else:
                image_delete_failed = False
                try:
                    profile_images.remove_image(old_image)
                except OSError:
                    logger.exception("Could not remove deleted account's profile image")
                    image_delete_failed = True
                st.session_state.clear()
                st.session_state["_account_deleted"] = True
                st.session_state["_profile_image_delete_failed"] = image_delete_failed
                if st.user.get("is_logged_in"):
                    st.logout()
                st.rerun()
