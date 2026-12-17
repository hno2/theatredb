import datetime as dt
import json
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, cast, get_args, get_origin
from uuid import UUID

import pandas as pd
import streamlit as st
from pydantic import ValidationError
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import InstrumentedAttribute
from sqlmodel import SQLModel, col, func, select
from streamlit import session_state

from backend.config import ENTITY_LABELS, FORM_FIELD_KINDS, canonical_role
from backend.data_quality import QUALITY_FIELDS
from backend.date_precision import DatePrecision, iso_date, parse_date
from backend.entity_management import (
    count_entities,
    create_entity,
    delete_entity,
    entities_by_ids,
    entity_page,
    linked_sources,
    list_entities,
    list_entities_where,
    update_entities,
    update_entity,
)
from backend.models import (
    Organization,
    OrganizationName,
    Person,
    Production,
    Source,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
    Venue,
)
from backend.reconciliation import count_people_for_merge, search_people_for_merge, stable_digest
from backend.search_normalization import configure_search, manual_search
from backend.user_management import get_session
from frontend.auth import principal
from frontend.management.filters import SqlFilter, render_active_filters, render_filter_section
from frontend.management.language_detection import suggestions
from frontend.management.merge import render_merge_action
from frontend.views.organization import web_url

FormValue = str | int | float | bool | dt.date | dt.datetime | list[str] | dict | None
ProductionChoice = tuple[str, str | None, dt.datetime | None]


@st.cache_data(ttl=300, max_entries=128, show_spinner="Produktionen werden geladen …")
def _production_choices(query: str = "", *, ids: tuple[str, ...] = ()) -> dict[str, ProductionChoice]:
    if not ids and len(query.strip()) < 2:
        return {}
    stmt = select(Production.id, Production.name, Organization.name, Production.premiere).outerjoin(
        Organization, col(Organization.id) == col(Production.organization_id)
    )
    if ids:
        stmt = stmt.where(col(Production.id).in_([UUID(value) for value in ids]))
    else:
        match, rank = manual_search(Production, col(Production.name), query.strip())
        stmt = stmt.where(match).order_by(rank).limit(50)
    stmt = stmt.order_by(col(Production.premiere).desc().nulls_last(), col(Production.name), col(Production.id))
    with get_session() as session:
        configure_search(session, query)
        return {
            str(identifier): (name, theatre, premiere) for identifier, name, theatre, premiere in session.exec(stmt)
        }


@st.cache_data(ttl=300, max_entries=128, show_spinner="Auswahl wird geladen …")
def _fk_entities[T: SQLModel](model_cls: type[T], display: str, query: str = "", ids: tuple[str, ...] = ()) -> list[T]:
    """Load bounded FK search results plus explicitly selected rows."""
    column = getattr(model_cls, display)
    primary_key = sa_inspect(model_cls).primary_key[0]
    query = query.strip()
    if not ids and len(query) < 2:
        return []

    entities: dict[str, T] = {}
    with get_session() as session:
        if len(query) >= 2:
            match, rank = manual_search(
                model_cls,
                column,
                query,
                aliases=col(TextTitle.title)
                if model_cls is Text
                else col(OrganizationName.name)
                if model_cls is Organization
                else None,
                alias_id=col(TextTitle.text_id)
                if model_cls is Text
                else col(OrganizationName.organization_id)
                if model_cls is Organization
                else None,
            )
            configure_search(session, query)
            stmt = select(model_cls).where(match).order_by(rank, column, primary_key)
            entities.update({_id_of(entity): entity for entity in session.exec(stmt.limit(50))})
        if ids:
            stmt = select(model_cls).where(primary_key.in_([UUID(value) for value in ids]))
            entities.update({_id_of(entity): entity for entity in session.exec(stmt)})
    return list(entities.values())


def _clear_choice_caches() -> None:
    _production_choices.clear()
    _fk_entities.clear()


@dataclass(slots=True)
class _FieldUI:
    """Data class for field UI representation."""

    name: str
    label: str
    kind: str
    optional: bool
    options: list[str] | None = None
    option_labels: dict[str, str] | None = None
    fk_model: type[SQLModel] | None = None
    fk_display: str = "name"
    new_payload_field: str = "name"
    related_people_role: str | None = None
    related_people_label: str = "People"
    fk_labels: Callable[[list], dict[str, str]] | None = None
    advanced: bool = False


@dataclass
class _FormErrors:
    fields: dict[str, str]
    global_error: str | None

    @classmethod
    def load(cls, form_key: str) -> _FormErrors:
        return cls(
            fields=session_state.get(f"_errors_{form_key}", {}),
            global_error=session_state.get(f"_errors_global_{form_key}"),
        )

    def save(self, form_key: str) -> None:
        session_state[f"_errors_{form_key}"] = self.fields
        session_state[f"_errors_global_{form_key}"] = self.global_error

    def clear(self, form_key: str) -> None:
        session_state.pop(f"_errors_{form_key}", None)
        session_state.pop(f"_errors_global_{form_key}", None)


def _id_of(entity: SQLModel) -> str:
    return str(entity.model_dump(mode="python")["id"])


def _field_error(errors: dict[str, str], field_name: str) -> str | None:
    return errors.get(field_name)


def _extract_validation_errors(exc: Exception) -> tuple[dict[str, str], str | None]:
    if isinstance(exc, ValidationError):
        field_errors: dict[str, str] = {}
        for err in exc.errors():
            loc = err.get("loc") or []
            field = str(loc[0]) if loc else ""
            msg = err.get("msg", "Invalid value")
            if field:
                field_errors[field] = msg
        return field_errors, None if field_errors else str(exc)
    return {}, str(exc)


def _clear_form_widget_state(form_key: str, fields: list[_FieldUI]) -> None:
    for field in fields:
        session_state.pop(f"{form_key}_field_{field.name}", None)
        session_state.pop(f"{form_key}_fk_pick_{field.name}", None)
        session_state.pop(f"{form_key}_fk_people_{field.name}", None)


def _order_expr(model_cls: type[SQLModel], field_name: str) -> InstrumentedAttribute | None:
    return getattr(model_cls, field_name) if hasattr(model_cls, field_name) else None


def _actor_id() -> str | None:
    """Internal user ID of the signed-in editor for auditing."""
    editor = principal()
    return str(editor.id) if editor else None


def _unwrap_optional(annotation: object) -> tuple[object, bool]:
    """Unwrap Optional type annotations to get the base type and whether it's optional."""
    args = get_args(annotation)
    non_none = [a for a in args if a is not type(None)]
    return (non_none[0], True) if len(non_none) == 1 < len(args) else (annotation, False)


def _guess_kind(t: object) -> str:
    if get_origin(t) is list and get_args(t) == (str,):
        return "list_text"
    if get_origin(t) is dict:
        return "json"
    return FORM_FIELD_KINDS.get(t, "text")


def _build_fields(model_cls: type[SQLModel], *, field_overrides: dict | None = None) -> list[_FieldUI]:
    """Build field UI representations from a SQLModel class.

    Args:
        model_cls: The SQLModel class to build fields for.
        field_overrides: Optional dict of field overrides, keyed by field name. Each override can specify:
            - kind: Optional explicit kind (e.g. "multiselect", "datetime", "list_text", etc.)
            - label: Optional explicit label for the field
            - options: For select fields, the list of options to choose from
            - exclude: If true, the field will be excluded from the UI
    Returns:
        A list of _FieldUI instances representing the fields to render in the UI.
    """
    field_overrides = field_overrides or {}
    fields = []
    for name, field in model_cls.model_fields.items():
        if name in QUALITY_FIELDS:
            continue
        date_fields = getattr(model_cls, "date_fields", ())
        if name.endswith("_precision") and name.removesuffix("_precision") in date_fields:
            continue
        ov: dict = field_overrides.get(name, {})
        if ov.get("exclude"):
            continue
        base_type, optional = _unwrap_optional(field.annotation)
        kind = str(ov.get("kind") or ("domain_date" if name in date_fields else _guess_kind(base_type)))
        if kind == "uuid" and name == "id":
            continue
        fields.append(
            _FieldUI(
                name=name,
                label=str(ov.get("label", name.replace("_", " ").title())),
                kind=kind,
                optional=optional,
                advanced=bool(ov.get("advanced")),
                options=list(ov["options"]) if ov.get("options") is not None else None,
                option_labels=ov.get("option_labels"),
                fk_model=ov.get("fk_model"),
                fk_display=str(ov.get("fk_display", "name")),
                new_payload_field=str(ov.get("new_payload_field", "name")),
                related_people_role=ov.get("related_people_role"),
                related_people_label=str(ov.get("related_people_label", "People")),
                fk_labels=ov.get("fk_labels"),
            )
        )
    return sorted(fields, key=lambda field: field_overrides.get(field.name, {}).get("order", len(fields)))


