from sqlmodel import SQLModel, create_engine
from streamlit.testing.v1 import AppTest

from backend import user_management
from frontend import auth
from frontend.views import text


def test_language_switch_and_localized_field():
    app = AppTest.from_string(
        """
import streamlit as st
from frontend.i18n import gettext_text as _, localized_field

st.toggle("English", key="_language_english")
st.title(_("Description"))
st.write(localized_field({"description": "Deutsch", "description_en": "English text"}, "description"))
st.write(localized_field({"description": "Nur Deutsch", "description_en": ""}, "description"))
"""
    ).run()
    assert not app.exception
    assert app.title[0].value == "Beschreibung"
    assert [item.value for item in app.markdown] == ["Deutsch", "Nur Deutsch"]

    app.session_state["_language_english"] = True
    app.run()
    assert not app.exception
    assert app.title[0].value == "Description"
    assert [item.value for item in app.markdown] == ["English text", "Nur Deutsch"]

    app.session_state["_language_english"] = False
    app.run()
    assert app.title[0].value == "Beschreibung"


def test_app_language_switch_preserves_default_and_translates_home(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'i18n.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    monkeypatch.setattr(auth, "current_user", lambda: None)
    app = AppTest.from_file("../frontend/app.py", default_timeout=10).run()
    assert not app.exception
    assert app.title[0].value == "Wer spielte was, wann, wo."

    app.session_state["_language_english"] = True
    app.run()
    assert not app.exception
    assert app.title[0].value == "Who played what, when, where."
    assert any(item.value == "Find theatres" for item in app.subheader)
    engine.dispose()


def test_text_page_uses_english_description(monkeypatch):
    monkeypatch.setattr(text, "get_text_family_cards", lambda _: [])
    monkeypatch.setattr(text, "stagings", lambda _: [])
    monkeypatch.setattr(text, "source_author_links", lambda _: [])
    monkeypatch.setattr(text, "render_actions", lambda *_args: None)
    app = AppTest.from_string("""
from frontend.views.text import render_text_page
render_text_page({
    "id": "test", "title": "Play",
    "description": "Deutsch", "description_en": "English text",
})
""")
    app.session_state["_language_english"] = True
    app.run()
    assert not app.exception
    assert any(item.value == "English text" for item in app.markdown)
    assert any(item.value == "Description" for item in app.subheader)
