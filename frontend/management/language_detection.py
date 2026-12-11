"""Language suggestions from the private inference endpoint."""

import logging
import os

import httpx2
import streamlit as st

from backend.language_detection import LanguageSuggestion

logger = logging.getLogger(__name__)


@st.cache_data(max_entries=512, show_spinner="Sprache wird erkannt …")
def _request_suggestions(title: str, url: str, token: str) -> list[LanguageSuggestion]:
    response = httpx2.post(
        f"{url.rstrip('/')}/internal/language",
        headers={"Authorization": f"Bearer {token}"},
        json={"title": title},
        timeout=180,
        trust_env=False,
    )
    response.raise_for_status()
    return [LanguageSuggestion.model_validate(item) for item in response.json()]


def suggestions(title: str) -> list[LanguageSuggestion]:
    """Return suggestions, reporting an unavailable inference service to the editor."""
    token = os.getenv("THEATERDB_INTERNAL_API_TOKEN")
    if not token:
        st.caption("Spracherkennung nicht konfiguriert.")
        return []
    try:
        return _request_suggestions(title, os.getenv("THEATERDB_INTERNAL_API_URL", "http://127.0.0.1:8000"), token)
    except httpx2.HTTPError, ValueError:
        logger.exception("Language detection failed")
        st.warning("Spracherkennung nicht verfügbar. Sprache kann manuell eingegeben werden.")
        return []
