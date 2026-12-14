"""Who is using the app: native Streamlit OIDC login, or an explicit local development user."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

import streamlit as st
import streamlit.components.v2 as components

from backend.library import find_or_create_user
from backend.models import User
from backend.user_management import get_session  # also loads .env
from frontend.i18n import gettext_text as _

DEV_KEY = "dev:local"
_LOGIN_RETURN = components.component(
    "collection_login_return",
    js="""
export default function ({data, setStateValue}) {
    const key = "abendzettel.login-intent"
    const clicked = event => {
        if (event.target.closest(".st-key-" + CSS.escape(data.button) + " button")) {
            try {
                sessionStorage.setItem(key, JSON.stringify({...data.intent, saved: Date.now()}))
            } catch {
                setStateValue("error", "Der Browser konnte die Rückkehr nicht speichern.")
            }
        }
    }
    if (data.button) document.addEventListener("click", clicked, true)
    if (data.restore) {
        try {
            const raw = sessionStorage.getItem(key)
            sessionStorage.removeItem(key)
            if (raw) {
                const intent = JSON.parse(raw)
                if (Date.now() - intent.saved < 3600000) setStateValue("intent", intent)
            }
        } catch {
            setStateValue("error", "Die gespeicherte Rückkehr konnte nicht gelesen werden.")
        }
    }
    return () => document.removeEventListener("click", clicked, true)
}
""",
)


@dataclass(frozen=True)
class Principal:
    """The signed-in user as trusted server-side state."""

    id: uuid.UUID
    name: str
    is_admin: bool
    dev: bool = False


def dev_auth_enabled() -> bool:
    """Only explicit development mode enables the local admin."""
    return os.getenv("THEATERDB_ENV") == "development"


def login_provider() -> str | bool | None:
    """Provider name for `st.login`, None for a single unnamed provider, False if login is not configured."""
    try:
        auth = st.secrets.get("auth")
    except FileNotFoundError:
        return False
    if not auth:
        return False
    providers = [name for name, value in auth.items() if hasattr(value, "items")]
    return providers[0] if providers else None


def current_user() -> Principal | None:
    """Real OIDC identity wins; the dev user only exists when explicitly enabled."""
    if st.session_state.get("_account_deleted"):
        return None
    if st.user.get("is_logged_in"):
        issuer, subject = st.user.get("iss"), st.user.get("sub")
        if not issuer or not subject:
            st.error(_("Incomplete sign-in: the provider did not return an identifier."))
            return None
        key, name, admin, dev = f"oidc:{issuer}|{subject}", st.user.get("name"), False, False
    elif dev_auth_enabled():
        key, name, admin, dev = DEV_KEY, "Dev", True, True
    else:
        return None
    with get_session() as session:
        previous = principal()
        if previous is None:
            user = find_or_create_user(session, key, str(name or "") or None, is_admin=admin)
        else:
            user = session.get(User, previous.id)
            if user is None or user.username != key:
                st.session_state.clear()
                st.session_state["_account_deleted"] = True
                return None
        if not user.is_active:
            return None
        return Principal(user.id, user.display_name or _("Me"), user.is_admin, dev)


def login_button(key: str, *, intent: dict[str, str] | None = None) -> None:
    """Native login, or a hint when the operator has not configured it yet."""
    provider = login_provider()
    if provider is False:
        st.caption(_("Sign-in is not configured here yet."))
    else:
        if intent:
            result = _LOGIN_RETURN(
                key=f"return_{key}",
                data={"button": key, "intent": intent},
                height=0,
                on_error_change=lambda: None,
            )
            if result.get("error"):
                st.warning(result["error"])
        st.button(
            _("Sign in"), icon=":material/login:", key=key, on_click=st.login, args=(provider,) if provider else ()
        )


def restore_login_intent() -> dict[str, str] | None:
    """Recover a short-lived, same-tab destination; never execute collection writes from browser state."""
    result = _LOGIN_RETURN(
        key="restore_login_return",
        data={"restore": principal() is not None},
        height=0,
        on_intent_change=lambda: None,
        on_error_change=lambda: None,
    )
    if result.get("error"):
        st.warning(result["error"])
    value = result.get("intent")
    if value is None or st.session_state.get("_restored_intent") == value:
        return None
    st.session_state["_restored_intent"] = value
    if not isinstance(value, dict) or not isinstance(value.get("kind"), str):
        st.warning("Die gespeicherte Aktion ist ungültig.")
        return None
    if value.get("kind") == "collection":
        return {"kind": "collection", "target": ""}
    if value.get("kind") == "profile" and isinstance(value.get("target"), str):
        return {"kind": "profile", "target": value["target"]}
    if value.get("kind") not in {"text", "production"} or not isinstance(value.get("action"), str):
        st.warning("Die gespeicherte Aktion ist ungültig.")
        return None
    if value["action"] not in {
        "Merken",
        "Gelesen",
        "Gesehen",
        "Bewerten",
        "Liste",
    }:
        st.warning("Die gespeicherte Aktion ist ungültig.")
        return None
    try:
        target = str(uuid.UUID(value.get("target", "")))
    except ValueError, TypeError, AttributeError:
        st.warning("Das gespeicherte Ziel ist ungültig.")
        return None
    return {"kind": value["kind"], "target": target, "action": value["action"]}


def principal() -> Principal | None:
    """The user resolved by `frontend/app.py` for this run; pages rendered alone are anonymous."""
    value = st.session_state.get("_principal")
    return value if isinstance(value, Principal) else None