def _render_fk_select(field: _FieldUI, d: FormValue, *, form_key: str, accept_new: bool = True) -> FormValue:
    if field.fk_model is None:
        v = st.text_input(field.label, value="" if d is None else str(d))
        return v.strip() or None
    query = st.session_state.get(f"{form_key}_fk_search_{field.name}", "").strip()
    if field.fk_model is Production:
        choices = _production_choices(query) if len(query) >= 2 else {}
        if d:
            choices.update(_production_choices(ids=(str(d),)))
        labels = {
            identifier: f"{name} · {theatre or 'Theater unbekannt'} · "
            f"{premiere.year if premiere else 'Jahr unbekannt'} [{identifier[:8]}]"
            for identifier, (name, theatre, premiere) in choices.items()
        }
    else:
        entities = _fk_entities(
            field.fk_model,
            field.fk_display,
            query=query if len(query) >= 2 else "",
            ids=(str(d),) if d else (),
        )
        labels = (
            field.fk_labels(entities)
            if field.fk_labels
            else {_id_of(entity): str(getattr(entity, field.fk_display, "")) for entity in entities}
        )
    id_by_label = {label: identifier for identifier, label in labels.items()}
    options = list(id_by_label)
    default_choice: list[str] = []
    if d:
        d_str = str(d)
        for lbl, oid in id_by_label.items():
            if oid == d_str:
                default_choice = [lbl]
                break

    choice = st.multiselect(
        field.label,
        options=options,
        default=default_choice,
        max_selections=1,
        accept_new_options=accept_new and field.fk_model is not Venue,
        key=f"{form_key}_fk_pick_{field.name}",
    )

    selected = choice[0].strip() if choice else ""
    if not selected:
        return None

    is_existing = selected in id_by_label
    people: list[str] = []
    if field.related_people_role and not is_existing:
        people_query = st.session_state.get(f"{form_key}_fk_people_search_{field.name}", "").strip()
        person_names = [
            str(person.model_dump(mode="python").get("name", ""))
            for person in _fk_entities(Person, "name", query=people_query if len(people_query) >= 2 else "")
        ]
        people_key = f"{form_key}_fk_people_{field.name}"
        person_names = list(dict.fromkeys([*person_names, *st.session_state.get(people_key, [])]))
        people = st.multiselect(
            f"↳ {field.related_people_label}",
            options=person_names,
            default=[],
            accept_new_options=True,
            key=people_key,
        )

    if not is_existing:
        return {
            "__new__": field.fk_model,
            "name": selected,
            "payload_field": field.new_payload_field,
            "people": people,
            "people_role": field.related_people_role,
        }
    result = id_by_label[selected]
    return result


def _field_key(form_key: str, name: str) -> str:
    return f"{form_key}_field_{name}"


def _show_error(err: str | None) -> None:
    if err:
        st.caption(f":red[{err}]")


def _render_bool(field: _FieldUI, d: bool | None, key: str) -> FormValue:
    return st.checkbox(field.label, value=bool(d), key=key)


def _render_numeric(field: _FieldUI, d: float | str | None, key: str) -> FormValue:
    if field.kind == "int" and isinstance(d, float):
        if math.isnan(d):
            d = None
        elif d.is_integer():
            d = int(d)
    raw = st.text_input(field.label, value="" if d is None else str(d), key=key).strip()
    if not raw:
        return None
    try:
        return (int if field.kind == "int" else float)(raw)
    except ValueError:
        return raw


def _render_datetime(field: _FieldUI, d: dt.datetime | dt.date | None) -> FormValue:
    if isinstance(d, dt.datetime):
        date = d.date()
    elif isinstance(d, dt.date):
        date = d
    else:
        date = None
    picked = st.date_input(field.label, value=date, format="DD.MM.YYYY", min_value=dt.date(100, 1, 1))
    return picked or None


def _domain_date_input(value: object, precision: object) -> str:
    if value is None or value is pd.NaT or (isinstance(value, float) and math.isnan(value)):
        return ""
    parsed, inferred = parse_date(value)
    return iso_date(parsed, DatePrecision(precision if isinstance(precision, str) else inferred))


def _render_multiselect(field: _FieldUI, d: list[str] | None, key: str, accept_new: bool = True) -> FormValue:
    defaults = d if isinstance(d, list) else []
    return st.multiselect(
        field.label,
        options=list(dict.fromkeys([*(field.options or []), *defaults])),
        default=None if key in session_state else defaults,
        key=key,
        accept_new_options=accept_new,
    )


def _render_list_text(field: _FieldUI, d: list[str] | None, key: str) -> FormValue:
    text = st.text_area(
        field.label,
        value="\n".join(d if isinstance(d, list) else []),
        key=key,
    )
    return [line.strip() for line in text.splitlines() if line.strip()]


def _render_json(field: _FieldUI, d: dict | None, key: str) -> FormValue:
    json_str = json.dumps(d if isinstance(d, dict) else {}, indent=2)
    text = st.text_area(
        field.label,
        value=json_str,
        key=key,
        height=150,
        help="Enter valid JSON",
    )
    if not text.strip():
        return None if field.optional else ({} if d is None else d)
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        st.error(f"Invalid JSON: {e}")
        return d


def _render_venues(field: _FieldUI, value: object, key: str) -> dict:
    venues = [value] if isinstance(value, dict) else value if isinstance(value, list) else []
    rows = [
        {"Name": name, "Plätze": "" if seats is None else str(seats)}
        for venue in venues
        for name, seats in venue.items()
    ]
    frame = pd.DataFrame(rows, columns=["Name", "Plätze"], dtype="string")
    st.caption(field.label)
    edited = (
        st.data_editor(
            frame,
            key=key,
            num_rows="dynamic",
            hide_index=True,
            column_config={
                "Name": st.column_config.TextColumn("Name"),
                "Plätze": st.column_config.TextColumn("Plätze"),
            },
            alt="Spielstätten und Platzzahlen bearbeiten",
        )
        .fillna("")
        .to_dict(orient="records")
    )
    return {"rows": edited}


def _resolve_form_values(fields: list[_FieldUI], values: dict[str, Any]) -> dict[str, Any]:
    for field in fields:
        if field.kind != "venues":
            continue
        venues: dict[str, int | None] = {}
        for row in values[field.name]["rows"]:
            name, seats = row["Name"].strip(), row["Plätze"].strip()
            if not name or name in venues:
                raise ValueError("Spielstätten benötigen eindeutige, nicht leere Namen.")
            if seats and (not seats.isdecimal() or int(seats) < 0):
                raise ValueError("Platzzahlen müssen nichtnegative ganze Zahlen sein.")
            venues[name] = int(seats) if seats else None
        values[field.name] = venues or None
    return values


def _render_text(field: _FieldUI, d: str | None, key: str) -> FormValue:
    if field.kind == "long_text":
        return st.text_area(field.label, value=d or "", key=key, height=240).strip() or None
    return st.text_input(field.label, value="" if d is None else d, key=key).strip() or None


def _render_choice(field: _FieldUI, d: str | None, key: str) -> FormValue:
    if field.kind == "free_choice":
        options = list(dict.fromkeys([*(field.options or []), *([d] if d else [])]))
        return st.selectbox(
            field.label, options, index=options.index(d) if d in options else None, key=key, accept_new_options=True
        )
    options = [None, *(field.options or [])]
    return st.selectbox(
        field.label,
        options,
        index=options.index(d) if d in options else 0,
        format_func=lambda v: "—" if v is None else (field.option_labels or {}).get(v, v),
        key=key,
    )


def _render_field(
    field: _FieldUI, defaults: dict[str, Any], *, form_key: str, errors: dict[str, str], accept_new_fk: bool = True
) -> FormValue:
    d = defaults.get(field.name)
    err = _field_error(errors, field.name)
    key = _field_key(form_key, field.name)

    match field.kind:
        case "bool":
            val = _render_bool(field, d, key)
        case "int" | "float":
            val = _render_numeric(field, d, key)
        case "datetime":
            val = _render_datetime(field, d)
        case "domain_date":
            initial = _domain_date_input(d, defaults.get(f"{field.name}_precision"))
            val = (
                st.text_input(
                    field.label,
                    value=initial,
                    key=key,
                    help="YYYY, YYYY-MM, YYYY-MM-DD, YYYY-MM-DDTHH or YYYY-MM-DDTHH:MM; hours default to :00",
                ).strip()
                or None
            )
        case "multiselect":
            val = _render_multiselect(field, d, key)
        case "list_text":
            val = _render_list_text(field, d, key)
        case "json" | "venues":
            val = _render_venues(field, d, key) if field.kind == "venues" else _render_json(field, d, key)
        case "free_choice" | "choice":
            val = _render_choice(field, d, key)
        case "fk_select":
            val = _render_fk_select(field, d, form_key=form_key, accept_new=accept_new_fk)
        case _:
            val = _render_text(field, d, key)

    _show_error(err)
    return val


