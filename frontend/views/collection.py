"""Private collection with shared cards, a visit timeline and named lists."""

import datetime as dt
import uuid
from collections.abc import Callable
from functools import partial
from html import escape
from urllib.parse import urlencode

import streamlit as st
from sqlmodel import col, select

from backend import library
from backend.date_precision import DatePrecision, format_date, parse_date
from backend.focus import entity_filter
from backend.models import Production, Text
from backend.search import SearchError, parse_search
from backend.user_management import get_session
from frontend.auth import Principal, login_button, principal
from frontend.focus import focused
from frontend.management.filters import filter_panel, render_active_filters
from frontend.public_data import catalog_page
from frontend.views.helpers import entity_anchor, theatre_label
from frontend.views.organization import production_card_heading, render_production_card_content
from frontend.views.personal import (
    NUDGE,
    _visit_form,
    render_collection_actions,
    render_rating,
    render_rating_summary,
    save,
    visit_edit,
    visit_feedback,
)
from frontend.views.staging_hover import staging_hover
from frontend.views.text import _render_staging_map, stagings

st.title("Meine Sammlung")
user = principal()
if user is None:
    st.info(NUDGE, icon=":material/lock:")
    login_button("collection_login", intent={"kind": "collection", "target": ""})
    st.stop()

visit_feedback(user, key="collection")
with get_session() as session:
    entries = library.collection(session, user.id)
    lists = library.playlists(session, user.id)
    if focused():
        ids = {
            model: set(
                session.exec(
                    select(model.id).where(
                        col(model.id).in_([entry["target_id"] for entry in entries if entry["kind"] == kind]),
                        entity_filter(model),
                    )
                )
            )
            for kind, model in (("production", Production), ("text", Text))
        }
        entries = [
            entry
            for entry in entries
            if uuid.UUID(str(entry["target_id"])) in ids[Production if entry["kind"] == "production" else Text]
        ]


def card(entry: dict, key: str, owner: Principal, *, list_actions: Callable[[], None] | None = None) -> None:
    """Use catalogue card styling, with collection-local controls and text links."""
    title = (
        production_card_heading(entry["title"], str(entry["target_id"]))
        if entry["kind"] == "production"
        else '<div class="production-card-title"><h4>'
        + entity_anchor(entry["title"], "text", str(entry["target_id"]), path="detail")
        + "</h4></div>"
    )
    where = theatre_label(entry["theatre"] or "", entry["city"])
    metadata = " · ".join(filter(None, ("Text" if entry["kind"] == "text" else "Produktion", where)))
    content = (
        f'<article class="production-card">{title}<p class="production-card-meta">{escape(metadata)}</p></article>'
    )

    def actions() -> None:
        with st.container(horizontal=True, vertical_alignment="center", gap="medium"):
            render_rating_summary(entry["kind"], entry["target_id"])
            if entry["rating"]:
                render_rating(entry["rating"])
        if entry["review"]:
            st.text(entry["review"])
        with st.container(horizontal=True, vertical_alignment="center"):
            if list_actions:
                list_actions()
            with st.container(horizontal=True, horizontal_alignment="right"):
                render_collection_actions(owner, entry, key)

    render_production_card_content(key, content, entry["card_tags"], actions=actions)


def _list_item_actions(owner: Principal, playlist_id: uuid.UUID, entry_id: uuid.UUID, index: int, count: int) -> None:
    with st.container(
        horizontal=True,
        vertical_alignment="center",
        width="content",
        gap=2,
        key=f"list-controls-{playlist_id}-{entry_id}",
    ):
        st.html('<style>[class*="st-key-list-controls-"] button { height: 24px; min-height: 24px; }</style>')
        for direction, label, icon in (
            (-1, "Nach oben", ":material/arrow_upward:"),
            (1, "Nach unten", ":material/arrow_downward:"),
        ):
            st.button(
                "",
                icon=icon,
                help=label,
                type="tertiary",
                width=24,
                key=f"move_{playlist_id}_{entry_id}_{direction}",
                disabled=(index == 0 if direction == -1 else index == count - 1),
                on_click=save,
                args=(library.move_playlist_item, owner.id, playlist_id, entry_id, direction),
                kwargs={"done": "Reihenfolge gespeichert"},
            )
        st.button(
            "",
            icon=":material/delete:",
            help="Aus dieser Liste entfernen",
            type="tertiary",
            width=24,
            key=f"rm_{playlist_id}_{entry_id}",
            on_click=save,
            args=(library.remove_from_playlist, owner.id, playlist_id, entry_id),
            kwargs={"done": "Entfernt"},
        )


