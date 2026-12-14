"""Friends: a bounded chronological feed, upcoming dates, outings, friend management and achievements."""

import datetime as dt
import uuid
from html import escape
from urllib.parse import quote

import streamlit as st
from sqlmodel import Session, col, select

from backend import library, social
from backend.models import LibraryEntry, LibraryVisit, User
from backend.user_management import get_session
from frontend.auth import login_button, principal
from frontend.views.helpers import entity_anchor, theatre_label
from frontend.views.personal import NUDGE, save
from frontend.views.together import date_label

st.title("Freunde")
user = principal()
if user is None:
    st.info(NUDGE, icon=":material/lock:")
    login_button("social_login")
    st.stop()

today = dt.date.today()
with get_session() as session:
    me = session.get(User, user.id)
if me is None:
    st.stop()
if not me.handle:
    st.info(
        "Lege im Profil einen Nutzernamen fest, damit Freundinnen und Freunde dich hinzufügen können.",
        title="Noch kein Nutzername",
        icon=":material/badge:",
    )
    st.page_link("views/profile.py", label="Profil bearbeiten", icon=":material/edit:")
elif not me.share_with_friends:
    st.caption(
        f"Du bist @{me.handle}. Deine Besuche sind privat; im Profil kannst du sie mit bestätigten Freunden teilen."
    )
else:
    st.caption(f"Du bist @{me.handle} und teilst Besuche, Sterne, Merkliste und Erfolge mit bestätigten Freunden.")


def line(html: str) -> None:
    """Render one trusted feed line containing entity links."""
    st.markdown(html, unsafe_allow_html=True)


def link(row: dict, kind: str = "production", id_field: str = "production_id", title_field: str = "name") -> str:
    """Anchor to an entity detail page."""
    return entity_anchor(row[title_field], kind, str(row[id_field]), path="detail")


feed_tab, upcoming_tab, outing_tab, friends_tab, achievement_tab = st.tabs(
    ["Neuigkeiten", "Demnächst", "Verabredungen", "Freundeskreis", "Erfolge"], key="tab", bind="query-params"
)

if feed_tab.open:
    with feed_tab:
        with get_session() as session:
            events = social.feed(session, user.id, today=today)
        if not events:
            st.caption(
                "Noch nichts Neues. Hier erscheinen Theaterbesuche und Erfolge von Freunden, "
                "die das Teilen eingeschaltet haben."
            )
        for event in events:
            who = f"<strong>{escape(event['who'])}</strong>"
            if event.get("handle"):
                who = f'<a href="nutzer?name={quote(event["handle"])}" target="_self">{who}</a>'
            when = event["on"].strftime("%d.%m.%Y")
            if event["kind"] == "achievement":
                line(
                    f":material/{event['icon']}: {who} hat den Erfolg <em>{escape(event['title'])}</em> erreicht · {when}"
                )
                continue
            target = entity_anchor(event["title"], event["target_kind"], str(event["target_id"]), path="detail")
            verb = "gelesen" if event["kind"] == "read" else "besucht"
            extras = [escape(event["theatre"])] if event.get("theatre") else []
            if event["kind"] == "rating":
                verb = f"mit {event['rating']} Sternen bewertet"
            elif event["rating"]:
                verb += f" und {event['rating']} Sterne vergeben"
            if event.get("date_precision") in {"year", "month"}:
                when = str(event["on"].year) if event["date_precision"] == "year" else event["on"].strftime("%m.%Y")
            icon = ":material/menu_book:" if event["kind"] == "read" else ":material/visibility:"
            line(f"{icon} {who} hat {target} {verb} · {' · '.join([*extras, when])}")
        if events:
            st.caption(f"Das war alles aus den letzten {social.FEED_DAYS} Tagen.")

