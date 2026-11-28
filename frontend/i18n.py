"""Session-local UI translations."""

import gettext
from functools import lru_cache
from pathlib import Path

import streamlit as st


@lru_cache(maxsize=1)
def _german() -> gettext.GNUTranslations:
    with (Path(__file__).parent / "locale" / "de" / "LC_MESSAGES" / "messages.mo").open("rb") as catalog:
        return gettext.GNUTranslations(catalog)


def gettext_text(message: str) -> str:
    """Translate a UI message using the current Streamlit session's language."""
    return message if st.session_state.get("_language_english", False) else _german().gettext(message)


def localized_field(data: dict, field: str) -> str | None:
    """Prefer the English field when available, otherwise retain the original."""
    if st.session_state.get("_language_english", False) and data.get(f"{field}_en"):
        return data[f"{field}_en"]
    return data.get(field)
