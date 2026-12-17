"""Follow a theatre and plan a production visit with friends."""

from __future__ import annotations

import datetime as dt
import uuid

import streamlit as st
from sqlmodel import col, select

from backend import social
from backend.models import Production, User
from backend.user_management import get_session
from frontend.auth import principal
from frontend.views.personal import save

WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
PLAN_DAYS = 180


def date_label(value: str | None) -> str:
    """Format a local performance date such as 2026-12-24T19:30 as „Do 24.12.2026, 19:30“."""
    if not value:
        return "Termin offen"
    parsed = dt.datetime.fromisoformat(value)
    label = f"{WEEKDAYS[parsed.weekday()]} {parsed:%d.%m.%Y}"
    return f"{label}, {parsed:%H:%M}" if "T" in value else label


def render_follow(organization_id: str | uuid.UUID) -> None:
    """Follow toggle for signed-in users; followed theatres feed „Demnächst“ on the friends page."""
    user = principal()
    if user is None:
        return
    target = uuid.UUID(str(organization_id))
    with get_session() as session:
        following = social.follows(session, user.id, target)
    st.button(
        "Gefolgt" if following else "Folgen",
        icon=":material/notifications_active:" if following else ":material/notifications:",
        type="primary" if following else "secondary",
        help="Nicht mehr folgen" if following else "Kommende Vorstellungen unter „Freunde → Demnächst“ sehen",
        key=f"follow_{target}",
        on_click=save,
        args=(social.set_follow, user.id, target, not following),
        kwargs={"done": "Nicht mehr gefolgt" if following else "Du folgst diesem Theater"},
    )


def render_together(production_id: str | uuid.UUID) -> None:
    """Show which friends also want to see this and invite them to an outing."""
    user = principal()
    if user is None:
        return
    target = uuid.UUID(str(production_id))
    today = dt.date.today()
    with get_session() as session:
        friend_ids = social.friend_ids(session, user.id)
        names = {
            row.id: social.public_name(row) for row in session.exec(select(User).where(col(User.id).in_(friend_ids)))
        }
        wanting = social.friends_wanting(session, user.id, [target]).get(target, {})
        production = session.get(Production, target)
        dates = social.future_dates(production, today, today + dt.timedelta(days=PLAN_DAYS)) if production else []
    key = f"outing_{target}"
    with st.popover(
        "Gemeinsam ansehen",
        icon=":material/group_add:",
        type="tertiary",
        help="Gemeinsam ansehen",
        key=f"{key}_popover",
    ):
        if wanting:
            st.caption(":material/group: Auch auf der Merkliste von " + ", ".join(sorted(wanting.values())))
        if not names:
            st.caption("Füge zuerst Freundinnen oder Freunde hinzu.")
            st.page_link("views/social.py", label="Zu Freunde", icon=":material/group:")
            return
        with st.form(key, clear_on_submit=True, border=False):
            ordered = sorted(names, key=lambda friend: (friend not in wanting, names[friend].casefold()))
            guests = st.multiselect(
                "Wen einladen?",
                ordered,
                default=[friend for friend in ordered if friend in wanting],
                format_func=names.__getitem__,
            )
            date = st.selectbox(
                "Termin",
                dates,
                index=None,
                format_func=date_label,
                placeholder="Termin offen" if dates else "Keine Termine bekannt · Termin offen",
            )
            note = st.text_input("Notiz (optional)", max_chars=social.NOTE_LIMIT, placeholder="z. B. Treffpunkt")
            if st.form_submit_button("Einladen", icon=":material/send:"):
                save(social.create_outing, user.id, target, date, note, guests, done="Einladung verschickt")
