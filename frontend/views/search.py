"""One search line for theatres, productions, people and texts."""

from urllib.parse import urlencode

import streamlit as st

from backend.search import SearchError, catalog_search_params, parse_search
from frontend.public_data import catalog_page
from frontend.views.catalog import CATALOG_ROUTES, CATALOGS, _render_entries


def render_search() -> None:
    """Render bounded grouped results, linking to full existing catalogs."""
    st.title("Suche")
    query = st.text_input(
        "Theater, Produktionen, Personen und Texte suchen",
        key="q",
        bind="query-params",
        type="search",
        live="500ms",
        max_chars=500,
        placeholder="Hamlet Karlsruhe oder theatre=Schaubühne & Hamlet",
    ).strip()
    st.caption(
        "Begriffe werden mit UND verknüpft; Anführungszeichen halten Wortgruppen zusammen. "
        "Filter: theatre=, city=, country=, tag=, genre=, language=, kind=. Beispiel: tag=Schauspiel & Hamlet"
    )
    if not query:
        return
    try:
        parse_search(query)
        groups = {
            kind: catalog_page(model, query, [], limit=6, relevance=True) for kind, (model, *_) in CATALOGS.items()
        }
    except SearchError as error:
        st.error(str(error))
        return
    if not any(total for _, total in groups.values()):
        st.info("Keine passenden Einträge. Ändere die Begriffe oder entferne einen Suchfilter.")
        return
    for kind, (entries, total) in groups.items():
        if not total:
            continue
        st.header(f"{CATALOGS[kind][1]} · {total}", anchor=False)
        _render_entries(kind, entries)
        st.link_button(
            f"Alle {total} Treffer im Katalog",
            f"{CATALOG_ROUTES[kind]}?{urlencode(catalog_search_params(kind, query), doseq=True)}",
        )


if __name__ == "__main__":
    render_search()