def search_label(row: dict, kind: str) -> str:
    """Disambiguate editions and productions, retaining the precision of source dates."""
    if kind == "production":
        premiere = row.get("premiere")
        date = "Premiere unbekannt"
        if premiere:
            parsed, inferred = parse_date(premiere)
            date = "Premiere " + format_date(parsed, DatePrecision(row.get("premiere_precision") or inferred))
        where = theatre_label(
            (row.get("organization") or {}).get("name", ""),
            (row.get("organization") or {}).get("address_locality"),
        )
        return " — ".join(filter(None, (row.get("name", ""), where, date))) + f" · {str(row['id'])[:8]}"
    credits = row.get("contributions") or []
    authors = ", ".join(
        credit["person"]["name"]
        for credit in credits
        if credit.get("role") == "author" and (credit.get("person") or {}).get("name")
    )
    year = row.get("published") or row.get("created")
    return (
        " — ".join(
            (
                row["title"],
                authors or "Autor unbekannt",
                ", ".join(row.get("languages") or []) or "Sprache unbekannt",
                str(year)[:4] if year else "Jahr unbekannt",
            )
        )
        + f" · {str(row['id'])[:8]}"
    )


with st.expander("Lektüre / Theaterbesuch hinzufügen", icon=":material/add:", key="collection_add"):
    kind = st.segmented_control(
        "Was eintragen?",
        ["production", "text"],
        default="production",
        format_func=lambda value: "Gesehen" if value == "production" else "Gelesen",
        key="collection_add_kind",
    )
    query = st.text_input(
        "Produktion oder Text suchen",
        type="search",
        live="500ms",
        key="collection_add_search",
        placeholder="Titel, Theater oder Ort",
        max_chars=500,
    ).strip()
    if query and kind:
        try:
            parse_search(query)
            results, total = catalog_page(
                Production if kind == "production" else Text, query, [], limit=12, relevance=True
            )
        except SearchError as error:
            st.error(str(error))
        else:
            options = {row["id"]: search_label(row, kind) for row in results}
            catalog_url = ("produktionen" if kind == "production" else "texte") + "?" + urlencode({"q": query})
            st.link_button("Im vollständigen Katalog weitersuchen", catalog_url, icon=":material/search:")
            if options:
                st.caption(f"{len(results)} von {total} Treffern. Suche eingrenzen, falls der passende Eintrag fehlt.")
                chosen = st.selectbox(
                    "Treffer",
                    list(options),
                    format_func=options.__getitem__,
                    index=None,
                    key=f"collection_add_target_{kind}",
                )
                if chosen:
                    _visit_form(
                        user,
                        kind,
                        uuid.UUID(chosen),
                        "watched" if kind == "production" else "read",
                        {},
                        prefix="collection_add_",
                    )
            else:
                st.caption("Keine Treffer. Titel, Theater oder Ort ändern.")

wishes = [entry for entry in entries if entry["want"]]
visits = sorted(
    ((visit, entry) for entry in entries for visit in entry["visits"]),
    key=lambda pair: (pair[0].visited_on is not None, pair[0].visited_on, pair[0].created_at, str(pair[0].id)),
    reverse=True,
)
opinions = [entry for entry in entries if not entry["visits"] and (entry["rating"] or entry["review"])]
labels = [
    f"Merkliste :gray-badge[{len(wishes)}]",
    f"Tagebuch :gray-badge[{len(visits) + len(opinions)}]",
    f"Listen :gray-badge[{len(lists)}]",
]


