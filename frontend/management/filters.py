"""Reusable collapsible filter section that turns Streamlit inputs into SQL WHERE clauses."""

import datetime as dt
import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

import streamlit as st
from sqlalchemy import JSON, String, cast, false, or_
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import SQLModel, col, select

from backend.config import PRODUCTION_CARD_COLORS
from backend.entity_management import get_unique_field_values, json_field_filter
from backend.models import Award, Organization, Person, Production, Text
from backend.search_normalization import contains_search
from backend.taxonomy import VOCABULARY, facet_filters, unmapped_source_tags
from frontend.i18n import gettext_text as _

if TYPE_CHECKING:
    from frontend.management.uifactory import _FieldUI

SqlFilter = ColumnElement[bool]

CATEGORY_FIELDS: dict[type[SQLModel], set[str]] = {
    Person: {"type", "nationality"},
    Organization: {"type", "tags", "address_locality", "address_country", "region"},
    Production: {"tags"},
    Text: {"genre", "languages", "keywords", "genre_labels"},
    Award: {"country"},
}
MAX_FILTER_OPTIONS = 200
# Controlled vocabularies (e.g. Theapolis role types) stay choosable even beyond the free-text cap.
VOCABULARY_FIELDS: set[tuple[type[SQLModel], str]] = {(Person, "type")}


@st.cache_data(ttl=300, show_spinner=False)
def field_value_options(model_cls: type[SQLModel], field_name: str) -> list[str] | None:
    """Cache bounded category choices; None means the field needs text search."""
    if (model_cls, field_name) in VOCABULARY_FIELDS:
        return get_unique_field_values(model_cls, field_name)
    if model_cls is Production and field_name == "tags":
        values = unmapped_source_tags(get_unique_field_values(model_cls, field_name))
    else:
        values = get_unique_field_values(model_cls, field_name, limit=MAX_FILTER_OPTIONS + 1)
    return values if len(values) <= MAX_FILTER_OPTIONS else None


def _contains(column: Any, value: str) -> SqlFilter:  # ruff: ignore[any-type]
    return contains_search(col(column), value)


def _json_contains(column: Any, value: str) -> SqlFilter:  # ruff: ignore[any-type]
    # JSON is serialized with ensure_ascii, so also match the escaped form of non-ASCII input.
    text = cast(column, String)
    return or_(text.icontains(value, autoescape=True), text.icontains(json.dumps(value)[1:-1], autoescape=True))


def _year_range(column: Any, start: int | None, end: int | None) -> list[SqlFilter]:  # ruff: ignore[any-type]
    clauses = []
    if start is not None:
        clauses.append(col(column) >= dt.datetime(start, 1, 1))
    if end is not None:
        clauses.append(col(column) < dt.datetime(end + 1, 1, 1))
    return clauses


def _number_range(column: Any, low: float | None, high: float | None) -> list[SqlFilter]:  # ruff: ignore[any-type]
    clauses = []
    if low is not None:
        clauses.append(col(column) >= low)
    if high is not None:
        clauses.append(col(column) <= high)
    return clauses


def render_form_filter_colors(labels: dict[str, str]) -> None:
    """Color selected Sparte chips using the same palette as production cards."""
    colors = {
        code: color
        for code, label, _, _ in VOCABULARY
        if code.startswith("form.")
        for color, aliases in PRODUCTION_CARD_COLORS.values()
        if label.casefold() in (alias.casefold() for alias in aliases)
    }
    rules = [
        ".st-key-tag_form span[data-tag] { background-color: #666; color: white; }",
        ".st-key-tag_form span[data-tag] button { color: inherit; }",
    ]
    for code, label in labels.items():
        if color := colors.get(code):
            escaped = "".join(f"\\{ord(char):x} " for char in label)
            selector = f'.st-key-tag_form span[aria-label="{escaped}"]'
            rules.append(f"{selector} {{ background-color: {color}; color: white; }}")
    # shortcut: Streamlit chip markup is not a public API, revisit after Streamlit upgrades.
    st.html(f"<style>{''.join(rules)}</style>")