def _link_people_to_text(entity: SQLModel, people: list[str], role: str, actor_id: str | None) -> None:
    """Create Person entities and TextContribution links."""
    text_id = _id_of(entity)
    for person_name in (p.strip() for p in people if p.strip()):
        existing = list_entities_where(Person, filter_field="name", filter_value=person_name, order_by=Person.name)
        if existing:
            person = existing[0]
            pdata = person.model_dump(mode="python")
            ptypes: list[str] = list(pdata.get("type") or [])
            if role not in ptypes:
                update_entity(Person, entity_id=str(pdata["id"]), payload={"type": [*ptypes, role]}, actor_id=actor_id)
        else:
            person = create_entity(
                Person,
                payload={"name": person_name, "type": [role]},
                actor_id=actor_id,
                get_if_exists={"name": person_name},
            )

        person_id = _id_of(person)
        already_linked = any(
            _id_of(c)
            and str(c.model_dump(mode="python").get("text_id")) == text_id
            and str(c.model_dump(mode="python").get("person_id")) == person_id
            and c.model_dump(mode="python").get("role") == role
            for c in list_entities(TextContribution, order_by="id")
        )
        if not already_linked:
            create_entity(
                TextContribution, payload={"text_id": text_id, "person_id": person_id, "role": role}, actor_id=actor_id
            )


def _resolve_new_entity(key: str, v: dict, actor_id: str | None) -> str | None:
    """Resolve a potentially new entity specified in the payload, creating it if necessary."""
    model_cls = v["__new__"]
    name = (v.get("name") or "").strip()
    if not name:
        return None
    payload_field = str(v.get("payload_field") or "name")
    entity = create_entity(
        model_cls, payload={payload_field: name}, actor_id=actor_id, get_if_exists={payload_field: name}
    )
    people = cast(list[str], v.get("people") or [])
    role = cast(str | None, v.get("people_role"))
    if people and role and model_cls.__name__ == "Text":
        _link_people_to_text(entity, people, role, actor_id)
    return _id_of(entity)


def _resolve_new_entities(vals: dict, actor_id: str | None) -> dict:
    """Resolve all potentially new entities in the given dict, creating them if necessary."""
    return {
        k: (_resolve_new_entity(k, v, actor_id) if isinstance(v, dict) and "__new__" in v else v)
        for k, v in vals.items()
    }


def _render_member_rows(
    members: list,
    fields: list[_FieldUI],
    fk_lookups: dict[str, dict[str, str]],
    child_model: type[SQLModel],
    child_name: str,
    actor: str | None,
) -> None:
    header_cols = st.columns([*[3] * len(fields), 1])
    for column, f in zip(header_cols[:-1], fields, strict=False):
        column.markdown(f"**{f.label}**")
    for member in members:
        m_dict = member.model_dump(mode="python")
        m_id = str(m_dict["id"])
        row_cols = st.columns([*[3] * len(fields), 1])
        for column, f in zip(row_cols[:-1], fields, strict=False):
            val = m_dict.get(f.name)
            if f.kind == "domain_date" and val is not None:
                val = _domain_date_input(val, m_dict.get(f"{f.name}_precision"))
            if f.kind == "fk_select" and f.name in fk_lookups:
                val = fk_lookups[f.name].get(str(val) if val is not None else "", str(val) or "—")
            column.write(str(val) if val is not None else "—")
        if row_cols[-1].button("✕", key=f"del_{child_name}_{m_id}", help="Remove"):
            delete_entity(child_model, entity_id=m_id, actor_id=actor)
            st.rerun()


def _rename_existing_fk_if_changed(
    field: _FieldUI,
    label: str,
    member: SQLModel | None,
    fk_lookup: dict[str, str],
    auto_cfg: dict | None,
    actor: str | None,
) -> str | None:
    if not auto_cfg or not auto_cfg.get("rename_existing") or field.fk_model is None or member is None:
        return None
    member_id = str(member.model_dump(mode="python").get(field.name))
    current_name = fk_lookup.get(member_id)
    if current_name is None:
        return None
    if label != current_name:
        payload_field = cast(str, auto_cfg.get("payload_field", "name"))
        update_entity(
            field.fk_model,
            entity_id=member_id,
            payload={payload_field: label},
            actor_id=actor,
        )
    return member_id