def sync_tab() -> None:
    """Keep URLs independent of changing count badges."""
    st.query_params["tab"] = st.session_state["collection_tabs"].split(" :gray-badge[")[0].casefold()


# Native tabs bind the complete label; dynamic counts would invalidate shared links.
tab_labels = {label.split(" :gray-badge[")[0].casefold(): label for label in labels}
st.session_state["collection_tabs"] = tab_labels.get(st.query_params.get("tab", "merkliste").casefold(), labels[0])
wish_tab, diary_tab, list_tab = st.tabs(labels, key="collection_tabs", on_change=sync_tab)

if wish_tab.open:
    with wish_tab:
        if not wishes:
            st.caption("Noch nichts gemerkt. Auf Text- oder Produktionsseiten „Merken“ wählen.")
        for entry in wishes:
            key = f"wish-{entry['entry_id']}"
            card(entry, key, user)
            if entry["kind"] == "text":
                with st.expander("Wo läuft das?", icon=":material/location_on:"):
                    related = stagings(entry["target_id"])
                    st.caption("Vorstellungstermine aus den Quellen sind bestätigt; Premieren sind nur Hinweise.")
                    for production in related:
                        st.markdown(
                            entity_anchor(production["name"], "production", str(production["id"]), path="detail"),
                            unsafe_allow_html=True,
                        )
                        dates = production.get("performance_dates", [])
                        future = [date for date in dates if date[:10] >= dt.date.today().isoformat()]
                        st.caption(
                            "Bestätigte Vorstellungen: " + ", ".join(future)
                            if future
                            else f"Keine zukünftigen Vorstellungen bekannt · Premiere: {production['premiere']}"
                        )
                        if st.button("Diese Produktion merken", key=f"plan_{entry['entry_id']}_{production['id']}"):
                            save(
                                library.set_want,
                                user.id,
                                "production",
                                production["id"],
                                True,
                                done="Produktion gemerkt",
                            )
                        with st.popover(
                            "Besuch dieser Produktion eintragen",
                            key=f"log_staging_{entry['entry_id']}_{production['id']}",
                        ):
                            _visit_form(
                                user, "production", production["id"], "watched", {}, prefix=f"wish_{entry['entry_id']}_"
                            )
                    if not related:
                        st.caption("Noch keine Produktionen zu diesem Text bekannt.")