def _render_range(field: _FieldUI, key: str, *, years: bool, shareable: bool) -> tuple[Any, Any]:
    low, high = st.columns(2)
    step = 1 if years or field.kind in {"int", "cast_range"} else 0.1
    suffix = " (Jahr)" if years else ""
    bind = "query-params" if shareable else None
    return (
        low.number_input(
            f"{field.label} von{suffix}",
            min_value=1 if years else 0 if field.kind == "cast_range" else None,
            max_value=9998 if years else None,
            value=None,
            step=step,
            key=f"{key}_from",
            bind=bind,
        ),
        high.number_input(
            f"{field.label} bis{suffix}",
            min_value=1 if years else 0 if field.kind == "cast_range" else None,
            max_value=9998 if years else None,
            value=None,
            step=step,
            key=f"{key}_to",
            bind=bind,
        ),
    )


def _render_facet_filter(field: _FieldUI, key: str, bind: Any) -> tuple[list[SqlFilter], Any]:  # ruff: ignore[any-type]
    labels = field.option_labels or {}
    selected = st.multiselect(
        field.label,
        field.options or [],
        key=key,
        bind=bind,
        format_func=lambda code: labels.get(code, code),
        placeholder="Auswählen",
        help="Mindestens eines der gewählten Merkmale; mehrere Merkmalsgruppen müssen alle zutreffen.",
    )
    return facet_filters({field.name: selected}), [labels.get(code, code) for code in selected] or None


def _render_cast_filter(field: _FieldUI, key: str, *, shareable: bool) -> tuple[list[SqlFilter], Any]:
    low, high = _render_range(field, key, years=False, shareable=shareable)
    if low is None and high is None:
        return [], None
    lower = col(getattr(Text, f"{field.name}_min"))
    upper = col(getattr(Text, f"{field.name}_max"))
    clauses = [or_(lower.is_not(None), upper.is_not(None))]
    if low is not None:
        clauses.append(or_(upper.is_(None), upper >= low))
    if high is not None:
        clauses.append(or_(lower.is_(None), lower <= high))
    if low is not None and high is not None and low > high:
        st.error("Die Untergrenze darf nicht über der Obergrenze liegen.")
        clauses.append(false())
    return clauses, [low, high]


def _render_field_filter(
    model_cls: type[SQLModel], field: _FieldUI, key: str, *, shareable: bool
) -> tuple[list[SqlFilter], Any]:
    bind = "query-params" if shareable else None
    if model_cls is Text and field.kind == "cast_range":
        return _render_cast_filter(field, key, shareable=shareable)
    column = getattr(model_cls, field.name, None)
    if column is None or not hasattr(column, "type") or field.kind == "uuid":
        return [], None
    if field.kind == "fk_select" and field.fk_model is not None:
        value = st.text_input(
            f"{field.label} enthält",
            key=key,
            type="search",
            live="500ms",
            bind=bind,
            placeholder="Suchbegriff eingeben",
        ).strip()
        if not value:
            return [], None
        target = field.fk_model
        related = select(sa_inspect(target).primary_key[0]).where(_contains(getattr(target, field.fk_display), value))
        return [col(column).in_(related)], value
    if field.kind == "bool":
        value = st.selectbox(
            field.label,
            [True, False],
            index=None,
            format_func=lambda v: "Ja" if v else "Nein",
            key=key,
            bind=bind,
            placeholder="Bitte wählen",
        )
        return ([] if value is None else [col(column) == value]), value
    if field.kind in {"domain_date", "datetime"}:
        start, end = _render_range(field, key, years=True, shareable=shareable)
        return _year_range(column, start, end), [start, end] if start is not None or end is not None else None
    if field.kind in {"int", "float"}:
        low, high = _render_range(field, key, years=False, shareable=shareable)
        return _number_range(column, low, high), [low, high] if low is not None or high is not None else None
    options = (
        field_value_options(model_cls, field.name)
        if field.name in CATEGORY_FIELDS.get(model_cls, set())
        else field.options
        if field.options is not None and len(field.options) <= MAX_FILTER_OPTIONS
        else None
    )
    if options is not None:
        labels = field.option_labels or {}
        values = st.multiselect(
            field.label,
            options,
            format_func=lambda v: labels.get(v, v),
            key=key,
            bind=bind,
            placeholder="Schlagworte wählen" if field.kind == "tags" else "Werte wählen",
        )
        clause = (
            json_field_filter(model_cls, field.name, values)
            if isinstance(column.type, JSON)
            else col(column).in_(values)
        )
        return ([clause] if values else []), [labels.get(value, value) for value in values] or None
    value = st.text_input(
        f"{field.label} enthält",
        key=key,
        type="search",
        live="500ms",
        bind=bind,
        placeholder="Suchbegriff eingeben",
    ).strip()
    if not value:
        return [], None
    return [_json_contains(column, value) if isinstance(column.type, JSON) else _contains(column, value)], value