def _render_inline_relation_table_editor(  # ruff: ignore[complex-structure]
    *,
    parent_id: str,
    relation: dict,
    child_model: type[SQLModel],
    child_name: str,
    relation_key: str,
    fk_field: str,
    fields: list[_FieldUI],
    fk_lookups: dict[str, dict[str, str]],
    members: list,
    actor: str | None,
) -> None:
    """Render editable table for child relation and persist full table on save."""
    production_context: dict[str, ProductionChoice] = {}
    if relation.get("production_context"):
        ids = tuple(sorted({str(member.production_id) for member in members}))
        production_context = _production_choices(ids=ids) if ids else {}
        members = sorted(
            members,
            key=lambda member: (
                production_context.get(str(member.production_id), ("", None, None))[2] or dt.datetime.min
            ),
            reverse=True,
        )
    rows: list[dict] = []
    for member in members:
        m_dict = member.model_dump(mode="python")
        entry: dict[str, Any] = {"__id": str(m_dict["id"])}
        for f in fields:
            val = m_dict.get(f.name)
            if f.kind == "domain_date" and val is not None:
                val = _domain_date_input(val, m_dict.get(f"{f.name}_precision"))
            if f.kind == "fk_select" and f.name in fk_lookups:
                val = fk_lookups[f.name].get(str(val) if val is not None else "", "")
            if f.kind == "select" and f.option_labels and isinstance(val, str):
                val = f.option_labels.get(val, val)
            entry[f.name] = val
        if relation.get("production_context"):
            _, theatre, premiere = production_context.get(str(m_dict["production_id"]), ("", None, None))
            entry["theatre"] = theatre
            entry["year"] = premiere.year if premiere else None
        rows.append(entry)
    if sort_by := relation.get("sort_by"):
        rows.sort(key=lambda row: str(row.get(sort_by) or "").casefold())
    if not rows and not relation.get("sortable"):
        rows.append({"__id": "", **{f.name: None for f in fields}})

    column_config: dict = {
        "__id": None,
    }
    for f in fields:
        if f.kind == "fk_select" and not relation.get("fk_autocreate", {}).get(f.name):
            column_config[f.name] = st.column_config.SelectboxColumn(
                f.label, options=sorted(set(fk_lookups.get(f.name, {}).values())), required=True
            )
        elif f.kind == "select" and f.options:
            labels = f.option_labels or {}
            options = [labels.get(value, value) for value in f.options]
            options += [str(row[f.name]) for row in rows if row[f.name] and row[f.name] not in options]
            column_config[f.name] = st.column_config.SelectboxColumn(f.label, options=list(dict.fromkeys(options)))
        elif f.kind in {"int", "float"}:
            column_config[f.name] = st.column_config.NumberColumn(f.label)
        else:
            column_config[f.name] = st.column_config.TextColumn(f.label)

    df = pd.DataFrame(rows, columns=["__id", *(f.name for f in fields)])
    if relation.get("production_context"):
        df["theatre"] = [row["theatre"] for row in rows]
        df["year"] = pd.array([row["year"] for row in rows], dtype="Int64")
        column_config.update(
            theatre=st.column_config.TextColumn("Theatre", disabled=True),
            year=st.column_config.NumberColumn("Production year", format="%d", disabled=True),
        )
    editor_key = f"table_editor_{relation_key}_{parent_id}"
    revision_key = f"{editor_key}_revision"
    merge = cast(dict | None, relation.get("merge"))
    epoch = st.session_state.get(f"table_epoch_{merge['kind']}", 0) if merge else 0
    open_link = cast(dict | None, relation.get("open"))
    selectable = bool(merge or open_link)
    if selectable:
        # Built-in row ticks never reach Python before trash is pressed, so selectable tables
        # use one rerunning checkbox column instead (num_rows="fixed" hides the built-in ones).
        df.insert(0, "Auswahl", False)
        column_config["Auswahl"] = st.column_config.CheckboxColumn("Auswahl", width="small")
    edited = st.data_editor(
        df,
        num_rows="fixed" if selectable else "delete" if relation.get("sortable") else "dynamic",
        hide_index=True,
        key=f"{editor_key}_{st.session_state.get(revision_key, 0)}_{epoch}",
        column_config=column_config,
        disabled=["__id"],
        alt=f"{relation.get('title', child_name)} for the selected record",
    )
    save_key = f"save_{relation_key}_{parent_id}"
    st.html(f"<style>.st-key-{save_key} button {{background-color: #2e7d32; border-color: #2e7d32;}}</style>")
    with st.container(horizontal=True):
        save = st.button(
            f"Save {relation.get('title', child_name)}", key=save_key, type="primary", icon=":material/save:"
        )
        selected = [row_id for row_id in edited.loc[edited["Auswahl"], "__id"] if row_id] if selectable else []
        members_by_id = {_id_of(m): m for m in members}
        if open_link:
            targets = [str(getattr(members_by_id[row_id], open_link["field"])) for row_id in selected]
            if st.button(
                open_link["label"],
                key=f"open_{relation_key}_{parent_id}",
                icon=":material/open_in_new:",
                disabled=len(targets) != 1,
                help="Genau eine Zeile ankreuzen, um sie auf ihrer Verwaltungsseite zu öffnen.",
            ):
                st.switch_page(open_link["page"], query_params={open_link["field"].removesuffix("_id"): targets})
        if merge:
            ids = dict.fromkeys(str(getattr(members_by_id[row_id], merge["field"])) for row_id in selected)
            render_merge_action(merge["kind"], [{"id": value} for value in ids], actor, confirm=True)
        if selectable and st.button(
            "Entfernen",
            key=f"remove_{relation_key}_{parent_id}",
            icon=":material/delete:",
            disabled=not selected,
            help="Ausgewählte Verknüpfungen löschen; die verknüpften Datensätze bleiben erhalten.",
        ):
            for row_id in selected:
                delete_entity(child_model, entity_id=row_id, actor_id=actor)
            st.session_state["_flash"] = f"{len(selected)} Verknüpfung(en) entfernt."
            st.session_state[revision_key] = st.session_state.get(revision_key, 0) + 1
            _clear_choice_caches()
            st.rerun()
    if selectable:
        st.caption(
            "Zeilen ankreuzen: "
            + ("Öffnen zeigt den Datensatz, " if open_link else "")
            + ("Zusammenführen führt die Texte zusammen, " if merge else "")
            + "Entfernen löscht nur die Verknüpfungen."
        )

    if save:
        for f in fields:
            if (
                relation.get("sortable")
                and f.kind == "fk_select"
                and not relation.get("fk_autocreate", {}).get(f.name)
                and any(row.get(f.name) not in fk_lookups.get(f.name, {}).values() for _, row in edited.iterrows())
            ):
                st.error(f"{f.label}: Bitte einen gültigen Eintrag wählen.")
                return
            if f.kind == "select" and f.options:
                allowed = {((f.option_labels or {}).get(value, value)) for value in f.options}
                if any(
                    row.get(f.name) not in allowed
                    for _, row in edited.iterrows()
                    if any(row.get(other.name) not in (None, "", []) for other in fields)
                ):
                    st.error(f"{f.label}: Bitte eine gültige Rolle wählen.")
                    return
        existing_by_id = {_id_of(m): m for m in members}
        keep_ids: set[str] = set()
        fk_autocreate = cast(dict, relation.get("fk_autocreate", {}))

        for _, row in edited.iterrows():
            payload: dict = {}
            row_id = "" if row.get("__id") is None else str(row.get("__id")).strip()
            existing_member = existing_by_id.get(row_id)
            for f in fields:
                raw = row.get(f.name)
                if f.kind == "fk_select":
                    label = "" if raw is None else str(raw).strip()
                    if not label:
                        payload[f.name] = None
                    else:
                        if existing_member is not None:
                            existing_fk = str(getattr(existing_member, f.name))
                            if label == fk_lookups.get(f.name, {}).get(existing_fk):
                                payload[f.name] = existing_fk
                                continue
                        auto_cfg = cast(dict | None, fk_autocreate.get(f.name))
                        renamed_id = _rename_existing_fk_if_changed(
                            f,
                            label,
                            existing_member,
                            fk_lookups.get(f.name, {}),
                            auto_cfg,
                            actor,
                        )
                        if renamed_id is not None:
                            payload[f.name] = renamed_id
                            continue

                        reverse_lookup = {v: k for k, v in fk_lookups.get(f.name, {}).items()}
                        if label in reverse_lookup:
                            payload[f.name] = reverse_lookup[label]
                        else:
                            if auto_cfg and f.fk_model is not None:
                                payload_field = cast(str, auto_cfg.get("payload_field", "name"))
                                new_payload: dict[str, object] = {payload_field: label}
                                infer_type_from = cast(str | None, auto_cfg.get("infer_type_from"))
                                if infer_type_from:
                                    inferred = row.get(infer_type_from)
                                    if inferred is not None and str(inferred).strip():
                                        new_payload["type"] = [str(inferred).strip()]
                                created = create_entity(
                                    f.fk_model,
                                    payload=new_payload,
                                    actor_id=actor,
                                    get_if_exists={payload_field: label},
                                )
                                created_id = _id_of(created)
                                payload[f.name] = created_id
                                fk_lookups.setdefault(f.name, {})[created_id] = label
                            else:
                                payload[f.name] = None
                elif f.kind == "int":
                    payload[f.name] = int(raw) if raw not in (None, "") else None
                elif f.kind == "float":
                    payload[f.name] = float(raw) if raw not in (None, "") else None
                elif f.kind == "select" and f.option_labels:
                    payload[f.name] = next((key for key, label in f.option_labels.items() if label == raw), raw)
                else:
                    payload[f.name] = raw

            if all(v in (None, "", []) for v in payload.values()):
                continue

            payload[fk_field] = parent_id
            if row_id and row_id in existing_by_id:
                update_entity(
                    child_model,
                    entity_id=row_id,
                    payload=payload,
                    actor_id=actor,
                )
                keep_ids.add(row_id)
            else:
                created_member = create_entity(
                    child_model,
                    payload=payload,
                    actor_id=actor,
                )
                keep_ids.add(_id_of(created_member))

        for existing_id in existing_by_id:
            if existing_id not in keep_ids:
                delete_entity(
                    child_model,
                    entity_id=existing_id,
                    actor_id=actor,
                )

        st.session_state["_flash"] = f"{relation.get('title', child_name)} saved."
        st.session_state[revision_key] = st.session_state.get(revision_key, 0) + 1
        _clear_choice_caches()
        st.rerun()


def _render_inline_relations(  # ruff: ignore[complex-structure]
    parent_id: str,
    relations: list[dict],
    actor: str | None,
) -> None:
    """Render inline child-relation tables (e.g. cast/crew for a production)."""
    for relation in relations:
        child_model: type[SQLModel] = relation["model"]
        fk_field: str = relation["fk_field"]
        title: str = relation.get("title", child_model.__name__)
        child_name = child_model.__name__
        order_by: str = relation.get("order_by", "id")

        # build fields: exclude id (done in _build_fields) + fk_field
        merged_overrides = {fk_field: {"exclude": True}, **relation.get("field_overrides", {})}
        fields = _build_fields(child_model, field_overrides=merged_overrides)

        members = list_entities_where(
            child_model, filter_field=fk_field, filter_value=UUID(parent_id), order_by=order_by
        )
        # build FK display lookup dicts
        fk_lookups: dict[str, dict[str, str]] = {}
        for f in fields:
            if f.kind == "fk_select" and f.fk_model is not None:
                if f.fk_model is Production:
                    ids = tuple(sorted({str(getattr(member, f.name)) for member in members}))
                    fk_lookups[f.name] = {
                        identifier: info[0]
                        for identifier, info in (_production_choices(ids=ids) if ids else {}).items()
                    }
                else:
                    ids = tuple(sorted({str(getattr(member, f.name)) for member in members if getattr(member, f.name)}))
                    entities = _fk_entities(f.fk_model, f.fk_display, ids=ids) if ids else []
                    fk_lookups[f.name] = (
                        f.fk_labels(entities)
                        if f.fk_labels
                        else {_id_of(entity): str(getattr(entity, f.fk_display, "")) for entity in entities}
                    )

        st.subheader(f":material/group: {title}")
        if caption := relation.get("caption"):
            st.caption(caption)

        if relation.get("editable_table", False):
            relation_key = f"{child_name}_{fk_field}"
            try:
                _render_inline_relation_table_editor(
                    parent_id=parent_id,
                    relation=relation,
                    child_model=child_model,
                    child_name=child_name,
                    relation_key=relation_key,
                    fk_field=fk_field,
                    fields=fields,
                    fk_lookups=fk_lookups,
                    members=members,
                    actor=actor,
                )
            except (ValueError, TypeError, SQLAlchemyError) as exc:
                st.error(f"{title} konnte nicht gespeichert werden: {exc}")
            if not relation.get("sortable"):
                continue

        elif members:
            _render_member_rows(members, fields, fk_lookups, child_model, child_name, actor)
        else:
            st.caption("None yet.")

        add_form_key = f"add_{child_name}_{parent_id}"
        add_errors = _FormErrors.load(add_form_key)
        _render_fk_search_fields(fields, add_form_key)
        with st.form(add_form_key, clear_on_submit=False):
            new_vals = {f.name: _render_field(f, {}, form_key=add_form_key, errors=add_errors.fields) for f in fields}
            if add_errors.global_error:
                st.error(add_errors.global_error)
            if st.form_submit_button(f"Add to {title}", icon=":material/add_circle:", width="content"):
                try:
                    new_vals[fk_field] = parent_id
                    resolved = _resolve_new_entities(new_vals, actor)
                    create_entity(child_model, payload=resolved, actor_id=actor)
                except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
                    _FormErrors(*_extract_validation_errors(exc)).save(add_form_key)
                else:
                    add_errors.clear(add_form_key)
                    _clear_form_widget_state(add_form_key, fields)
                    _clear_choice_caches()
                st.rerun()