if diary_tab.open:
    with diary_tab:
        with filter_panel("diary_filters", 5) as grid:
            with grid.cell():
                search = (
                    st.text_input(
                        "Suche",
                        type="search",
                        live="500ms",
                        key="diary_search",
                        persist_state="session",
                        bind="query-params",
                    )
                    .strip()
                    .casefold()
                )
            with grid.cell():
                kinds = st.multiselect(
                    "Eintrag",
                    ["Gesehen", "Gelesen", "Nur Bewertung"],
                    key="diary_kind",
                    persist_state="session",
                    bind="query-params",
                )
            with grid.cell():
                theatres = st.multiselect(
                    "Theater",
                    sorted({e["theatre"] for e in entries if e["theatre"]}),
                    key="diary_theatre",
                    persist_state="session",
                    bind="query-params",
                )
            with grid.cell():
                years = st.multiselect(
                    "Jahr",
                    sorted({v.visited_on.year for v, _ in visits if v.visited_on}, reverse=True),
                    key="diary_year",
                    persist_state="session",
                    bind="query-params",
                )
            with grid.cell():
                rated = st.checkbox(
                    "Nur mit Bewertung / Rezension", key="diary_rated", persist_state="session", bind="query-params"
                )
        active = {
            label: value
            for label, value in [
                ("Suche", search),
                ("Eintrag", kinds),
                ("Theater", theatres),
                ("Jahr", years),
                ("Bewertung", rated),
            ]
            if value
        }
        resets = {
            "Suche": {"diary_search": ""},
            "Eintrag": {"diary_kind": []},
            "Theater": {"diary_theatre": []},
            "Jahr": {"diary_year": []},
            "Bewertung": {"diary_rated": False},
        }

        def matches(entry: dict, label: str) -> bool:
            """Match the shared diary filters without treating undated visits as dated."""
            return (
                (
                    not search
                    or search
                    in " ".join(str(entry[field] or "") for field in ("title", "theatre", "city", "review")).casefold()
                )
                and (not kinds or label in kinds)
                and (not theatres or entry["theatre"] in theatres)
                and (not rated or bool(entry["rating"] or entry["review"]))
            )

        shown = [
            (visit, entry)
            for visit, entry in visits
            if matches(entry, "Gelesen" if visit.kind == "read" else "Gesehen")
            and (not years or (visit.visited_on and visit.visited_on.year in years))
        ]
        unrouted = [entry for entry in opinions if not years and matches(entry, "Nur Bewertung")]
        if st.session_state.pop("_visit_saved", False):
            added_index = next(
                (
                    index
                    for index, (visit, _) in enumerate(shown)
                    if str(visit.id) == st.session_state.get("_undo_visit")
                ),
                0,
            )
            st.session_state["diary_page"] = added_index // 20 + 1
        render_active_filters(
            active,
            resets,
            key="diary_filters",
            count=f"{len(shown) + len(unrouted)} von {len(visits) + len(opinions)} Einträgen",
        )
        if not shown and not unrouted:
            st.caption(
                "Keine Einträge für diese Filter. Filter zurücksetzen oder oben Lektüre / Theaterbesuch hinzufügen."
            )
        if len(shown) > 20:
            pages = (len(shown) + 19) // 20
            if st.session_state.get("diary_page", 1) > pages:
                st.session_state["diary_page"] = pages
            page = st.number_input(
                "Tagebuchseite", min_value=1, max_value=pages, step=1, key="diary_page", bind="query-params"
            )
            st.caption("20 Besuche pro Seite. Die Karte folgt der aktuellen Seite und den Filtern.")
            shown = shown[(page - 1) * 20 : page * 20]
        rows = [
            {**entry, "id": f"visit-{visit.id}", "status": "recent", "start": None}
            for visit, entry in shown
            if visit.kind == "watched"
        ]
        highlighted = staging_hover(rows, key="diary_hover")
        st.html("""
<style>
.st-key-diary_timeline {
    background: linear-gradient(currentColor, currentColor) center / 2px 100% no-repeat;
}
.diary-date { opacity: .6; margin: 0; }
.diary-date-left { text-align: right; }
.diary-dot { display: block; margin: auto;
    width: .6rem; height: .6rem; border-radius: 50%; background: currentColor; }
@media (min-width: 641px) {
    [class*="st-key-diary-row-"]:has(.diary-date-right)
        > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"] { flex-direction: row-reverse; }
}
@media (max-width: 640px) {
    .st-key-diary_timeline { background: none; }
    .diary-date { text-align: left; }
    .diary-dot { display: none; }
    [class*="st-key-diary-row-"] > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"]
        > [data-testid="stColumn"]:has(.diary-dot) { display: none; }
}
</style>
""")
        with st.container(key="diary_timeline"):
            for index, (visit, entry) in enumerate((v, e) for v, e in shown if v.visited_on):
                with st.container(key=f"diary-row-{visit.id}"):
                    date_column, dot_column, card_column = st.columns([1, 0.15, 1], vertical_alignment="center")
                    with dot_column:
                        st.html('<span class="diary-dot" aria-hidden="true"></span>')
                    with date_column:
                        day = library.visit_date_label(visit)
                        label = "Gelesen" if visit.kind == "read" else "Gesehen"
                        side = "right" if index % 2 == 0 else "left"
                        st.html(f'<p class="diary-date diary-date-{side}">{day}<br>{label}</p>')
                    with card_column:
                        card(entry, f"visit-{visit.id}", user)
                        if visit.venue:
                            st.caption(f"Spielort: {visit.venue}")
                        visit_edit(user, visit, prefix="timeline_")
        undated = [(visit, entry) for visit, entry in shown if visit.visited_on is None]
        if undated or unrouted:
            st.subheader("Ohne Datum", anchor=False)
            with st.grid(2, min_column_width=260):
                for visit, entry in undated:
                    with st.container():
                        st.caption("Gelesen" if visit.kind == "read" else "Gesehen")
                        card(entry, f"visit-{visit.id}", user)
                        if visit.venue:
                            st.caption(f"Spielort: {visit.venue}")
                        visit_edit(user, visit, prefix="timeline_")
                for entry in unrouted:
                    with st.container():
                        st.caption("Bewertung ohne Lektüre / Besuch")
                        card(entry, f"opinion-{entry['entry_id']}", user)
        _render_staging_map(rows, "collection", highlighted, diary=True)
        st.caption(
            "Lektüren, Besuche ohne konkrete Produktion und Theater ohne Koordinaten erscheinen nicht auf der Karte. "
            "Die Karte zeigt Theateradressen, nicht unbedingt den besuchten Spielort."
        )