def reset_filters(defaults: dict[str, Any]) -> None:
    """Restore widget defaults from a button callback, before the widgets render again."""
    for key, value in defaults.items():
        st.session_state[key] = value


@contextmanager
def filter_panel(key: str, field_count: int, label: str = "Filter") -> Generator[Any]:
    """Open the shared collapsed, borderless filter expander and yield its field grid (up to 3 columns)."""
    with st.expander(label, expanded=False, icon=":material/filter_list:", type="compact", key=key):
        yield st.grid(max(1, min(field_count, 3)), min_column_width=240)


def _reset_sort_direction(key: str, shareable: bool) -> None:
    if shareable:
        st.query_params.pop("order", None)
    else:
        st.session_state.pop(f"{key}_desc", None)


def _flip_sort_direction(key: str, default: bool, descending: bool, shareable: bool) -> None:
    if not shareable:
        st.session_state[f"{key}_desc"] = not descending
    # Buttons cannot bind to the URL, so mirror the direction manually; omit it when it is the default.
    elif descending != default:
        st.query_params.pop("order", None)
    else:
        st.query_params["order"] = "asc" if descending else "desc"


def render_sort[K: str](
    options: dict[K, tuple[str, bool]],
    *,
    key: str = "sort",
    shareable: bool = False,
    label_visibility: Literal["visible", "collapsed"] = "visible",
) -> tuple[K, bool]:
    """Render the shared "Sortieren nach" select with a borderless direction toggle.

    ``options`` maps a sort value to its label and default direction (True = descending).
    """
    with st.container(horizontal=True, vertical_alignment="bottom", gap="xsmall", width="content"):
        sort = st.selectbox(
            "Sortieren nach",
            list(options),
            key=key,
            bind="query-params" if shareable else None,
            format_func=lambda value: options[value][0],
            on_change=_reset_sort_direction,
            args=(key, shareable),
            width=220,
            label_visibility=label_visibility,
        )
        default = options[sort][1]
        if shareable:
            order = st.query_params.get("order")
            descending = default if order not in {"asc", "desc"} else order == "desc"
        else:
            descending = st.session_state.get(f"{key}_desc", default)
        st.button(
            "",
            key=f"{key}_direction",
            type="tertiary",
            icon=":material/arrow_downward:" if descending else ":material/arrow_upward:",
            help="Absteigend sortiert" if descending else "Aufsteigend sortiert",
            on_click=_flip_sort_direction,
            args=(key, default, descending, shareable),
        )
    return sort, descending