def _tab_name(label: str) -> str:
    return label.split(" :grey-badge[", maxsplit=1)[0]


def _sync_tab_url(key: str, default: str = "Edit") -> None:
    # bind="query-params" would put the badge count into the URL, so sync the bare tab name.
    name = _tab_name(st.session_state[key])
    if name == default:
        st.query_params.pop("tab", None)
    else:
        st.query_params["tab"] = name


def _render_extra_tabs(
    tabs: list, specs: list[tuple[str, Callable[[dict], None], Callable[[UUID], int] | None]], row: dict
) -> None:
    for tab, (_, callback, _) in zip(tabs, specs, strict=True):
        if tab.open:
            with tab:
                callback(row)


def _relation_counts(parent_id: UUID, relations: list[dict]) -> list[int]:
    if not relations:
        return []
    counts = [
        select(func.count())
        .select_from(relation["model"])
        .where(getattr(relation["model"], relation["fk_field"]) == parent_id)
        .scalar_subquery()
        for relation in relations
    ]
    with get_session() as session:
        result = session.exec(select(*counts)).one()
    return [result] if len(relations) == 1 else list(cast(tuple[int, ...], result))


def _render_selected_tabs(
    model_cls: type[SQLModel],
    fields: list[_FieldUI],
    row: dict,
    actor: str | None,
    relations: list[dict],
    selected_callback: Callable[[dict], None] | None,
    edit_tab_label: str,
    leading_tabs: list[tuple[str, Callable[[dict], None], Callable[[UUID], int] | None]],
    trailing_tabs: list[tuple[str, Callable[[dict], None], Callable[[UUID], int] | None]],
) -> None:
    parent_id = str(row["id"])
    labels = [edit_tab_label]
    for label, _, counter in leading_tabs:
        labels.append(f"{label} :grey-badge[{counter(UUID(parent_id))}]" if counter else label)
    relation_counts = _relation_counts(UUID(parent_id), relations)
    for relation, count in zip(relations, relation_counts, strict=True):
        labels.append(f"{relation['title']} :grey-badge[{count}]")
    for label, _, counter in trailing_tabs:
        labels.append(f"{label} :grey-badge[{counter(UUID(parent_id))}]" if counter else label)
    key = f"detail_tabs_{model_cls.__name__}_{parent_id}"
    active = st.query_params.get("tab") or _tab_name(st.session_state.get(key, edit_tab_label))
    st.session_state[key] = next((label for label in labels if _tab_name(label) == active), labels[0])
    tabs = st.tabs(labels, key=key, on_change=_sync_tab_url, args=(key, edit_tab_label))
    if tabs[0].open:
        with tabs[0]:
            _render_edit_form(model_cls, fields, row, actor)
            if selected_callback:
                selected_callback(row)
            _render_sources_for_selected(model_cls, row)
    offset = 1
    _render_extra_tabs(list(tabs[offset : offset + len(leading_tabs)]), leading_tabs, row)
    offset += len(leading_tabs)
    for tab, relation in zip(tabs[offset : offset + len(relations)], relations, strict=True):
        if tab.open:
            with tab:
                _render_inline_relations(parent_id, [relation], actor)
    offset += len(relations)
    _render_extra_tabs(list(tabs[offset:]), trailing_tabs, row)


def _entity_to_row(e: SQLModel) -> dict:
    row = e.model_dump(mode="json")
    if "id" in row:
        row["id"] = str(row["id"])
    return row


PAGE_SIZE = 50


def _load_df(
    model_cls: type[SQLModel], search: str, page: int, filters: list[SqlFilter] | None = None
) -> tuple[pd.DataFrame, int]:
    offset = (page - 1) * PAGE_SIZE
    filters = filters or []
    kind = model_cls.__name__.lower()
    if model_cls is Person:
        matches = count_people_for_merge(search, filters)
        rows = search_people_for_merge(search, limit=PAGE_SIZE, offset=offset, filters=filters)
    else:
        entities, matches = entity_page(model_cls, search, limit=PAGE_SIZE, offset=offset, filters=filters)
        rows = [_entity_to_row(e) for e in entities]
    if st.session_state.get(f"table_selection_epoch_{kind}") == st.session_state.get(f"table_epoch_{kind}", 0):
        missing = set(st.session_state.get(f"table_selected_{kind}", [])) - {row["id"] for row in rows}
        if missing:
            ids = {UUID(value) for value in missing}
            extra = (
                search_people_for_merge("", limit=None, filters=[col(Person.id).in_(ids)])
                if model_cls is Person
                else [_entity_to_row(e) for e in entities_by_ids(model_cls, ids)]
            )
            if missing - {row["id"] for row in extra}:
                st.warning("Einige ausgewählte Einträge existieren nicht mehr und wurden abgewählt.")
            rows = extra + rows
            if extra:
                st.caption("Ausgewählte Einträge außerhalb der aktuellen Trefferseite werden zusätzlich angezeigt.")
    if model_cls is Person:
        for row in rows:
            row["Produktionen · Theater"] = "; ".join(row.pop("productions"))
    df = pd.DataFrame(rows)
    if not df.empty and "id" in df.columns:
        df = df.set_index("id", drop=False)
    return df, matches


def _page_authors(df: pd.DataFrame) -> list[list[str]]:
    ids = [UUID(value) for value in df["id"]]
    with get_session() as session:
        credits = session.exec(
            select(TextContribution.text_id, TextContribution.role, Person.name)
            .join(Person, col(Person.id) == col(TextContribution.person_id))
            .where(col(TextContribution.text_id).in_(ids))
        ).all()
    authors: dict[UUID, list[str]] = {}
    for text_id, role, name in credits:
        if canonical_role(role) == "author":
            authors.setdefault(text_id, []).append(name)
    return [sorted(authors.get(text_id, []), key=str.casefold) for text_id in ids]


def _page_linked_texts(df: pd.DataFrame) -> list[list[str]]:
    ids = {UUID(value) for value in df["id"]}
    with get_session() as session:
        edges = session.exec(
            select(TextLineage.source_text_id, TextLineage.derived_text_id).where(
                or_(col(TextLineage.source_text_id).in_(ids), col(TextLineage.derived_text_id).in_(ids))
            )
        ).all()
    linked_ids: dict[UUID, set[UUID]] = {text_id: set() for text_id in ids}
    for source_id, derived_id in edges:
        if source_id in ids:
            linked_ids[source_id].add(derived_id)
        if derived_id in ids:
            linked_ids[derived_id].add(source_id)
    linked = entities_by_ids(Text, set().union(*linked_ids.values()))
    titles = {_id_of(text): text.title for text in linked}
    return [
        sorted(
            (titles[str(text_id)] for text_id in linked_ids[UUID(value)] if str(text_id) in titles),
            key=str.casefold,
        )
        for value in df["id"]
    ]


INLINE_FIELDS = {
    "person": ("born", "died", "nationality"),
    "text": ("published", "languages"),
    "organization": ("address_locality", "region"),
}


def _autosave_table(model_cls: type[SQLModel], original: pd.DataFrame, key: str, kind: str, actor: str | None) -> bool:
    edits = st.session_state[key].get("edited_rows", {})
    errors = []
    saved = False
    attempted = False
    for index, changes in edits.items():
        entity_id = str(original.index[index])
        payload = {
            field: (
                [language.strip() for language in str(value or "").split(",") if language.strip()]
                if field == "languages"
                else value
                if value not in ("", None)
                else None
            )
            for field, value in changes.items()
            if field in INLINE_FIELDS[kind] and value != original.iloc[index][field]
        }
        if not payload:
            continue
        attempted = True
        try:
            update_entity(model_cls, entity_id=entity_id, payload=payload, actor_id=actor)
        except (ValueError, TypeError, SQLAlchemyError) as exc:
            errors.append(f"{original.iloc[index].get('name') or original.iloc[index].get('title')}: {exc}")
        else:
            saved = True
    if attempted:
        st.session_state[f"table_errors_{kind}"] = errors
    return saved


