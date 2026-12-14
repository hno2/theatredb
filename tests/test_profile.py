import base64
import io
from operator import itemgetter
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
import streamlit as st
from PIL import Image
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select
from streamlit.testing.v1 import AppTest

from backend import library, profile_images, social, user_management
from backend.models import LibraryEntry, LibraryVisit, Playlist, PlaylistItem, Production, Text, User
from frontend.auth import Principal

APP = Path(__file__).resolve().parents[1] / "frontend" / "app.py"
PRIVATE_TABLES = (User, LibraryEntry, LibraryVisit, Playlist, PlaylistItem)


@pytest.fixture
def account_db(db, monkeypatch):
    engine = db
    monkeypatch.setenv("THEATERDB_ENV", "production")
    with Session(engine) as session:
        owner = library.find_or_create_user(session, "oidc:issuer|owner", "Owner")
        other = library.find_or_create_user(session, "oidc:issuer|other", "Other")
        text, production = Text(title="Shared text"), Production(name="Shared production")
        session.add_all([text, production])
        session.commit()
        for user in (owner, other):
            playlist = library.create_playlist(session, user.id, "Favourites")
            library.create_playlist(session, user.id, "Empty")
            for kind, target, visit in (("text", text.id, "read"), ("production", production.id, "watched")):
                library.set_want(session, user.id, kind, target, True)
                library.add_visit(session, user.id, kind, target, visit, None)
                library.set_opinion(session, user.id, kind, target, 4, "Private review")
                library.add_to_playlist(session, user.id, playlist.id, kind, target)
            session.commit()
        owner_id, other_id = owner.id, other.id
    return engine, owner_id, other_id


def _snapshot(engine):
    with Session(engine) as session:
        return {
            model.__name__: sorted(
                (row.model_dump(mode="json") for row in session.exec(select(model))), key=itemgetter("id")
            )
            for model in PRIVATE_TABLES
        }


def _profile(monkeypatch, *, signed_in=True):
    claims = {"is_logged_in": signed_in}
    if signed_in:
        claims.update(iss="issuer", sub="owner", name="Owner")
    monkeypatch.setattr(st, "user", claims)
    logout = Mock()
    monkeypatch.setattr(st, "logout", logout)
    app = AppTest.from_file(APP, default_timeout=15).run()
    assert not app.exception
    app.switch_page("views/profile.py").run()
    assert not app.exception
    return app, logout


def test_delete_account_removes_only_owner_data_with_foreign_keys(account_db):
    engine, owner, other = account_db
    with Session(engine) as session:
        library.delete_account(session, owner)
        session.commit()
    with Session(engine) as session:
        assert [user.id for user in session.exec(select(User))] == [other]
        entries = session.exec(select(LibraryEntry)).all()
        assert len(entries) == 2
        assert all(entry.user_id == other and entry.review == "Private review" for entry in entries)
        assert len(session.exec(select(LibraryVisit)).all()) == 2
        assert len(session.exec(select(PlaylistItem)).all()) == 2
        assert len(session.exec(select(Playlist)).all()) == 4
        assert len(session.exec(select(Text)).all()) == 1
        assert len(session.exec(select(Production)).all()) == 1


def test_delete_account_rolls_back_all_rows(account_db):
    engine, owner, _ = account_db
    before = _snapshot(engine)
    with Session(engine) as session:
        library.delete_account(session, owner)
        session.flush()
        session.rollback()
    assert _snapshot(engine) == before


def test_delete_missing_account_changes_nothing(account_db):
    engine, _, _ = account_db
    before = _snapshot(engine)
    with Session(engine) as session, pytest.raises(ValueError, match="Account not found"):
        library.delete_account(session, uuid4())
    assert _snapshot(engine) == before


def test_delete_empty_account_and_new_sign_in_start_fresh(account_db):
    engine, _, _ = account_db
    with Session(engine) as session:
        original = library.find_or_create_user(session, "oidc:issuer|empty", "Empty", is_admin=True)
        original_id = original.id
        library.delete_account(session, original_id)
        session.commit()
        replacement = library.find_or_create_user(session, "oidc:issuer|empty", "Empty")
        assert replacement.id != original_id
        assert not replacement.is_admin
        assert not library.collection(session, replacement.id)