def _filter_value(value: object, defaults: dict[str, Any]) -> str:
    if isinstance(value, bool):
        return _("Yes") if value else _("No")
    if isinstance(value, (list, tuple)):
        if len(defaults) == 2 and all(default is None for default in defaults.values()):
            low, high = value
            if low is not None and high is not None:
                return f"{low} - {high}"
            return f">= {low}" if low is not None else f"<= {high}"
        return ", ".join(item.strftime("%d.%m.%Y") if isinstance(item, dt.date) else str(item) for item in value)
    return str(value)


def render_active_filters(
    values: dict[str, Any],
    resets: dict[str, dict[str, Any]],
    *,
    key: str,
    count: str,
) -> None:
    """Keep the result count and removable filter chips beside the results, outside the panel."""
    with st.container(key=f"{key}__results", horizontal=True, vertical_alignment="center", gap="xsmall"):
        st.caption(count)
        for label, value in values.items():
            st.button(
                f"{label}: {_filter_value(value, resets[label])}",
                key=f"{key}__remove_{label}",
                icon=":material/close:",
                icon_position="right",
                help=f"{_('Reset filters')}: {label}",
                on_click=reset_filters,
                args=(resets[label],),
            )
        st.button(
            _("Reset filters"),
            key=f"{key}__reset",
            disabled=not values,
            type="tertiary",
            icon=":material/clear:",
            on_click=reset_filters,
            args=({name: default for defaults in resets.values() for name, default in defaults.items()},),
        )


def render_filter_section(
    model_cls: type[SQLModel],
    fields: list[_FieldUI],
    *,
    key: str,
    label: str = "Filter",
    shareable: bool = False,
) -> tuple[list[SqlFilter], dict[str, Any], dict[str, dict[str, Any]]]:
    """Render a collapsed expander with one filter per field.

    Return SQL WHERE clauses, active values for pagination, and per-filter reset defaults.
    Callers render the active values beside the result count with ``render_active_filters``.
    """
    prefix = f"filter_{key}"
    clauses: list[SqlFilter] = []
    values: dict[str, Any] = {}
    resets: dict[str, dict[str, Any]] = {}
    with filter_panel(f"{prefix}__section", len(fields), label) as grid:
        for field in fields:
            field_key = f"{prefix}_{field.name}"
            if shareable:
                field_key = "year" if field.kind in {"domain_date", "datetime"} else field.name
            with grid.cell():
                field_clauses, value = (
                    _render_facet_filter(field, field_key, "query-params" if shareable else None)
                    if field.kind == "facet" and model_cls is Production
                    else _render_field_filter(model_cls, field, field_key, shareable=shareable)
                )
            clauses.extend(field_clauses)
            if value is not None:
                values[field.label] = value
                if isinstance(value, list) and field.kind in {"domain_date", "datetime", "int", "float", "cast_range"}:
                    resets[field.label] = {f"{field_key}_from": None, f"{field_key}_to": None}
                else:
                    resets[field.label] = {
                        field_key: [] if isinstance(value, list) else "" if isinstance(value, str) else None
                    }
        if any(field.kind == "cast_range" for field in fields):
            st.caption(
                "Besetzung: zeigt überlappende Rollenbereiche. Stücke ohne Besetzungsangabe bleiben ausgeblendet."
            )
        if shareable and model_cls is Production:
            exclude_planned = st.toggle(
                "Geplante Premieren ausblenden",
                value=True,
                key="exclude_planned",
                bind="query-params",
                help="Blendet Premieren nach dem heutigen Tag aus. Produktionen ohne Datum bleiben sichtbar.",
            )
            if exclude_planned:
                today = dt.datetime.now(ZoneInfo("Europe/Berlin")).date()
                end_of_today = dt.datetime.combine(today, dt.time.max)
                clauses.append(or_(col(Production.premiere).is_(None), col(Production.premiere) <= end_of_today))
            else:
                values["Geplante Premieren ausblenden"] = False
                resets["Geplante Premieren ausblenden"] = {"exclude_planned": True}
    return clauses, values, resets