def _render_inline_table(
    df: pd.DataFrame, view: pd.DataFrame, model_cls: type[SQLModel], kind: str, actor: str | None
) -> list[dict]:
    epoch = st.session_state.get(f"table_epoch_{kind}", 0)
    selection_key = f"table_selection_epoch_{kind}"
    if st.session_state.get(selection_key) != epoch:
        st.session_state[f"table_selected_{kind}"] = []
        st.session_state[selection_key] = epoch
    selected = st.session_state.get(f"table_selected_{kind}", [])
    view.insert(0, "Auswahl", view.index.isin(selected))
    label = "title" if kind == "text" else "name"
    order = [
        "Auswahl",
        label,
        *(["Autoren"] if kind == "text" else []),
        *(["linked_texts"] if kind == "text" else ["type"] if kind == "person" else []),
        *INLINE_FIELDS[kind],
        *[
            column
            for column in view.columns
            if column not in {"Auswahl", label, "Autoren", "linked_texts", "type", *INLINE_FIELDS[kind]}
        ],
    ]
    config = {
        "Auswahl": st.column_config.CheckboxColumn("Auswahl", width="small"),
        label: st.column_config.TextColumn("Titel" if kind == "text" else "Name", width="medium"),
    }
    if kind == "person":
        config["type"] = st.column_config.ListColumn("Typ")
    if kind == "text":
        config["Autoren"] = st.column_config.ListColumn("Autor")
        config["linked_texts"] = st.column_config.ListColumn("Verknüpfte Texte")
    if kind == "organization":
        config.update(_management_column_config(view, model_cls))
        order = _management_column_order(view, model_cls) or []
    dates = getattr(model_cls, "date_fields", ())
    for field in INLINE_FIELDS[kind]:
        config[field] = st.column_config.TextColumn(
            next(item.label for item in _build_fields(model_cls) if item.name == field),
            help=(
                "ISO-Datum: YYYY, YYYY-MM oder YYYY-MM-DD; leer zum Löschen."
                if field in dates
                else "Sprachcodes, durch Kommas getrennt."
                if field == "languages"
                else None
            ),
        )
    key = f"table_{kind}_{epoch}_{stable_digest(df.to_dict(orient='records'))}"
    edited = st.data_editor(
        view,
        hide_index=True,
        key=key,
        column_order=order,
        column_config=config,
        disabled=[column for column in view.columns if column not in {"Auswahl", *INLINE_FIELDS[kind]}],
    )
    selected = edited.index[edited["Auswahl"]].tolist()
    st.session_state[f"table_selected_{kind}"] = selected
    if _autosave_table(model_cls, view, key, kind, actor):
        st.rerun()
    for error in st.session_state.get(f"table_errors_{kind}", []):
        st.error(f"Automatisches Speichern fehlgeschlagen: {error}")
    return [df.loc[entity_id].to_dict() for entity_id in selected]


def _management_column_config(df: pd.DataFrame, model_cls: type[SQLModel]) -> dict:
    labels = {
        "name": "Name",
        "premiere": "Premiere",
        "organization": "Organisation",
        "text": "Text",
        "url": "Website",
        "url_plays": "Spielplan",
    }
    config = {field: st.column_config.TextColumn(label) for field, label in labels.items() if field in df.columns}
    if model_cls is Production:
        config["organization"] = st.column_config.ListColumn("Organisation")
        config["text"] = st.column_config.ListColumn("Text")

    links = (
        {"url": "Website", "url_plays": "Spielplan"}
        if model_cls is Organization
        else {"url": "Website"}
        if model_cls is Production
        else {"base_url": "Base URL"}
        if model_cls is Source
        else {}
    )
    for field, label in links.items():
        if field not in df.columns:
            continue
        for value in df[field]:
            if value and not web_url(value):
                st.warning(f"{label}: Kein gültiger HTTP(S)-Link hinterlegt: {value}")
        df[field] = df[field].map(web_url)
        config[field] = st.column_config.LinkColumn(label)
    return config


def _management_column_order(df: pd.DataFrame, model_cls: type[SQLModel]) -> list[str] | None:
    if model_cls is Organization:
        columns = ["name", "url", "url_plays"]
    elif model_cls is Production:
        columns = ["name", "premiere", "organization", "text"]
    else:
        return None
    if "Auswahl" in df.columns:
        columns.insert(0, "Auswahl")
    return [*columns, *(column for column in df.columns if column not in columns)] if columns else None


def _format_table_fields(df_view: pd.DataFrame, fields: list[_FieldUI]) -> None:
    for field in fields:
        if field.kind == "domain_date" and field.name in df_view.columns:
            precision_field = f"{field.name}_precision"
            df_view[field.name] = list(
                map(_domain_date_input, df_view[field.name], df_view[precision_field], strict=True)
            )
            df_view.drop(columns=[precision_field], inplace=True, errors="ignore")
    for field in fields:
        if field.kind != "fk_select" or field.fk_model is None or field.name not in df_view.columns:
            continue
        entities = entities_by_ids(
            field.fk_model, {UUID(str(value)) for value in df_view[field.name].dropna() if value}
        )
        lookup = (
            field.fk_labels(entities)
            if field.fk_labels
            else {_id_of(entity): str(getattr(entity, field.fk_display, "")) for entity in entities}
        )
        display_col = field.name.removesuffix("_id")
        df_view[display_col] = [
            lookup.get(str(value), "") if pd.notna(value) and str(value) else "" for value in df_view[field.name]
        ]
        df_view.drop(columns=[field.name], inplace=True, errors="ignore")


def _render_table(
    df: pd.DataFrame,
    fields: list[_FieldUI],
    model_cls: type[SQLModel],
    *,
    merge_kind: str | None = None,
    actor: str | None = None,
) -> list[dict]:
    df_view = df.drop(columns=["id"], errors="ignore").copy()
    df_view.drop(columns=list(QUALITY_FIELDS), errors="ignore", inplace=True)
    if merge_kind == "text":
        if "languages" in df_view:
            df_view["languages"] = df_view["languages"].map(lambda values: ", ".join(values or []))
        df_view["linked_texts"] = _page_linked_texts(df)
    _format_table_fields(df_view, fields)

    if merge_kind:
        return _render_inline_table(df, df_view, model_cls, merge_kind, actor)
    if model_cls is Production:
        for field in ("organization", "text"):
            if field in df_view.columns:
                df_view[field] = df_view[field].map(lambda value: [value] if value else [])
    kind = model_cls.__name__.lower()
    epoch = st.session_state.get(f"table_epoch_{kind}", 0)
    key = f"table_{kind}_{epoch}_{stable_digest(df['id'].tolist())}"
    url_selected = st.session_state.get(f"table_selected_{kind}", [])
    sel = st.dataframe(
        df_view,
        hide_index=True,
        key=key,
        on_select="rerun",
        selection_mode="multi-row",
        selection_default={
            "selection": {"rows": [index for index, value in enumerate(df.index) if value in url_selected]}
        },
        column_order=_management_column_order(df_view, model_cls),
        column_config=_management_column_config(df_view, model_cls),
    )
    sel_rows = sel.get("selection", {}).get("rows", [])
    return [df.iloc[index].to_dict() for index in sel_rows if 0 <= index < len(df)]


def _edit_revision_key(entity_id: object) -> str:
    return f"_edit_revision_{entity_id}"


def refresh_edit_form(entity_id: object) -> None:
    """Re-key the edit form after an out-of-form write; the browser would otherwise resend the old values."""
    key = _edit_revision_key(entity_id)
    st.session_state[key] = st.session_state.get(key, 0) + 1


def _choose_language(form_key: str, title: str, language: str) -> None:
    language_key = _field_key(form_key, "languages")
    if st.session_state.get(_field_key(form_key, "title"), "").strip() == title and not st.session_state.get(
        language_key, []
    ):
        st.session_state[language_key] = [language]


def _render_form_fields(
    model_cls: type[SQLModel], fields: list[_FieldUI], defaults: dict[str, Any], form_key: str, errors: dict[str, str]
) -> dict[str, FormValue]:
    values: dict[str, FormValue] = {}
    for field in fields:
        if model_cls is Text and field.name == "languages":
            title = str(values.get("title") or "").strip()
            language_key = _field_key(form_key, "languages")
            current = st.session_state.get(language_key, defaults.get("languages") or [])
            if not current:
                left, right = st.columns([2, 1], vertical_alignment="bottom")
                with left:
                    values[field.name] = _render_field(field, defaults, form_key=form_key, errors=errors)
                with right, st.container(horizontal=True, gap="xxsmall"):
                    refresh = st.form_submit_button(
                        ":material/refresh:",
                        help="Sprachvorschläge aktualisieren",
                        type="tertiary",
                        key=f"{form_key}_language_refresh",
                    )
                    suggestions_key = f"{form_key}_language_suggestions"
                    title_key = f"{suggestions_key}_title"
                    if refresh and title:
                        with st.spinner("Sprache wird erkannt …", show_time=True):
                            st.session_state[suggestions_key] = suggestions(title)
                        st.session_state[title_key] = title
                    items = (
                        st.session_state.get(suggestions_key, []) if st.session_state.get(title_key) == title else []
                    )
                    for item in items:
                        st.form_submit_button(
                            f"{item.language} · {item.score:.0%}",
                            help=item.label,
                            type="tertiary",
                            key=f"{form_key}_language_{item.label}",
                            on_click=_choose_language,
                            args=(form_key, title, item.language),
                        )
                continue
        values[field.name] = _render_field(field, defaults, form_key=form_key, errors=errors)
    return values