if upcoming_tab.open:
    with upcoming_tab:
        with get_session() as session:
            rows = social.upcoming(session, user.id, today=today)
            followed = social.followed(session, user.id)
        if not rows:
            st.caption(
                f"Keine Termine in den nächsten {social.UPCOMING_DAYS} Tagen. Produktionen merken oder "
                "auf Theaterseiten „Folgen“ wählen; bekannte Vorstellungstermine erscheinen dann hier."
            )
        for row in rows:
            with st.container(border=True):
                where = theatre_label(row["theatre"] or "", row["city"])
                line(f"<strong>{link(row)}</strong> · {escape(where)}")
                with st.container(horizontal=True, gap="small"):
                    st.badge(
                        "Merkliste" if row["wished"] else "Gefolgtes Theater",
                        icon=":material/bookmark:" if row["wished"] else ":material/notifications:",
                        color="green" if row["wished"] else "gray",
                    )
                    for value in row["dates"][:3]:
                        st.badge(date_label(value), color="blue")
                    if len(row["dates"]) > 3:
                        st.caption(f"+{len(row['dates']) - 3} weitere")
                if row["friends"]:
                    st.caption(
                        ":material/group: Auch "
                        + ", ".join(row["friends"])
                        + " will das sehen. Auf der Produktionsseite „Gemeinsam ansehen“ wählen."
                    )
        with st.expander(f"Gefolgte Theater ({len(followed)})", icon=":material/notifications:"):
            if not followed:
                st.caption("Auf einer Theaterseite „Folgen“ wählen.")
            for organization in followed:
                left, right = st.columns([4, 1], vertical_alignment="center")
                with left:
                    line(entity_anchor(organization.name, "organization", str(organization.id), path="detail"))
                right.button(
                    "Entfolgen",
                    key=f"unfollow_{organization.id}",
                    type="tertiary",
                    on_click=save,
                    args=(social.set_follow, user.id, organization.id, False),
                    kwargs={"done": "Nicht mehr gefolgt"},
                )


def _logged(session: Session, user_id: uuid.UUID) -> set[tuple[object, dt.date | None]]:
    return set(
        session.exec(
            select(col(LibraryEntry.production_id), col(LibraryVisit.visited_on))
            .join(LibraryVisit, col(LibraryVisit.entry_id) == LibraryEntry.id)
            .where(LibraryEntry.user_id == user_id, LibraryVisit.kind == "watched")
        ).all()
    )


STATUS = {"invited": ":gray[offen]", "accepted": ":green[dabei]", "declined": ":red[abgesagt]"}

if outing_tab.open:
    with outing_tab:
        with get_session() as session:
            plans = social.outings(session, user.id)
            logged = _logged(session, user.id)
        if not plans:
            st.caption("Noch keine Verabredungen. Auf einer Produktionsseite „Gemeinsam ansehen“ wählen.")
        for plan in plans:
            day = dt.date.fromisoformat(plan["date"][:10]) if plan["date"] else None
            past = day is not None and day < today
            with st.container(border=True):
                line(f"<strong>{link(plan)}</strong> · {escape(theatre_label(plan['theatre'] or '', plan['city']))}")
                st.markdown(
                    f":material/event: {date_label(plan['date'])} · organisiert von {plan['organizer']}  \n"
                    + " · ".join(f"{name} {STATUS[status]}" for name, status in plan["guests"])
                )
                if plan["note"]:
                    st.caption(plan["note"])
                with st.container(horizontal=True, gap="small"):
                    if plan["my_status"] and not past:
                        for status, label, icon in (
                            ("accepted", "Zusagen", ":material/check:"),
                            ("declined", "Absagen", ":material/close:"),
                        ):
                            st.button(
                                label,
                                icon=icon,
                                key=f"answer_{plan['id']}_{status}",
                                type="primary" if plan["my_status"] == status else "secondary",
                                disabled=plan["my_status"] == status,
                                on_click=save,
                                args=(social.answer_outing, user.id, plan["id"], status),
                                kwargs={"done": "Antwort gespeichert"},
                            )
                    joined = plan["is_organizer"] or plan["my_status"] == "accepted"
                    if past and joined and (plan["production_id"], day) not in logged:
                        st.button(
                            "Als gesehen eintragen",
                            icon=":material/visibility:",
                            key=f"log_{plan['id']}",
                            on_click=save,
                            args=(library.add_visit, user.id, "production", plan["production_id"], "watched", day),
                            kwargs={"done": "Im Tagebuch eingetragen"},
                        )
                    if plan["is_organizer"]:
                        with st.popover("Verabredung löschen", icon=":material/delete:", type="tertiary"):
                            st.caption("Alle Eingeladenen sehen die Verabredung danach nicht mehr.")
                            st.button(
                                "Endgültig löschen",
                                type="primary",
                                key=f"cancel_{plan['id']}",
                                on_click=save,
                                args=(social.cancel_outing, user.id, plan["id"]),
                                kwargs={"done": "Verabredung gelöscht"},
                            )