if list_tab.open:
    with list_tab:
        with st.form("new_playlist", clear_on_submit=True, border=False):
            st.text_input("Neue Liste", placeholder="z. B. Must see", key="new_playlist_name")
            st.form_submit_button(
                "Anlegen",
                icon=":material/add:",
                on_click=lambda: save(
                    library.create_playlist, user.id, st.session_state["new_playlist_name"], done="Liste angelegt"
                ),
            )
        if not lists:
            st.caption(
                "Liste anlegen oder bei einem Eintrag „Liste“ wählen. Texte und Produktionen können zusammen hinein."
            )
        for playlist in lists:
            items = [entry for entry in entries if playlist.id in entry["playlists"]]
            with st.expander(f"{playlist.name} ({len(items)})", icon=":material/list:"):
                if playlist.system_kind:
                    st.caption("Automatische Liste · öffentlich im Profil · nicht bearbeitbar")
                else:
                    new_name = st.text_input(
                        "Listenname", value=playlist.name, max_chars=100, key=f"rename_{playlist.id}"
                    )
                    st.button(
                        "Umbenennen",
                        key=f"rename_save_{playlist.id}",
                        on_click=save,
                        args=(library.rename_playlist, user.id, playlist.id, new_name),
                        kwargs={"done": "Liste umbenannt"},
                    )
                    visibility_key = f"public_list_{playlist.id}"
                    st.toggle(
                        "Im öffentlichen Profil anzeigen",
                        value=playlist.show_on_profile,
                        key=visibility_key,
                        help="Veröffentlicht Titel und Kataloglinks, keine Rezensionen oder Besuchsdaten. "
                        "Das Profil ist erst mit einem öffentlichen Nutzernamen erreichbar.",
                        on_change=lambda playlist_id=playlist.id, key=visibility_key: save(
                            library.set_playlist_public,
                            user.id,
                            playlist_id,
                            st.session_state[key],
                            done="Sichtbarkeit gespeichert",
                        ),
                    )
                if not items:
                    st.caption(
                        "Noch keine Einträge."
                        if playlist.system_kind
                        else "Bei einem Eintrag in Merkliste oder Tagebuch „Liste“ wählen, um ihn hinzuzufügen."
                    )
                for index, entry in enumerate(
                    sorted(items, key=lambda e: (e["playlists"][playlist.id], str(e["entry_id"])))
                ):
                    card(
                        entry,
                        f"list-{playlist.id}-{entry['entry_id']}",
                        user,
                        list_actions=(
                            None
                            if playlist.system_kind
                            else partial(_list_item_actions, user, playlist.id, entry["entry_id"], index, len(items))
                        ),
                    )
                if not playlist.system_kind:
                    with st.popover("Liste löschen", icon=":material/delete:"):
                        st.caption("Nur die Liste verschwindet; Merkliste, Tagebuch und Bewertungen bleiben.")
                        st.button(
                            "Endgültig löschen",
                            type="primary",
                            key=f"del_list_{playlist.id}",
                            on_click=save,
                            args=(library.delete_playlist, user.id, playlist.id),
                            kwargs={"done": "Liste gelöscht"},
                        )