def _render_edit_form(
    model_cls: type[SQLModel], fields: list[_FieldUI], sel_row: dict[str, Any], actor: str | None
) -> None:
    st.subheader(":material/edit: Edit")
    revision = st.session_state.get(_edit_revision_key(sel_row["id"]), 0)
    edit_form_key = f"edit_{model_cls.__name__.lower()}_{sel_row['id']}" + (f"_r{revision}" if revision else "")
    edit_errors: _FormErrors = _FormErrors.load(edit_form_key)
    _render_fk_search_fields(fields, edit_form_key)
    with st.form(edit_form_key, clear_on_submit=False):
        visible, secondary = [], []
        for field in fields:
            value = st.session_state.get(_field_key(edit_form_key, field.name), sel_row.get(field.name))
            empty = value in (None, "", []) or (isinstance(value, float) and math.isnan(value))
            hidden = field.advanced and empty and field.name not in edit_errors.fields
            (secondary if hidden else visible).append(field)
        vals = _render_form_fields(model_cls, visible, sel_row, edit_form_key, edit_errors.fields)
        if secondary:
            with st.expander("Weitere Angaben"):
                vals.update(_render_form_fields(model_cls, secondary, sel_row, edit_form_key, edit_errors.fields))
        save, delete = st.columns(2)
        if edit_errors.global_error:
            st.error(edit_errors.global_error)
        if save.form_submit_button("Save", icon=":material/save:", width="stretch", type="primary"):
            try:
                resolved = _resolve_new_entities(_resolve_form_values(fields, vals), actor)
                update_entity(model_cls, entity_id=str(sel_row["id"]), payload=resolved, actor_id=actor)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
                _FormErrors(*_extract_validation_errors(exc)).save(edit_form_key)
            else:
                _clear_choice_caches()
                st.session_state["_flash"] = "Saved."
                edit_errors.clear(edit_form_key)
            st.rerun()
        if delete.form_submit_button("Delete", icon=":material/delete:", width="stretch", type="secondary"):
            delete_entity(model_cls, entity_id=str(sel_row["id"]), actor_id=actor)
            _clear_choice_caches()
            st.session_state["_flash"] = "Deleted."
            st.rerun()


def _render_add_form(model_cls: type[SQLModel], fields: list[_FieldUI], actor: str | None) -> None:
    st.subheader(":material/add_circle: Neu anlegen")
    add_form_key = f"add_{model_cls.__name__.lower()}"
    add_errors = _FormErrors.load(add_form_key)
    _render_fk_search_fields(fields, add_form_key)
    with st.form(add_form_key, clear_on_submit=False):
        vals = _render_form_fields(model_cls, fields, {}, add_form_key, add_errors.fields)
        if add_errors.global_error:
            st.error(add_errors.global_error)
        if st.form_submit_button("Add", icon=":material/add_circle:", width="stretch", type="primary"):
            try:
                resolved = _resolve_new_entities(_resolve_form_values(fields, vals), actor)
                create_entity(model_cls, payload=resolved, actor_id=actor)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
                _FormErrors(*_extract_validation_errors(exc)).save(add_form_key)
            else:
                _clear_choice_caches()
                st.session_state["_flash"] = "Added."
                add_errors.clear(add_form_key)
                _clear_form_widget_state(add_form_key, fields)
            st.rerun()


def _bulk_field_defaults(fields: list[_FieldUI], rows: list[dict]) -> tuple[dict[str, Any], set[str]]:
    defaults = {}
    mixed = set()
    for field in fields:
        values = [
            _domain_date_input(row.get(field.name), row.get(f"{field.name}_precision"))
            if field.kind == "domain_date"
            else row.get(field.name)
            for row in rows
        ]
        if all(value == values[0] for value in values):
            defaults[field.name] = (
                dt.datetime.fromisoformat(str(values[0]))
                if field.kind == "datetime" and values[0]
                else rows[0].get(field.name)
            )
            defaults[f"{field.name}_precision"] = rows[0].get(f"{field.name}_precision")
        else:
            mixed.add(field.name)
            if field.kind in {"list_text", "multiselect"}:
                defaults[field.name] = [
                    value for value in (values[0] or []) if all(value in (other or []) for other in values[1:])
                ]
    return defaults, mixed


def _bulk_initial_value(field: _FieldUI, defaults: dict) -> FormValue:
    value = defaults.get(field.name)
    if field.kind == "domain_date":
        return _domain_date_input(value, defaults.get(f"{field.name}_precision")) or None
    if field.kind == "datetime" and value:
        return dt.datetime.fromisoformat(str(value)).date()
    if field.kind in {"list_text", "multiselect"}:
        return value or []
    if field.kind == "bool":
        return bool(value)
    return value.strip() or None if isinstance(value, str) else value


def _render_bulk_edit_form(
    model_cls: type[SQLModel], fields: list[_FieldUI], rows: list[dict], actor: str | None
) -> None:
    st.subheader(f"{len(rows)} Einträge gemeinsam bearbeiten")
    st.caption(
        "Nur geänderte Felder werden gespeichert. Unterschiedliche Textfelder sind mit „Mehrere“ deaktiviert. "
        "Listen zeigen gemeinsame Werte; Ergänzungen und Entfernen gemeinsamer Werte gelten für alle. "
        "Individuelle Werte bleiben erhalten."
    )
    fields = [
        field
        for field in fields
        if field.name not in QUALITY_FIELDS
        and field.kind not in {"json", "venues"}
        and (
            field.kind != "text" or all(row.get(field.name) is None or isinstance(row[field.name], str) for row in rows)
        )
    ]
    defaults, mixed = _bulk_field_defaults(fields, rows)
    key = f"bulk_{model_cls.__name__.lower()}_{stable_digest(sorted(str(row['id']) for row in rows))}"
    errors = _FormErrors.load(key)
    _render_fk_search_fields([field for field in fields if field.fk_model], key)
    with st.form(key):
        payload = {}
        append_fields = set()
        remove_values = {}
        for field in fields:
            if field.name in mixed and field.kind in {"text", "bool"}:
                st.text_input(field.label, value="Mehrere", disabled=True, key=_field_key(key, field.name))
                continue
            initial = _bulk_initial_value(field, defaults)
            value = _render_field(
                replace(field, label=f"{field.label} (Mehrere)" if field.name in mixed else field.label),
                defaults,
                form_key=key,
                errors=errors.fields,
                accept_new_fk=False,
            )
            if value == initial:
                continue
            payload[field.name] = value
            if field.kind in {"list_text", "multiselect"}:
                if not isinstance(initial, list) or not isinstance(value, list):
                    raise TypeError(f"{field.name} is not a list")
                append_fields.add(field.name)
                remove_values[field.name] = [item for item in initial if item not in value]
        if errors.global_error:
            st.error(errors.global_error)
        if st.form_submit_button("Änderungen auf alle anwenden", icon=":material/save:", type="primary") and payload:
            try:
                update_entities(
                    model_cls,
                    entity_ids=[str(row["id"]) for row in rows],
                    payload=payload,
                    actor_id=actor,
                    append_fields=append_fields,
                    remove_values=remove_values,
                )
            except (ValueError, TypeError, SQLAlchemyError) as exc:
                _FormErrors(*_extract_validation_errors(exc)).save(key)
            else:
                errors.clear(key)
                _clear_choice_caches()
                st.session_state["_flash"] = f"{len(rows)} Einträge gespeichert."
                _clear_form_widget_state(key, fields)
            st.rerun()


def _render_fk_search_fields(fields: list[_FieldUI], form_key: str) -> None:
    for field in fields:
        if field.fk_model is not None:
            st.text_input(
                f"{field.label} suchen",
                key=f"{form_key}_fk_search_{field.name}",
                type="search",
                live="500ms",
                help=(
                    "Mindestens zwei Zeichen eingeben. Bis zu 50 Treffer."
                    if field.fk_model is not Production
                    else "Mindestens zwei Zeichen eingeben. Bis zu 50 Treffer, neueste Produktionen zuerst."
                ),
                on_change=_clear_form_widget_state,
                args=(form_key, [field]),
            )
        if field.related_people_role:
            st.text_input(
                f"{field.related_people_label} suchen",
                key=f"{form_key}_fk_people_search_{field.name}",
                type="search",
                live="500ms",
            )


