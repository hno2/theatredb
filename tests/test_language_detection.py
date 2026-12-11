import httpx2
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from backend.api import app
from backend.language_detection import LanguageSuggestion, detect_language
from frontend.management import uifactory
from frontend.management.language_detection import _request_suggestions


def test_internal_endpoint_requires_token_and_validates_input(monkeypatch):
    monkeypatch.delenv("THEATERDB_INTERNAL_API_TOKEN", raising=False)
    with TestClient(app) as client:
        assert client.post("/internal/language", json={"title": "Hamlet"}).status_code == 503
        monkeypatch.setenv("THEATERDB_INTERNAL_API_TOKEN", "test-token")
        for header in ({}, {"Authorization": "Bearer wrong"}):
            assert client.post("/internal/language", headers=header, json={"title": "Hamlet"}).status_code == 401
        assert (
            client.post(
                "/internal/language", headers={b"Authorization": b"Bearer \xff"}, json={"title": "Hamlet"}
            ).status_code
            == 401
        )
        headers = {"Authorization": "Bearer test-token"}
        assert client.post("/internal/language", headers=headers, json={"title": "  "}).status_code == 422
        assert client.post("/internal/language", headers=headers, json={"title": "x" * 4097}).status_code == 422
        monkeypatch.setattr(
            "backend.api.detect_language",
            lambda title: [LanguageSuggestion(language="en", label="eng_Latn", score=0.9)],
        )
        response = client.post("/internal/language", headers=headers, json={"title": "Hamlet"})
        assert response.json() == [{"language": "en", "label": "eng_Latn", "score": 0.9}]
        assert "/internal/language" not in client.get("/openapi.json").json()["paths"]


def test_model_labels_are_valid_text_language_codes(monkeypatch):
    monkeypatch.setattr(
        "backend.language_detection._pipeline",
        lambda: (
            lambda *args, **kwargs: [
                [
                    {"label": "deu_Latn", "score": 0.8},
                    {"label": "eng_Latn", "score": 0.1},
                    {"label": "arb_Arab", "score": 0.1},
                ]
            ]
        ),
    )
    assert [item.language for item in detect_language("Titel")] == ["de", "en", "arb"]


def test_suggestions_use_private_api_without_proxy(monkeypatch):
    requests = []

    def post(url: str, **kwargs: object) -> httpx2.Response:
        requests.append((url, kwargs))
        return httpx2.Response(
            200,
            json=[{"language": "en", "label": "eng_Latn", "score": 0.9}],
            request=httpx2.Request("POST", url),
        )

    _request_suggestions.clear()
    monkeypatch.setattr("frontend.management.language_detection.httpx2.post", post)
    assert _request_suggestions("Hamlet", "http://api:8000/", "secret")[0].language == "en"
    assert requests == [
        (
            "http://api:8000/internal/language",
            {
                "headers": {"Authorization": "Bearer secret"},
                "json": {"title": "Hamlet"},
                "timeout": 180,
                "trust_env": False,
            },
        )
    ]
    _request_suggestions.clear()


def test_text_form_suggestion_preserves_edits_and_requires_save(monkeypatch):
    calls = []
    saved = []
    monkeypatch.setattr(
        uifactory,
        "suggestions",
        lambda title: calls.append(title) or [LanguageSuggestion(language="de", label="deu_Latn", score=0.8)],
    )
    monkeypatch.setattr(uifactory, "update_entity", lambda *args, **kwargs: saved.append(kwargs["payload"]))
    script = """
from backend.models import Text
from frontend.management.uifactory import _FieldUI, _render_edit_form
fields = [_FieldUI("title", "Titel", "text", False), _FieldUI("languages", "Sprachen", "multiselect", False, options=["de", "en", "fr"]),
          _FieldUI("subtitle", "Untertitel", "text", True)]
_render_edit_form(Text, fields, {"id": "123", "title": "Die Räuber", "languages": [], "subtitle": ""}, None)
"""
    ui = AppTest.from_string(script).run()
    assert not ui.exception
    assert not calls
    ui.text_input(key="edit_text_123_field_subtitle").input("Unsaved")
    ui.button(key="edit_text_123_language_refresh").click().run()
    assert calls == ["Die Räuber"]
    next(button for button in ui.button if button.label == "de · 80%").click().run()
    assert not ui.exception
    assert ui.multiselect(key="edit_text_123_field_languages").value == ["de"]
    assert ui.text_input(key="edit_text_123_field_subtitle").value == "Unsaved"
    assert not saved
    next(button for button in ui.button if button.label == "Save").click().run()
    assert saved[0]["languages"] == ["de"]
    assert saved[0]["subtitle"] == "Unsaved"