def test_anonymous_profile_has_settings_but_cannot_delete(account_db, monkeypatch):
    engine, _, _ = account_db
    before = _snapshot(engine)
    app, logout = _profile(monkeypatch, signed_in=False)
    assert not app.sidebar.toggle
    assert not app.sidebar.get("link_button")
    assert [tab.label for tab in app.tabs] == ["Konto", "Einstellungen"]
    assert not app.checkbox
    assert not any(button.key == "delete_account" for button in app.button)
    assert {toggle.key for toggle in app.toggle} == {"_language_english", "focus", "_profile_verified_only"}
    assert _snapshot(engine) == before
    logout.assert_not_called()


def test_public_profile_is_shareable_without_private_diary_and_can_request_friend(account_db, monkeypatch):
    engine, owner, other = account_db
    with Session(engine) as session:
        social.update_profile(session, owner, "owner", "Owner", False, "Theaterfan", "")
        social.update_profile(session, other, "visitor", "Visitor", False)
        session.commit()
    app = AppTest.from_file(APP, default_timeout=15).run()
    app.switch_page("views/public_profile.py")
    app.query_params["name"] = "owner"
    app.run()
    assert not app.exception
    assert any(text.value == "Theaterfan" for text in app.text)
    assert not any("Private review" in text.value for text in app.text)
    assert not any(button.label == "Freund hinzufügen" for button in app.button)
    monkeypatch.setattr("frontend.auth.current_user", lambda: Principal(other, "Visitor", False))
    app.run()
    next(button for button in app.button if button.label == "Freund hinzufügen").click().run()
    assert not app.exception
    with Session(engine) as session:
        [row] = social.friends(session, other)
        assert row["user_id"] == owner and row["state"] == "outgoing"
    assert any("Anfrage gesendet" in caption.value for caption in app.caption)


def test_profile_upload_google_choice_and_account_deletion(account_db, monkeypatch, tmp_path):
    engine, owner, _ = account_db
    monkeypatch.setattr(profile_images, "IMAGE_DIR", tmp_path)
    image = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(image, format="JPEG")
    monkeypatch.setattr(st, "file_uploader", lambda *args, **kwargs: io.BytesIO(image.getvalue()))
    app, _ = _profile(monkeypatch)
    monkeypatch.setattr(
        st,
        "user",
        {"is_logged_in": True, "iss": "https://accounts.google.com", "sub": "owner", "picture": "https://google.com/a"},
    )
    # Keep the existing identity while simulating the claim from the sign-in provider.
    monkeypatch.setattr("frontend.auth.current_user", lambda: Principal(owner, "Owner", False))
    app.run()
    assert "Google-Profilbild" in app.selectbox[0].options
    app.selectbox[0].set_value("Hochladen")
    app.button("FormSubmitter:profile_form-Profil speichern").click().run()
    assert not app.exception and not app.error
    with Session(engine) as session:
        account = session.get(User, owner)
        assert account is not None
        image_ref = account.image_url
        assert image_ref is not None
    path = profile_images.image_path(image_ref)
    assert path is not None and path.exists()
    with Image.open(path) as stored:
        assert stored.size == (512, 384) and stored.format == "PNG"
    with Session(engine) as session:
        social.update_profile(session, owner, "owner", "Owner", False, "", image_ref)
        session.commit()
        exported = library.export_personal_data(session, owner)["profile"]
        assert exported["image_url"] is None
        assert base64.b64decode(exported["image_data"].removeprefix("data:image/png;base64,")) == path.read_bytes()
    rendered_image = Mock(wraps=st.image)
    monkeypatch.setattr(st, "image", rendered_image)
    public = AppTest.from_file(APP, default_timeout=15).run()
    public.switch_page("views/public_profile.py")
    public.query_params["name"] = "owner"
    public.run()
    assert not public.exception and not public.warning
    rendered_image.assert_called_once_with(path.read_bytes(), width=128, caption="Profilbild")
    app.selectbox[0].set_value("Google-Profilbild")
    app.button("FormSubmitter:profile_form-Profil speichern").click().run()
    assert not app.exception and not app.error
    assert not path.exists()
    with Session(engine) as session:
        account = session.get(User, owner)
        assert account is not None and account.image_url == "google:https://google.com/a"
        assert library.export_personal_data(session, owner)["profile"]["image_url"] == "https://google.com/a"
    app.selectbox[0].set_value("Hochladen")
    app.button("FormSubmitter:profile_form-Profil speichern").click().run()
    with Session(engine) as session:
        account = session.get(User, owner)
        assert account is not None
        path = profile_images.image_path(account.image_url)
    assert path is not None and path.exists()
    app.selectbox[0].set_value("Entfernen")
    app.button("FormSubmitter:profile_form-Profil speichern").click().run()
    assert not path.exists()
    with Session(engine) as session:
        account = session.get(User, owner)
        assert account is not None and account.image_url is None
    app.selectbox[0].set_value("Hochladen")
    app.button("FormSubmitter:profile_form-Profil speichern").click().run()
    with Session(engine) as session:
        account = session.get(User, owner)
        assert account is not None
        path = profile_images.image_path(account.image_url)
    assert path is not None and path.exists()
    app.checkbox(key="delete_account_confirm").check().run()
    app.button(key="delete_account").click().run()
    assert not app.exception and not path.exists()