if friends_tab.open:
    with friends_tab:
        with (
            st.form("friend_request", clear_on_submit=True, border=False),
            st.container(horizontal=True, vertical_alignment="bottom"),
        ):
            handle = st.text_input("Nutzername", placeholder="@nutzername", max_chars=31)
            submitted = st.form_submit_button("Anfrage senden", icon=":material/person_add:")
        if submitted and handle.strip():
            try:
                with get_session() as session:
                    outcome = social.request_friend(session, user.id, handle)
                    session.commit()
            except ValueError as error:
                st.error(str(error))
            else:
                st.success(
                    {
                        "requested": "Anfrage gesendet.",
                        "accepted": "Ihr seid jetzt befreundet.",
                        "exists": "Ihr seid schon befreundet oder die Anfrage ist bereits unterwegs.",
                    }[outcome]
                )
        st.caption("Freundschaften sind gegenseitig. Nur bestätigte Freunde sehen, was du teilst.")
        with get_session() as session:
            people = social.friends(session, user.id)
        sections = {
            "incoming": "Anfragen an dich",
            "friend": "Freundinnen und Freunde",
            "outgoing": "Gesendete Anfragen",
        }
        for state, heading in sections.items():
            group = [row for row in people if row["state"] == state]
            if not group:
                continue
            st.subheader(heading, anchor=False)
            for row in group:
                left, right = st.columns([3, 2], vertical_alignment="center")
                with left:
                    shares = "" if row["shares"] or state != "friend" else " · teilt nichts"
                    line(
                        f'<a href="nutzer?name={quote(row["handle"] or "")}" target="_self">'
                        f"{escape(row['name'])}</a> · @{escape(row['handle'] or '')}{shares}"
                    )
                with right, st.container(horizontal=True, horizontal_alignment="right", gap="small"):
                    if state == "incoming":
                        st.button(
                            "Annehmen",
                            key=f"accept_{row['id']}",
                            type="primary",
                            on_click=save,
                            args=(social.respond_friend, user.id, row["id"]),
                            kwargs={"accept": True, "done": "Angenommen"},
                        )
                        st.button(
                            "Ablehnen",
                            key=f"decline_{row['id']}",
                            on_click=save,
                            args=(social.respond_friend, user.id, row["id"]),
                            kwargs={"accept": False, "done": "Abgelehnt"},
                        )
                    else:
                        with st.popover(
                            "Entfernen" if state == "friend" else "Zurückziehen",
                            type="tertiary",
                            key=f"remove_popover_{row['id']}",
                        ):
                            st.caption("Offene Einladungen zwischen euch werden ebenfalls zurückgezogen.")
                            st.button(
                                "Bestätigen",
                                type="primary",
                                key=f"remove_{row['id']}",
                                on_click=save,
                                args=(social.remove_friend, user.id, row["id"]),
                                kwargs={"done": "Entfernt"},
                            )
        if not people:
            st.caption("Noch keine Freundinnen oder Freunde. Oben einen Nutzernamen eingeben.")

if achievement_tab.open:
    with achievement_tab:
        with get_session() as session:
            mine = social.achievements(session, {user.id})[user.id]
        if not mine:
            st.caption("Noch keine Erfolge definiert.")
        st.caption("Erfolge entstehen aus deinem Tagebuch. Es gibt keine Ranglisten.")
        with st.grid(3, min_column_width=220):
            for row in mine:
                achievement = row["achievement"]
                with st.container(border=True, height="stretch"):
                    earned = row["earned_on"] is not None
                    st.markdown(
                        f"### :material/{achievement.icon}: {achievement.title}"
                        if earned
                        else f"### :gray[:material/{achievement.icon}: {achievement.title}]"
                    )
                    if achievement.description:
                        st.caption(achievement.description)
                    if earned:
                        st.badge(f"Erreicht am {row['earned_on']:%d.%m.%Y}", icon=":material/check:", color="green")
                    else:
                        st.progress(
                            row["progress"] / achievement.threshold,
                            text=f"{row['progress']} von {achievement.threshold}",
                        )
