"""Compact icon row to remember, log, rate and list a text or production."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from base64 import b64encode
from collections.abc import Callable
from html import escape
from urllib.parse import quote

import streamlit as st
import streamlit.components.v2 as components
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session
from streamlit.delta_generator import DeltaGenerator

from backend import library, profile_images, social
from backend.models import LibraryVisit, User
from backend.user_management import get_session
from frontend.auth import Principal, login_button, principal

NUDGE = "Anmelden, damit Merkliste, Sterne und Rezensionen erhalten bleiben."
logger = logging.getLogger(__name__)
_STAR_PATH = "M12 2L15.1 8.3L22 9.3L17 14.2L18.2 21L12 17.8L5.8 21L7 14.2L2 9.3L8.9 8.3Z"
_REMOTE_AVATAR = components.component(
    "production_remote_avatar",
    js="""
export default function ({parentElement, data, setStateValue}) {
    const previous = parentElement.firstElementChild
    if (previous?.getAttribute("href") === data.href &&
        previous.getAttribute("aria-label") === data.label &&
        previous.firstElementChild?.getAttribute("src") === data.url) return
    const link = document.createElement("a")
    link.href = data.href
    link.target = "_self"
    link.style.display = "block"
    link.setAttribute("aria-label", data.label)
    const image = document.createElement("img")
    image.alt = ""
    image.referrerPolicy = "no-referrer"
    image.style.cssText = "display:block;width:32px;height:32px;object-fit:cover;border-radius:50%"
    image.onload = () => setStateValue("error", null)
    image.onerror = () => setStateValue("error", "Das Profilbild konnte nicht geladen werden.")
    image.src = data.url
    link.appendChild(image)
    parentElement.replaceChildren(link)
}
""",
)


def render_rating(
    rating: float, *, label: str = "Deine Bewertung", count: int | None = None, show_label: bool = True
) -> None:
    """Render continuous star fills, not rounded half-stars, with an accessible numeric label."""
    stars = []
    for index in range(5):
        percent = min(1, max(0, rating - index)) * 100
        outline = quote(
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
            f"stroke='black' stroke-width='1.5'><path d='{_STAR_PATH}'/></svg>",
            safe="",
        )
        filled = quote(
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>"
            "<defs><linearGradient id='fill' gradientUnits='objectBoundingBox'>"
            f"<stop offset='{percent:g}%' stop-color='black'/>"
            f"<stop offset='{percent:g}%' stop-color='black' stop-opacity='0'/>"
            f"</linearGradient></defs><path d='{_STAR_PATH}' fill='url(#fill)'/></svg>",
            safe="",
        )
        stars.append(
            f'<span aria-hidden="true" data-filled="{str(percent == 100).lower()}" data-fill="{percent:g}" '
            'style="display:block;width:1em;height:1em;position:relative;">'
            '<span style="position:absolute;inset:0;background:currentColor;'
            f'mask:url(&quot;data:image/svg+xml,{outline}&quot;) center / contain no-repeat;"></span>'
            '<span style="position:absolute;inset:0;background:currentColor;'
            f'mask:url(&quot;data:image/svg+xml,{filled}&quot;) center / contain no-repeat;"></span></span>'
        )
    text = f"{label}: {rating:g} von 5 Sternen" + (f" · {count} Bewertungen" if count is not None else "")
    prefix = ("Ø" if count is not None else ("Du" if label == "Deine Bewertung" else label)) if show_label else ""
    value = f"{rating:g}".replace(".", ",")
    total = f'<span class="rating-count" style="opacity:.7">#{count}</span>' if count is not None else ""
    st.html(
        f'<span class="rating-summary" role="img" aria-label="{escape(text)}" title="{escape(text)}" '
        f'data-average="{str(count is not None).lower()}" '
        'style="display:inline-flex;max-width:100%;color:var(--st-text-color);opacity:.75;'
        'font-size:.875rem;line-height:1.4;">'
        '<span aria-hidden="true" style="display:flex;align-items:center;gap:.4rem;flex-wrap:wrap;min-width:0;">'
        f'<span style="overflow-wrap:anywhere;">{escape(prefix)}{" " if prefix else ""}'
        f'<span class="rating-value">{value}</span></span>'
        f'<span style="display:flex;">{"".join(stars)}</span>{total}</span></span>',
        width="content",
    )


def render_rating_summary(kind: str, target_id: str | uuid.UUID) -> None:
    """Keep the public aggregate in the card or detail metadata, not inside personal controls."""
    with get_session() as session:
        summary = library.rating_summary(session, kind, target_id)
    if summary:
        render_rating(summary[0], label="Durchschnitt", count=summary[1])


def save(action: Callable, *args: object, done: str, on_success: Callable[[], None] | None = None) -> None:
    """Run one owner-scoped write in its own transaction; toast only after commit."""
    try:
        with get_session() as session:
            action(session, *args)
            session.commit()
    except ValueError as error:
        st.toast(str(error), icon=":material/error:")
        st.error(str(error))
    except SQLAlchemyError:
        logger.exception("Personal data write failed")
        st.error("Speichern fehlgeschlagen. Bitte erneut versuchen; deine Eingabe bleibt erhalten.")
    else:
        if on_success:
            on_success()
        st.toast(done, icon=":material/check:")


def _nudge(key: str, kind: str, target_id: str | uuid.UUID, action: str) -> None:
    st.caption(NUDGE)
    st.caption(
        "Rezensionen und Tagebuch bleiben privat. Sterne fließen anonym ab vier Bewertungen in den Durchschnitt ein."
    )
    login_button(key, intent={"kind": kind, "target": str(target_id), "action": action})


def _visit_form(
    user: Principal, kind: str, target_id: uuid.UUID, visit_kind: str, options: dict[str, str], *, prefix: str = ""
) -> None:
    key = f"{prefix}{visit_kind}_{user.id}_{target_id}"

    def submit() -> None:
        chosen = st.session_state.get(f"{key}_production")
        target_kind, target = ("production", uuid.UUID(chosen)) if chosen else (kind, target_id)
        day = st.session_state[f"{key}_date"]
        precision = st.session_state[f"{key}_precision"]
        if day and precision != "day":
            day = day.isoformat()[: 4 if precision == "year" else 7]

        def add(session: Session) -> None:
            previous = library.status(session, user.id, target_kind, target)
            visit = library.add_visit(
                session,
                user.id,
                target_kind,
                target,
                visit_kind,
                day,
                venue=st.session_state[f"{key}_venue"],
            )
            st.session_state["_new_visit_id"] = str(visit.id)
            st.session_state["_duplicate_visit"] = any(
                other.visited_on == visit.visited_on and (other.date_precision or "day") == visit.date_precision
                for other in previous["reads" if visit_kind == "read" else "watches"]
                if visit.visited_on is not None
            )

        def reveal() -> None:
            st.session_state["_undo_visit"] = st.session_state.pop("_new_visit_id")
            st.session_state["_visit_saved"] = True
            st.query_params["tab"] = "tagebuch"
            for field in ("diary_search", "diary_kind", "diary_theatre", "diary_year", "diary_rated"):
                st.session_state.pop(field, None)

        save(add, done="Im Tagebuch gespeichert", on_success=reveal)

    with st.container(border=False):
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
        st.selectbox(
            "Datumsgenauigkeit",
            ["day", "month", "year"],
            format_func={"day": "Genauer Tag", "month": "Nur Monat", "year": "Nur Jahr"}.__getitem__,
            key=f"{key}_precision",
        )
        st.text_input("Spielort (optional)", max_chars=200, key=f"{key}_venue")
        st.button("Speichern", key=f"{key}_submit", icon=":material/add:", on_click=submit)
    with get_session() as session:
        chosen = st.session_state.get(f"{key}_production")
        current = library.status(
            session, user.id, "production" if chosen else kind, uuid.UUID(chosen) if chosen else target_id
        )
    day = st.session_state.get(f"{key}_date")
    if (
        day
        and st.session_state[f"{key}_precision"] == "day"
        and any(
            visit.visited_on == day and (visit.date_precision or "day") == "day"
            for visit in current["reads" if visit_kind == "read" else "watches"]
        )
    ):
        st.warning("An diesem Tag schon eingetragen. Nochmals speichern fügt einen separaten Besuch hinzu.")


def visit_feedback(user: Principal, *, key: str) -> None:
    """Keep the last successful addition reversible without touching other visits."""
    visit_id = st.session_state.get("_undo_visit")
    if not visit_id:
        return
    st.success("Im Tagebuch gespeichert. Bewertung und Rezension bleiben unabhängig vom Besuch.")
    if st.session_state.get("_duplicate_visit"):
        st.warning("An diesem Datum gibt es bereits einen Eintrag. Der weitere Besuch wurde separat gespeichert.")

    def clear() -> None:
        st.session_state.pop("_undo_visit", None)
        st.session_state.pop("_visit_saved", None)

    st.button(
        "Letzten Eintrag rückgängig machen",
        key=f"{key}_undo_visit",
        on_click=save,
        args=(library.delete_visit, user.id, uuid.UUID(visit_id)),
        kwargs={"done": "Rückgängig gemacht", "on_success": clear},
    )
    if key != "collection":
        st.page_link("views/collection.py", label="Im Tagebuch ansehen", query_params={"tab": "tagebuch"})


def visit_edit(user: Principal, visit: LibraryVisit, *, prefix: str = "") -> None:
    """Accessible correction controls for a single diary event."""
    key = f"{prefix}edit_{visit.id}"
    with st.popover("Besuch bearbeiten", icon=":material/edit:"):
        day = st.date_input(
            "Datum", value=visit.visited_on, max_value=dt.date.today(), format="DD.MM.YYYY", key=f"{key}_date"
        )
        precision = st.selectbox(
            "Datumsgenauigkeit",
            ["day", "month", "year"],
            index=["day", "month", "year"].index(visit.date_precision or "day"),
            format_func={"day": "Genauer Tag", "month": "Nur Monat", "year": "Nur Jahr"}.__getitem__,
            key=f"{key}_precision",
        )
        venue = st.text_input("Spielort (optional)", value=visit.venue or "", max_chars=200, key=f"{key}_venue")
        raw = day.isoformat()[: {"day": 10, "month": 7, "year": 4}[precision]] if day else None
        st.button(
            "Änderungen speichern",
            key=f"{key}_save",
            on_click=save,
            args=(library.update_visit, user.id, visit.id, raw, venue),
            kwargs={"done": "Besuch aktualisiert"},
        )
        st.button(
            "Eintrag löschen",
            key=f"{key}_delete",
            on_click=save,
            args=(library.delete_visit, user.id, visit.id),
            kwargs={"done": "Gelöscht"},
        )


def _visits(user: Principal, visits: list, label: str, *, prefix: str = "") -> None:
    for visit in visits:
        left, right = st.columns([4, 1], vertical_alignment="center")
        left.caption(f"{label} {library.visit_date_label(visit)}" + (f" · {visit.venue}" if visit.venue else ""))
        with left:
            visit_edit(user, visit, prefix=prefix)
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


def _opinion_form(
    user: Principal,
    kind: str,
    target_id: uuid.UUID,
    state: dict,
    *,
    prefix: str = "",
    stars_container: DeltaGenerator | None = None,
) -> None:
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

    star = quote(f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><path d='{_STAR_PATH}'/></svg>", safe="")
    outline = quote(
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='1.5'>"
        f"<path d='{_STAR_PATH}'/></svg>",
        safe="",
    )
    st.html(
        f'<style>.st-key-{key}_stars [data-testid="stFeedbackButtonActive"] span:has(> img) '
        f'{{ background: currentColor; opacity: .75; mask: url("data:image/svg+xml,{star}") center / contain no-repeat; }}'
        f'.st-key-{key}_stars [data-testid="stFeedbackButtonActive"] img {{ visibility: hidden; }}'
        f'.st-key-production-own-rating .st-key-{key}_stars [data-testid="stFeedbackButton"] > span '
        f'{{ background: currentColor; opacity: .75; mask: url("data:image/svg+xml,{outline}") center / contain no-repeat; }}'
        f'.st-key-production-own-rating .st-key-{key}_stars [data-testid="stFeedbackButton"] > span > span '
        "{ visibility: hidden; }</style>"
    )
    st.markdown("**Deine Bewertung**")
    (stars_container or st).feedback(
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
        persist_state="session",
    )
    if state["rating"] is not None:

        def clear_rating(session: Session) -> None:
            current = library.status(session, user.id, kind, target_id)
            library.set_opinion(session, user.id, kind, target_id, None, current["review"])

        st.button(
            "Bewertung löschen",
            key=f"{key}_clear",
            on_click=save,
            args=(clear_rating,),
            kwargs={"done": "Bewertung gelöscht"},
        )
    st.caption("Rezension privat · Sterne anonym im Durchschnitt ab vier Bewertungen. Automatisch gespeichert.")
    if kind == "production":
        st.caption(
            "Eine Rezension oder Bewertung markiert diese Produktion als gesehen. "
            "Die Listen „Angeschaut“ und „Bewertet“ zeigen Titel öffentlich in deinem Profil, sobald du einen "
            "öffentlichen Nutzernamen hast."
        )


def _playlist_form(user: Principal, kind: str, target_id: uuid.UUID, state: dict, *, prefix: str = "") -> None:
    key = f"{prefix}list_{user.id}_{target_id}"
    with get_session() as session:
        playlists = library.playlists(session, user.id)
    lists = {str(item.id): item.name for item in playlists if not item.system_kind}
    automatic = [item.name for item in playlists if item.system_kind and item.id in state["playlists"]]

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
    if automatic:
        st.caption("Automatisch in: " + ", ".join(automatic) + " · nicht bearbeitbar")
    selected = [lists[str(playlist_id)] for playlist_id in state["playlists"] if str(playlist_id) in lists]
    if selected:
        st.caption("Bereits in: " + ", ".join(sorted(selected)))
    st.caption("Vorhandene Liste auswählen. Ein neuer Name legt eine neue Liste an.")
    st.selectbox(
        "Liste suchen oder erstellen",
        list(lists.values()),
        index=None,
        placeholder="Liste suchen oder Namen eingeben",
        accept_new_options=True,
        key=f"{key}_pick",
        on_change=submit,
        format_func=lambda name: ("✓ " if name in selected else "") + name,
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
    """Signed-in Gesehen / Merken / Bewerten / Liste controls."""
    user = principal()
    if user is None:
        return
    target_id = uuid.UUID(str(production_id))
    # shortcut: one status lookup per card, batch it in backend.library if pages grow beyond a few dozen cards.
    with get_session() as session:
        state = library.status(session, user.id, "production", target_id)
    key = f"card_{user.id}_{target_id}"
    _render_card_actions(user, "production", target_id, state, key)


def _render_card_actions(
    user: Principal,
    kind: str,
    target_id: uuid.UUID,
    state: dict,
    key: str,
    *,
    show_rating: bool = True,
    extra_action: Callable[[], None] | None = None,
) -> None:
    watches, want, rating = state["watches"], state["want"], state["rating"]
    visits = state["reads"] if kind == "text" else watches
    label = "Gelesen" if kind == "text" else "Gesehen"
    scope = f".st-key-card-controls-{key}"
    widgets = ", ".join(f".st-key-{key}_{action}" for action in ("seen", "want", "rating", "list", "together"))
    buttons = f"{scope} :is({widgets}) button"
    with st.container(
        horizontal=True,
        horizontal_alignment="right",
        vertical_alignment="center",
        width="content",
        wrap=True,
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
                f"{buttons} p {{ position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; "
                "overflow: hidden; clip-path: inset(50%); white-space: nowrap; border: 0; }"
                f'{buttons}[aria-haspopup="dialog"] > div > div[aria-hidden="true"] {{ display: none; }}'
                f'{buttons} span[aria-hidden="true"][translate="no"] {{ position: relative; '
                "display: inline-flex; align-items: center; justify-content: center; "
                "width: 1rem; height: 1rem; font-size: 1rem; line-height: 1; }"
            )
        ]
        for action, active, shape in (
            ("seen", bool(visits), ""),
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
            if action in ("seen", "want"):
                styles.append(
                    f".st-key-production-actions {scope} .st-key-{key}_{action} button {{ background: #d7e8dc; }}"
                )
            if action == "seen":
                styles.append(f"{selector} {{ color: #1d5c4a; }}")
                continue
            svg = quote(f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'>{shape}</svg>", safe="")
            color = "var(--st-text-color)" if action == "rating" else "var(--st-green-color, #1d5c4a)"
            styles.append(
                f"{selector} {{ color: {color}; font-size: 0 !important; }}"
                f'{selector}::after {{ content: ""; position: absolute; inset: 0; '
                "width: 1rem; height: 1rem; background: currentColor; "
                f'mask: url("data:image/svg+xml,{svg}") center / contain no-repeat; }}'
            )
        if state["playlists"]:
            styles.append(
                f'{scope} .st-key-{key}_list button span[aria-hidden="true"][translate="no"] '
                "{ color: var(--st-green-color, #1d5c4a); }"
            )
        st.html(f"<style>{''.join(styles)}</style>")
        with st.popover(
            label,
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
            "Gemerkt" if want else "Merken",
            icon=":material/bookmark:",
            type="tertiary",
            help="Gemerkt: von der Merkliste nehmen" if want else "Merken",
            key=f"{key}_want",
            on_click=save,
            args=(library.set_want, user.id, kind, target_id, not want),
            kwargs={"done": "Von der Merkliste entfernt" if want else "Auf der Merkliste gespeichert"},
        )
        if show_rating:
            with st.popover(
                "Bewerten",
                icon=":material/star:",
                type="tertiary",
                help=f"{rating} von 5 Sternen" if rating else "Bewerten",
                key=f"{key}_rating",
            ):
                _opinion_form(user, kind, target_id, state, prefix=f"{key}_")
        with st.popover(
            "Liste",
            icon=":material/playlist_add_check:" if state["playlists"] else ":material/playlist_add:",
            type="tertiary",
            help="Zu einer Liste hinzufügen",
            key=f"{key}_list",
        ):
            _playlist_form(user, kind, target_id, state, prefix=f"{key}_")
        if extra_action:
            with st.container(key=f"{key}_together", width="content"):
                extra_action()


def _render_profile_avatar(name: str, image_url: str | None, href: str | None, *, key: str) -> None:
    label = "Dein Profil" if href == "profil" else f"Profil von {name}"
    if image_url and not image_url.startswith(profile_images.PREFIX) and href:
        image = _REMOTE_AVATAR(
            key=key,
            data={"url": image_url.removeprefix("google:"), "href": href, "label": label},
            width=32,
            height=32,
            on_error_change=lambda: None,
        )
        if image.get("error"):
            st.warning(image["error"])
        return
    if not image_url:
        avatar = f'<span class="production-friend-initial" aria-hidden="true">{escape(name[:1].upper())}</span>'
    else:
        try:
            path = profile_images.image_path(image_url)
            if path is None:
                raise ValueError("Ungültiges Profilbild.")
            data = b64encode(path.read_bytes()).decode("ascii")
            avatar = f'<img class="production-friend-initial" src="data:image/png;base64,{data}" alt="">'
        except OSError, ValueError:
            st.warning("Das Profilbild konnte nicht geladen werden.")
            avatar = '<span class="production-friend-initial" aria-hidden="true"></span>'
    if href:
        avatar = f'<a href="{escape(href, quote=True)}" target="_self" aria-label="{escape(label)}">{avatar}</a>'
    st.html(avatar, width="content")


def _render_friend_ratings(user: Principal, target_id: str | uuid.UUID) -> None:
    with get_session() as session:
        friends = social.friend_ratings(session, user.id, uuid.UUID(str(target_id)))
    for name, rating, handle, image_url in friends:
        with st.container(horizontal=True, vertical_alignment="center", gap="xsmall", width="content"):
            href = f"nutzer?name={quote(handle)}" if handle else None
            _render_profile_avatar(name, image_url, href, key=f"friend_avatar_{handle}")
            label = escape(name)
            if handle:
                label = f'<a href="{href}" target="_self">{label}</a>'
            st.html(f'<span class="production-friend-name">{label}</span>', width="content")
            render_rating(rating, label=name, show_label=False)


def _render_production_actions(
    user: Principal | None,
    target_id: str | uuid.UUID,
    action_slot: DeltaGenerator,
    extra_action: Callable[[], None] | None,
) -> None:
    state = None
    image_url = None
    target = uuid.UUID(str(target_id)) if user else None
    with get_session() as session:
        summary = library.rating_summary(session, "production", target_id)
        if user and target is not None:
            state = library.status(session, user.id, "production", target)
            account = session.get(User, user.id)
            image_url = account.image_url if account else None
    with action_slot:
        if user and target is not None and state is not None:
            _render_card_actions(
                user,
                "production",
                target,
                state,
                f"detail_{user.id}_{target}",
                show_rating=False,
                extra_action=extra_action,
            )
        else:
            with st.container(key="production-anonymous-actions", horizontal=True, width="content", gap=2):
                for label, icon in (
                    ("Gesehen", ":material/visibility:"),
                    ("Merken", ":material/bookmark:"),
                    ("Liste", ":material/playlist_add:"),
                ):
                    with st.popover(label, icon=icon, type="tertiary", help=label):
                        _nudge(f"nudge_{label}_{target_id}", "production", target_id, label)

    with st.container(key="production-friends", gap="xsmall"):
        st.caption("Du und deine Freunde" if user else "Deine Bewertung")
        if summary:
            average, ratings = st.columns([1, 5], vertical_alignment="center", gap="small")
            with average:
                render_rating(summary[0], label="Durchschnitt", count=summary[1])
        else:
            ratings = st.container()
        with ratings, st.grid(2, min_column_width=245, gap="small"):
            with st.container(key="production-own-rating", horizontal=True, gap="xsmall", vertical_alignment="center"):
                _render_profile_avatar("Du", image_url, "profil" if user else None, key="own_avatar")
                st.html(
                    '<span style="display:flex;align-items:center;gap:.5rem">'
                    '<span class="production-friend-name"><a href="profil" target="_self">Du</a></span>'
                    f'<span style="opacity:.75">{state["rating"] or "-"}</span></span>'
                    if user and state is not None
                    else '<span class="production-friend-name">Du</span>',
                    width="content",
                )
                if user and target is not None and state is not None:
                    stars = st.container(width="content")
                    with (
                        st.container(key="production-review", width="content"),
                        st.popover(
                            "Rezension bearbeiten",
                            icon=":material/edit_note:",
                            type="tertiary",
                            help="Rezension bearbeiten",
                        ),
                    ):
                        _opinion_form(user, "production", target, state, stars_container=stars)
                else:
                    with st.popover("☆☆☆☆☆", type="tertiary", help="Bewerten"):
                        _nudge(f"nudge_Bewerten_{target_id}", "production", target_id, "Bewerten")
            if user:
                _render_friend_ratings(user, target_id)
        if state and state["review"]:
            st.caption("Deine Rezension · privat")
            st.text(state["review"])


def render_actions(
    kind: str,
    target_id: str | uuid.UUID,
    productions: dict[str, str] | None = None,
    *,
    extra_action: Callable[[], None] | None = None,
    action_slot: DeltaGenerator | None = None,
) -> None:
    """Merken / Gelesen / Gesehen / Bewerten / Liste; anonymous visitors get a gentle login nudge instead."""
    user = principal()
    if user and (intent := st.session_state.pop("_collection_intent", None)):
        st.info(f"Willkommen zurück. „{intent}“ ist unten verfügbar; bitte bestätige deine Eingabe dort.")
    if user:
        visit_feedback(user, key=f"detail_{kind}_{target_id}")
    if kind == "production":
        _render_production_actions(user, target_id, action_slot or st.container(), extra_action)
        return
    render_rating_summary(kind, target_id)
    row = st.columns(5)
    if user is None:
        labels = [
            ("Merken", ":material/bookmark_border:"),
            ("Gelesen", ":material/menu_book:"),
            ("Gesehen", ":material/visibility:"),
            ("Bewerten", ":material/star_border:"),
            ("Liste", ":material/playlist_add:"),
        ]
        for column, (label, icon) in zip(row, labels, strict=True):
            with column.popover(
                label,
                icon=icon,
                help=label,
                width="stretch",
            ):
                _nudge(f"nudge_{label}_{target_id}", kind, target_id, label)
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
        f"Du: {rating} ★" if rating else "Bewerten",
        icon=None if rating else ":material/star_border:",
        type="secondary",
        help=f"Deine Bewertung: {rating} von 5 Sternen" if rating else "Sterne und Rezension",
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