def _render_sources_for_selected(model_cls: type[SQLModel], sel_row: dict) -> None:
    entity_id = str(sel_row.get("id", "")).strip()
    entity_type = getattr(model_cls, "_entity_type", None)
    if not entity_id or entity_type is None:
        return

    with get_session() as session:
        links = linked_sources(session, entity_type, UUID(entity_id))
    source_rows = []
    for es, name in links:
        external_url = es.external_url
        if external_url and not web_url(external_url):
            st.warning(f"Quelle: Kein gültiger HTTP(S)-Link hinterlegt: {external_url}")
        source_rows.append(
            {
                "source": str(es.source_id) if name is None else name,
                "external_url": web_url(external_url),
                "external_id": es.external_id,
                "title": es.title,
                "sourced_at": es.sourced_at,
                "reviewed": es.reviewed,
            }
        )

    if not source_rows:
        return

    st.subheader(":material/link: Sources")
    st.dataframe(
        pd.DataFrame(source_rows),
        hide_index=True,
        column_config={"external_url": st.column_config.LinkColumn("external_url")},
    )


def _render_item_count(model_cls: type[SQLModel], count: int) -> None:
    entity_type = getattr(model_cls, "_entity_type", None)
    label = ENTITY_LABELS.get(entity_type.value) if entity_type is not None else None
    label = label or ("Quellen" if model_cls is Source else f"{model_cls.__name__}s")
    st.caption(f"{count} {label} insgesamt")


def _restore_url_selection(kind: str) -> None:
    values = st.query_params.get_all(kind)
    if st.session_state.get(f"_selection_url_{kind}") == values:
        return
    if f"_selection_url_{kind}" in st.session_state:
        st.session_state[f"table_epoch_{kind}"] = st.session_state.get(f"table_epoch_{kind}", 0) + 1
    selected = []
    for value in values:
        try:
            selected.append(str(UUID(value)))
        except ValueError:
            st.warning("Ungültige ID in der URL; dieser Eintrag wurde nicht ausgewählt.")
    st.session_state[f"table_selected_{kind}"] = list(dict.fromkeys(selected))
    st.session_state[f"table_selection_epoch_{kind}"] = st.session_state.get(f"table_epoch_{kind}", 0)
    st.session_state[f"_selection_url_{kind}"] = values


def _sync_url_selection(kind: str, selected: list[str]) -> None:
    # data_editor and dataframe selections do not support bind="query-params".
    st.session_state[f"table_selected_{kind}"] = selected
    if st.query_params.get_all(kind) != selected:
        if selected:
            st.query_params[kind] = selected
        else:
            st.query_params.pop(kind, None)
    if len(selected) != 1:
        st.query_params.pop("tab", None)
    st.session_state[f"_selection_url_{kind}"] = selected


def _render_crud_page(model_cls: type[SQLModel], fields: list[_FieldUI]) -> pd.DataFrame:
    kind = model_cls.__name__.lower()
    _restore_url_selection(kind)
    query = st.text_input(
        "Alle Einträge durchsuchen",
        key=f"crud_search_{kind}",
        type="search",
        live="500ms",
    ).strip()
    filters, filter_values, resets = render_filter_section(model_cls, fields, key=kind)
    page_key = f"crud_page_{kind}_{stable_digest([query, filter_values])}"
    page = st.session_state.get(page_key, 1)
    df, matches = _load_df(model_cls, query, page, filters)
    pages = max(1, (matches + PAGE_SIZE - 1) // PAGE_SIZE)
    if page > pages:
        st.session_state[page_key] = pages
        st.rerun()
    _render_item_count(model_cls, count_entities(model_cls) if query or filters else matches)
    active = dict(filter_values)
    active_resets = dict(resets)
    if query:
        active["Suche"] = query
        active_resets["Suche"] = {f"crud_search_{kind}": ""}
    render_active_filters(active, active_resets, key=f"filter_{kind}", count=f"{matches} Treffer")
    if pages > 1:
        st.pagination(pages, key=page_key)
    if df.empty:
        st.info(
            "Keine passenden Einträge. Setze die Filter zurück oder wähle „Neu anlegen“."
            if active
            else "Noch keine Einträge erfasst. Mit „Neu anlegen“ kannst du den ersten Eintrag hinzufügen."
        )
    return df


def _render_add_controls(model_cls: type[SQLModel], fields: list[_FieldUI], actor: str | None) -> None:
    if not any(field.fk_model for field in fields):
        _render_add_form(model_cls, fields, actor)
        return
    add = st.expander(
        "Neu anlegen", icon=":material/add:", key=f"crud_add_{model_cls.__name__.lower()}", on_change="rerun"
    )
    if add.open:
        with add:
            _render_add_form(model_cls, fields, actor)


def render_sqlmodel_crud(
    *,
    model_cls: type[SQLModel],
    title: str | None = None,
    field_overrides: dict | None = None,
    inline_relations: list[dict] | None = None,
    merge_kind: str | None = None,
    selected_callback: Callable[[dict], None] | None = None,
    bulk_callback: Callable[[list[dict]], None] | None = None,
    tabbed_relations: bool = False,
    edit_tab_label: str = "Edit",
    leading_tabs: list[tuple[str, Callable[[dict], None], Callable[[UUID], int] | None]] | None = None,
    trailing_tabs: list[tuple[str, Callable[[dict], None], Callable[[UUID], int] | None]] | None = None,
) -> None:
    """Render a CRUD UI for a given SQLModel class.

    Args:
        model_cls: The SQLModel class to render the CRUD UI for.
        title: Optional title for the page. Defaults to the model class name.
        merge_kind: Enable native table merges for this entity type.
        selected_callback: Render additional detail for the selected entity.
        bulk_callback: Render additional editing for multiple selected entities.
        tabbed_relations: Put editing and each relation in lazy tabs with relation counts.
        edit_tab_label: Label for the edit tab.
        leading_tabs: Additional lazy tabs before relation tabs, optionally with count callbacks.
        trailing_tabs: Additional lazy tabs after relation tabs, optionally with count callbacks.
        field_overrides: Optional dict of field overrides, keyed by field name. Each override can specify:
            - kind: Optional explicit kind (e.g. "multiselect", "datetime", "list_text", etc.)
            - label: Optional explicit label for the field
            - options: For select fields, the list of options to choose from
            - exclude: If true, the field will be excluded from the UI
            - order: Sort fields by importance (lower values first)
            - advanced: Collapse empty fields in the edit form; retain populated fields and errors
        inline_relations: Optional list of child relation configs. Each config dict:
            - model: child SQLModel class
            - fk_field: field name on child pointing to parent id
            - title: display title for the section
            - order_by: field to sort children by (default "id")
            - field_overrides: per-field overrides for child fields (same format as above)
    """
    fields = _build_fields(model_cls, field_overrides=field_overrides)
    actor = _actor_id()
    st.title(title or f"{model_cls.__name__}s Management")
    df = _render_crud_page(model_cls, fields)
    if merge_kind == "text" and not df.empty:
        df["Autoren"] = _page_authors(df)
    selected = [] if df.empty else _render_table(df, fields, model_cls, merge_kind=merge_kind, actor=actor)
    _sync_url_selection(model_cls.__name__.lower(), [str(row["id"]) for row in selected])
    if merge_kind:
        st.caption(
            "Einträge auf dieser Seite zum Bearbeiten oder Zusammenführen auswählen. "
            "Für seitenübergreifende Duplikate den Datenabgleich verwenden. Einfache Felder werden direkt gespeichert; "
            "Datumsangaben als YYYY, YYYY-MM oder YYYY-MM-DD. Ohne Feldkonflikte wird sofort zusammengeführt."
        )
        render_merge_action(merge_kind, selected, actor)
    if len(selected) == 1:
        sel_row = selected[0]
        if tabbed_relations:
            _render_selected_tabs(
                model_cls,
                fields,
                sel_row,
                actor,
                inline_relations or [],
                selected_callback,
                edit_tab_label,
                leading_tabs or [],
                trailing_tabs or [],
            )
            return
        if selected_callback:
            selected_callback(sel_row)
        _render_edit_form(model_cls, fields, sel_row, actor)
        _render_sources_for_selected(model_cls, sel_row)
        if inline_relations:
            _render_inline_relations(str(sel_row.get("id")), inline_relations, actor)
    elif not selected:
        st.caption(f"Select row to edit {model_cls.__name__}.")
        _render_add_controls(model_cls, fields, actor)
    else:
        _render_bulk_edit_form(model_cls, fields, selected, actor)
        if bulk_callback:
            bulk_callback(selected)
