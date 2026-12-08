"""Session-local public catalogue focus."""

import streamlit as st


def focused() -> bool:
    """Return the current visitor's focus setting."""
    return bool(st.session_state.setdefault("focus", st.query_params.get("focus") == "true"))
