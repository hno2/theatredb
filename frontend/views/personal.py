"""Compact icon row to remember, log, rate and list a text or production."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable
from urllib.parse import quote

import streamlit as st
from sqlmodel import Session

from backend import library
from backend.user_management import get_session
from frontend.auth import Principal, login_button, principal

NUDGE = "Anmelden, damit Merkliste, Sterne und Rezensionen erhalten bleiben."
_STAR_PATH = "M12 2L15.1 8.3L22 9.3L17 14.2L18.2 21L12 17.8L5.8 21L7 14.2L2 9.3L8.9 8.3Z"


def render_rating(rating: int) -> None:
    """Show the shared star shape at one size, with an explicit numeric rating."""
    stars = []
    for index in range(5):
        fill = "black" if index < rating else "none"
        svg = quote(
            f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='{fill}' "
            f"stroke='black' stroke-width='1.5'><path d='{_STAR_PATH}'/></svg>",
            safe="",
        )
        stars.append(
            f'<span aria-hidden="true" data-filled="{str(index < rating).lower()}" '
            'style="display:block;width:1em;height:1em;background:currentColor;'
            f'mask:url(&quot;data:image/svg+xml,{svg}&quot;) center / contain no-repeat;"></span>'
        )
    st.html(
        f'<span aria-label="{rating} von 5 Sternen" '
        'style="display:flex;align-items:center;gap:.25rem;font-size:.875rem;line-height:1;white-space:nowrap;">'
        f'<span style="display:flex;">{"".join(stars)}</span><span>{rating}/5</span></span>',
        width="content",
    )


def save(action: Callable, *args: object, done: str, on_success: Callable[[], None] | None = None) -> None:
    """Run one owner-scoped write in its own transaction; toast only after commit."""
    try:
        with get_session() as session:
            action(session, *args)
            session.commit()
    except ValueError as error:
        st.toast(str(error), icon=":material/error:")
    else:
        if on_success:
            on_success()
        st.toast(done, icon=":material/check:")


def _nudge(key: str) -> None:
    st.caption(NUDGE)
    login_button(key)


def _visit_form(
    user: Principal, kind: str, target_id: uuid.UUID, visit_kind: str, options: dict[str, str], *, prefix: str = ""
) -> None:
    key = f"{prefix}{visit_kind}_{user.id}_{target_id}"

    def submit() -> None:
        chosen = st.session_state.get(f"{key}_production")
        target_kind, target = ("production", uuid.UUID(chosen)) if chosen else (kind, target_id)
        save(
            library.add_visit,
            user.id,
            target_kind,
            target,
            visit_kind,
            st.session_state[f"{key}_date"],
            done="Gespeichert",
        )

    with st.form(key, clear_on_submit=True, border=False):
        if options:
            st.selectbox(
                "Welche Produktion?",
                list(options),
                format_func=options.__getitem__,
                index=None,
                placeholder="Unbekannt / andere",
                key=f"{key}_production",
            )
        st.date_input("Wann?", value=None, max_value=dt.date.today(), key=f"{key}_date", format="DD.MM.YYYY")
        st.form_submit_button("Speichern", icon=":material/add:", on_click=submit)


def _visits(user: Principal, visits: list, label: str, *, prefix: str = "") -> None:
    for visit in visits:
        left, right = st.columns([4, 1], vertical_alignment="center")
        left.caption(f"{label} {visit.visited_on.strftime('%d.%m.%Y') if visit.visited_on else '(ohne Datum)'}")
        right.button(
            "",
            icon=":material/delete:",
            type="tertiary",
            key=f"{prefix}del_{visit.id}",
            help="Eintrag löschen",
            on_click=save,
            args=(library.delete_visit, user.id, visit.id),
            kwargs={"done": "Gelöscht"},
        )


def _opinion_form(user: Principal, kind: str, target_id: uuid.UUID, state: dict, *, prefix: str = "") -> None:
    key = f"{prefix}opinion_{user.id}_{target_id}"

    def submit(field: str) -> None:
        def update(session: Session) -> None:
            current = library.status(session, user.id, kind, target_id)
            stars = st.session_state[f"{key}_stars"]
            rating = (None if stars is None else stars + 1) if field == "stars" else current["rating"]
            review = st.session_state[f"{key}_review"] if field == "review" else current["review"]
            library.set_opinion(session, user.id, kind, target_id, rating, review)

        failed = f"{key}_{field}_failed"
        st.session_state[failed] = True

        def clear_error() -> None:
            st.session_state[failed] = False

        save(update, done="Gespeichert", on_success=clear_error)

    if not st.session_state.get(f"{key}_stars_failed"):
        st.session_state[f"{key}_stars"] = None if state["rating"] is None else state["rating"] - 1
    if not st.session_state.get(f"{key}_review_failed"):
        st.session_state[f"{key}_review"] = state["review"] or ""

    st.markdown("**Deine Bewertung**")
    st.feedback(
        "stars",
        key=f"{key}_stars",
        on_change=submit,
        args=("stars",),
    )
    st.text_area(
        "Rezension (privat)",
        key=f"{key}_review",
        max_chars=10_000,
        placeholder="Was möchtest du festhalten?",
        on_change=submit,
        args=("review",),
    )
    st.caption("Privat · Änderungen werden automatisch gespeichert.")


def _playlist_form(user: Principal, kind: str, target_id: uuid.UUID, state: dict, *, prefix: str = "") -> None:
    key = f"{prefix}list_{user.id}_{target_id}"
    with get_session() as session:
        lists = {str(item.id): item.name for item in library.playlists(session, user.id)}

    def add(session: Session, name: str) -> None:
        playlist_id = library.create_playlist(session, user.id, name).id
        library.add_to_playlist(session, user.id, playlist_id, kind, target_id)

    def submit() -> None:
        value = st.session_state[f"{key}_pick"]
        if not value:
            return

        def clear() -> None:
            st.session_state[f"{key}_pick"] = None

        save(add, value, done="Zur Liste hinzugefügt", on_success=clear)

    st.markdown("**In Listen sammeln**")
    selected = [lists[str(playlist_id)] for playlist_id in state["playlists"] if str(playlist_id) in lists]
    if selected:
        st.caption("Bereits in: " + ", ".join(sorted(selected)))
    st.selectbox(
        "Liste suchen oder erstellen",
        list(lists.values()),
        index=None,
        placeholder="Liste suchen oder Namen eingeben",
        accept_new_options=True,
        key=f"{key}_pick",
        on_change=submit,
    )
    st.caption("Liste auswählen oder neuen Namen mit Enter bestätigen.")


def render_collection_actions(user: Principal, entry: dict, key: str) -> None:
    """Reuse the catalogue icon row with distinct keys for repeated diary entries."""
    state = {
        **entry,
        "reads": [visit for visit in entry["visits"] if visit.kind == "read"],
        "watches": [visit for visit in entry["visits"] if visit.kind == "watched"],
    }
    _render_card_actions(user, entry["kind"], entry["target_id"], state, key)


def render_card_actions(production_id: str | uuid.UUID) -> None:
    """Icon-only Gesehen / Merken / Bewerten / Liste; hidden for anonymous visitors."""
    user = principal()
    if user is None:
        return
    target_id = uuid.UUID(str(production_id))
    # shortcut: one status lookup per card, batch it in backend.library if pages grow beyond a few dozen cards.
    with get_session() as session:
        state = library.status(session, user.id, "production", target_id)
    key = f"card_{user.id}_{target_id}"
    _render_card_actions(user, "production", target_id, state, key)


def _render_card_actions(user: Principal, kind: str, target_id: uuid.UUID, state: dict, key: str) -> None:
    watches, want, rating = state["watches"], state["want"], state["rating"]
    visits = state["reads"] if kind == "text" else watches
    label = "Gelesen" if kind == "text" else "Gesehen"
    scope = f".st-key-card-controls-{key}"
    widgets = ", ".join(f".st-key-{key}_{action}" for action in ("seen", "want", "rating", "list"))
    buttons = f"{scope} :is({widgets}) button"
    with st.container(
        horizontal=True,
        horizontal_alignment="right",
        vertical_alignment="center",
        width="content",
        wrap=False,
        gap=2,
        key=f"card-controls-{key}",
    ):
        # Streamlit's bundled Material font has no filled variation.
        styles = [
            (
                f"{buttons} {{ width: 24px; min-width: 24px; height: 24px; min-height: 24px; "
                "padding: 0; display: flex; align-items: center; justify-content: center; }"
                f"{buttons} > div {{ width: 100%; height: 100%; display: flex; "
                "align-items: center; justify-content: center; gap: 0; margin: 0; }"
                f'{buttons}[aria-haspopup="dialog"] > div > div[aria-hidden="true"] {{ display: none; }}'
                f'{buttons} span[aria-hidden="true"][translate="no"] {{ position: relative; '
                "display: inline-flex; align-items: center; justify-content: center; "
                "width: 1rem; height: 1rem; font-size: 1rem; line-height: 1; }"
            )
        ]
        for action, active, shape in (
            (
                "seen",
                bool(visits),
                (
                    "<path fill-rule='evenodd' d='M1 12Q12 -2 23 12Q12 26 1 12M12 7a5 5 0 1 0 0 10a5 5 0 1 0 0-10'/>"
                    "<circle cx='12' cy='12' r='2.5'/>"
                ),
            ),
            ("want", want, "<path d='M5 4Q5 2 7 2H17Q19 2 19 4V22L12 18L5 22Z'/>"),
            (
                "rating",
                bool(rating or state["review"]),
                f"<path d='{_STAR_PATH}'/>",
            ),
        ):
            if not active:
                continue
            selector = f'{scope} .st-key-{key}_{action} button span[aria-hidden="true"][translate="no"]'
            if action == "seen" and kind == "text":
                styles.append(f"{selector} {{ color: #1d5c4a; }}")
                continue
            svg = quote(f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>{shape}</svg>", safe="")
            styles.append(
                f"{selector} {{ color: var(--st-green-color, #1d5c4a); font-size: 0; }}"
                f'{selector}::after {{ content: ""; position: absolute; inset: 0; '
                "width: 1rem; height: 1rem; background: currentColor; "
                f'mask: url("data:image/svg+xml,{svg}") center / contain no-repeat; }}'
            )
        st.html(f"<style>{''.join(styles)}</style>")
        with st.popover(
            "",
            icon=":material/menu_book:" if kind == "text" else ":material/visibility:",
            type="tertiary",
            help=f"{len(visits)} mal {label.lower()}" if visits else label,
            key=f"{key}_seen",
        ):
            _visits(user, visits, label, prefix=f"{key}_")
            if kind == "text":
                _visits(user, watches, "Gesehen", prefix=f"{key}_")
            _visit_form(user, kind, target_id, "read" if kind == "text" else "watched", {}, prefix=f"{key}_")
        st.button(
            "",
            icon=":material/bookmark:",
            type="tertiary",
            help="Gemerkt: von der Merkliste nehmen" if want else "Merken",
            key=f"{key}_want",
            on_click=save,
            args=(library.set_want, user.id, kind, target_id, not want),
            kwargs={"done": "Von der Merkliste entfernt" if want else "Auf der Merkliste gespeichert"},
        )
        with st.popover(
            "",
            icon=":material/star:",
            type="tertiary",
            help=f"{rating} von 5 Sternen" if rating else "Bewerten",
            key=f"{key}_rating",
        ):
            _opinion_form(user, kind, target_id, state, prefix=f"{key}_")
        with st.popover(
            "",
            icon=":material/playlist_add:",
            type="tertiary",
            help="Zu einer Liste hinzufügen",
            key=f"{key}_list",
        ):
            _playlist_form(user, kind, target_id, state, prefix=f"{key}_")


def render_actions(kind: str, target_id: str | uuid.UUID, productions: dict[str, str] | None = None) -> None:
    """Merken / Gelesen / Gesehen / Bewerten / Liste; anonymous visitors get a gentle login nudge instead."""
    user = principal()
    row = st.columns(5 if kind == "text" else 4)
    if user is None:
        labels = [
            ("Merken", ":material/bookmark_border:"),
            *([("Gelesen", ":material/menu_book:")] if kind == "text" else []),
            ("Gesehen", ":material/visibility:"),
            ("Bewerten", ":material/star_border:"),
            ("Liste", ":material/playlist_add:"),
        ]
        for column, (label, icon) in zip(row, labels, strict=True):
            with column.popover(label, icon=icon, help=label, width="stretch"):
                _nudge(f"nudge_{label}_{target_id}")
        return
    target_id = uuid.UUID(str(target_id))
    with get_session() as session:
        state = library.status(session, user.id, kind, target_id)

    want = state["want"]
    row[0].button(
        "Gemerkt" if want else "Merken",
        icon=":material/bookmark:" if want else ":material/bookmark_border:",
        type="primary" if want else "secondary",
        help="Von der Merkliste nehmen" if want else "Auf die Merkliste: will ich sehen",
        key=f"want_{user.id}_{target_id}",
        on_click=save,
        args=(library.set_want, user.id, kind, target_id, not want),
        kwargs={"done": "Von der Merkliste entfernt" if want else "Auf der Merkliste gespeichert"},
        width="stretch",
    )
    if kind == "text":
        reads = state["reads"]
        with row[1].popover(
            f"Gelesen {len(reads)}" if reads else "Gelesen",
            icon=":material/menu_book:",
            type="primary" if reads else "secondary",
            help="Diese Fassung gelesen",
            width="stretch",
        ):
            _visits(user, reads, "Gelesen")
            _visit_form(user, kind, target_id, "read", {})
    watches = state["watches"]
    seen = len(watches) + state["production_watches"]
    with row[-3].popover(
        f"Gesehen {seen}" if seen else "Gesehen",
        icon=":material/visibility:",
        type="primary" if seen else "secondary",
        help="Im Theater gesehen",
        width="stretch",
    ):
        if state["production_watches"]:
            st.caption(f"{state['production_watches']} mal über eine Produktion dieses Textes")
        _visits(user, watches, "Gesehen")
        _visit_form(user, kind, target_id, "watched", productions or {})
    rating = state["rating"]
    with row[-2].popover(
        "★" * rating if rating else "Bewerten",
        icon=None if rating else ":material/star_border:",
        type="primary" if rating or state["review"] else "secondary",
        help=f"{rating} von 5 Sternen" if rating else "Sterne und Rezension",
        width="stretch",
    ):
        _opinion_form(user, kind, target_id, state)
    lists = state["playlists"]
    with row[-1].popover(
        f"Liste {len(lists)}" if lists else "Liste",
        icon=":material/playlist_add_check:" if lists else ":material/playlist_add:",
        type="primary" if lists else "secondary",
        help="Zu einer eigenen Liste hinzufügen",
        width="stretch",
    ):
        _playlist_form(user, kind, target_id, state)