def test_failed_profile_save_removes_new_upload(account_db, monkeypatch, tmp_path):
    engine, owner, _ = account_db
    monkeypatch.setattr(profile_images, "IMAGE_DIR", tmp_path)
    image = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(image, format="PNG")
    monkeypatch.setattr(st, "file_uploader", lambda *args, **kwargs: io.BytesIO(image.getvalue()))
    app, _ = _profile(monkeypatch)
    assert "Google-Profilbild" not in app.selectbox[0].options

    class FailingSession(Session):
        def commit(self):
            self.flush()
            raise OperationalError("commit", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(user_management, "get_session", lambda: FailingSession(engine))
    app.selectbox[0].set_value("Hochladen")
    app.button("FormSubmitter:profile_form-Profil speichern").click().run()
    assert not app.exception and app.error
    assert not list(tmp_path.glob("*.png"))
    with Session(engine) as session:
        account = session.get(User, owner)
        assert account is not None and account.image_url is None


def test_profile_image_rejects_invalid_and_oversized_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(profile_images, "IMAGE_DIR", tmp_path)
    for data in (b"not an image", b"x" * (profile_images.MAX_BYTES + 1)):
        with pytest.raises(ValueError):
            profile_images.store_image(data)
    large_image = io.BytesIO()
    Image.new("RGB", (4001, 4000)).save(large_image, format="PNG")
    with pytest.raises(ValueError, match="zu groß"):
        profile_images.store_image(large_image.getvalue())
    with pytest.raises(ValueError):
        profile_images.image_path("upload:../../other")
    assert not list(tmp_path.iterdir())


def test_public_profile_shows_automatic_and_opted_in_custom_lists(account_db):
    engine, owner, _ = account_db
    with Session(engine) as session:
        social.update_profile(session, owner, "owner", "Owner", False)
        custom = session.exec(select(Playlist).where(Playlist.user_id == owner, Playlist.name == "Favourites")).one()
        library.set_playlist_public(session, owner, custom.id, True)
        session.commit()
    app = AppTest.from_file(APP, default_timeout=15).run()
    app.switch_page("views/public_profile.py")
    app.query_params["name"] = "owner"
    app.run()
    assert not app.exception
    assert {row.label for row in app.expander} == {"Angeschaut (1)", "Bewertet (1)", "Favourites (2)"}
    markup = "\n".join(row.value for row in app.markdown)
    assert "Shared production" in markup and "Shared text" in markup
    assert "Private review" not in markup
    assert not any((button.key or "").startswith(("move_", "rm_", "rename_", "del_list_")) for button in app.button)
    assert not app.feedback and not app.date_input


@pytest.mark.parametrize(("signed_in", "label"), [(False, "Einstellungen"), (True, "Owner")])
def test_sidebar_profile_link_replaces_menu_entry(account_db, monkeypatch, signed_in, label):
    page = Mock(wraps=st.Page)
    monkeypatch.setattr(st, "Page", page)
    app, _ = _profile(monkeypatch, signed_in=signed_in)
    profile = next(call for call in page.call_args_list if call.args[0] == "views/profile.py")
    assert profile.kwargs["visibility"] == "hidden"
    links = app.sidebar.get("page_link")
    assert links[0].proto.label == label
    assert links[0].proto.page == "profil"
    assert app.title[0].value == "Profil"


def test_profile_requires_confirmation_and_clears_session_after_deletion(account_db, monkeypatch):
    engine, owner, other = account_db
    app, logout = _profile(monkeypatch)
    assert app.button(key="delete_account").disabled
    app.session_state["private_draft"] = "Unsaved private text"
    app.query_params["user_id"] = str(other)
    app.checkbox(key="delete_account_confirm").check().run()
    assert not app.button(key="delete_account").disabled
    app.button(key="delete_account").click().run()
    assert not app.exception
    assert app.success
    assert "private_draft" not in app.session_state
    assert app.session_state["_principal"] is None
    assert not app.checkbox
    logout.assert_called_once()
    app.run()
    with Session(engine) as session:
        assert session.get(User, owner) is None
        assert session.get(User, other) is not None
        assert len(session.exec(select(User)).all()) == 1


def test_delete_button_without_confirmation_cannot_delete(account_db, monkeypatch):
    engine, _, _ = account_db
    app, logout = _profile(monkeypatch)
    before = _snapshot(engine)
    monkeypatch.setattr(st, "button", Mock(return_value=True))
    app.run()
    assert not app.exception
    assert any("bestätigen" in error.value for error in app.error)
    assert _snapshot(engine) == before
    logout.assert_not_called()


def test_leaving_profile_resets_deletion_confirmation(account_db, monkeypatch):
    app, _ = _profile(monkeypatch)
    app.checkbox(key="delete_account_confirm").check().run()
    app.switch_page("views/overview.py").run()
    app.switch_page("views/profile.py").run()
    assert not app.exception
    assert not app.checkbox(key="delete_account_confirm").value
    assert app.button(key="delete_account").disabled


def test_failed_deletion_rolls_back_and_keeps_user_signed_in(account_db, monkeypatch):
    engine, owner, _ = account_db
    app, logout = _profile(monkeypatch)
    before = _snapshot(engine)

    class FailingSession(Session):
        def commit(self):
            self.flush()
            raise OperationalError("commit", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(user_management, "get_session", lambda: FailingSession(engine))
    app.checkbox(key="delete_account_confirm").check().run()
    app.button(key="delete_account").click().run()
    assert not app.exception
    assert any("Kontolöschung fehlgeschlagen" in error.value for error in app.error)
    assert not app.success
    assert app.session_state["_principal"].id == owner
    assert _snapshot(engine) == before
    logout.assert_not_called()


def test_other_open_session_does_not_recreate_deleted_account(account_db, monkeypatch):
    engine, owner, _ = account_db
    app, _ = _profile(monkeypatch)
    app.session_state["private_draft"] = "Old session draft"
    with Session(engine) as session:
        library.delete_account(session, owner)
        session.commit()
    app.run()
    app.run()
    assert not app.exception
    assert app.session_state["_principal"] is None
    assert "private_draft" not in app.session_state
    with Session(engine) as session:
        assert session.get(User, owner) is None
        assert not session.exec(select(User).where(User.username == "oidc:issuer|owner")).all()


def test_language_setting_survives_navigation_and_can_be_reversed(account_db, monkeypatch):
    app, _ = _profile(monkeypatch, signed_in=False)
    app.toggle(key="_language_english").set_value(True).run()
    assert app.title[0].value == "Profile"
    app.switch_page("views/overview.py").run()
    assert not app.exception
    assert app.title[0].value == "Who played what, when, where."
    app.switch_page("views/profile.py").run()
    assert app.toggle(key="_language_english").value
    app.toggle(key="_language_english").set_value(False).run()
    assert app.title[0].value == "Profil"