def test_stale_suggestion_does_not_override_changed_title_or_manual_language(monkeypatch):
    monkeypatch.setattr(
        uifactory, "suggestions", lambda title: [LanguageSuggestion(language="de", label="deu_Latn", score=0.8)]
    )
    script = """
from backend.models import Text
from frontend.management.uifactory import _FieldUI, _render_edit_form
fields = [_FieldUI("title", "Titel", "text", False), _FieldUI("languages", "Sprachen", "multiselect", False, options=["de", "fr"])]
_render_edit_form(Text, fields, {"id": "123", "title": "Old", "languages": []}, None)
"""
    ui = AppTest.from_string(script).run()
    ui.button(key="edit_text_123_language_refresh").click().run()
    assert any(button.label == "de · 80%" for button in ui.button)
    ui.text_input(key="edit_text_123_field_title").input("New")
    next(button for button in ui.button if button.label == "de · 80%").click().run()
    assert not ui.exception
    assert not ui.multiselect(key="edit_text_123_field_languages").value
    ui.multiselect(key="edit_text_123_field_languages").select("fr")
    assert ui.multiselect(key="edit_text_123_field_languages").value == ["fr"]


def test_add_form_can_classify_new_title_and_tagged_text_skips_inference(monkeypatch):
    calls = []
    monkeypatch.setattr(
        uifactory,
        "suggestions",
        lambda title: calls.append(title) or [LanguageSuggestion(language="en", label="eng_Latn", score=0.7)],
    )
    add = """
from backend.models import Text
from frontend.management.uifactory import _FieldUI, _render_add_form
fields = [_FieldUI("title", "Titel", "text", False), _FieldUI("languages", "Sprachen", "multiselect", False, options=["en", "de"])]
_render_add_form(Text, fields, None)
"""
    ui = AppTest.from_string(add).run()
    assert not calls
    ui.text_input(key="add_text_field_title").input("Hamlet")
    ui.button(key="add_text_language_refresh").click().run()
    assert calls == ["Hamlet"]
    next(button for button in ui.button if button.label == "en · 70%").click().run()
    assert not ui.exception
    assert ui.multiselect(key="add_text_field_languages").value == ["en"]

    edit = """
from backend.models import Text
from frontend.management.uifactory import _FieldUI, _render_edit_form
fields = [_FieldUI("title", "Titel", "text", False), _FieldUI("languages", "Sprachen", "multiselect", False, options=["en", "de"])]
_render_edit_form(Text, fields, {"id": "123", "title": "Hamlet", "languages": ["en"]}, None)
"""
    ui = AppTest.from_string(edit).run()
    assert not ui.exception
    assert calls == ["Hamlet"]
    assert not any(button.key == "edit_text_123_language_refresh" for button in ui.button)


def test_existing_languages_can_be_changed_and_saved(monkeypatch):
    saved = []
    monkeypatch.setattr(uifactory, "update_entity", lambda *args, **kwargs: saved.append(kwargs["payload"]))
    script = """
from backend.models import Text
from frontend.management.uifactory import _FieldUI, _render_edit_form
fields = [_FieldUI("title", "Titel", "text", False), _FieldUI("languages", "Sprachen", "multiselect", False, options=["de", "en", "fr"])]
_render_edit_form(Text, fields, {"id": "123", "title": "Hamlet", "languages": ["en", "arb"]}, None)
"""
    ui = AppTest.from_string(script).run()
    languages = ui.multiselect(key="edit_text_123_field_languages")
    assert languages.value == ["en", "arb"]
    languages.unselect("en").select("fr")
    next(button for button in ui.button if button.label == "Save").click().run()
    assert not ui.exception
    assert saved[0]["languages"] == ["arb", "fr"]
