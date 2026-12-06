"""Deterministic search-only folding; never use this for entity identity."""

import sqlite3
import unicodedata
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import Boolean, case, event, func, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import InstrumentedAttribute, Mapped, Session
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement


def fold_search(value: str) -> str:
    """Fold accents and German umlaut spellings identically to PostgreSQL search_fold."""
    value = unicodedata.normalize("NFKD", value.lower())
    value = "".join(char for char in value if not "\u0300" <= char <= "\u036f")
    for source, target in (("\u00df", "ss"), ("ae", "a"), ("oe", "o"), ("ue", "u")):
        value = value.replace(source, target)
    return value


def configure_search(session: Session, query: str) -> None:
    """Keep typo thresholds transaction-local so pooled connections cannot leak settings."""
    if query.strip() and session.get_bind().dialect.name == "postgresql":
        session.connection().execute(text("SET LOCAL pg_trgm.word_similarity_threshold = 0.4"))


@event.listens_for(Engine, "connect")
def _sqlite_search(connection: object, _record: object) -> None:
    if isinstance(connection, sqlite3.Connection):
        connection.create_function(
            "search_fold", 1, lambda value: fold_search(value) if value is not None else None, deterministic=True
        )


class SearchMatch(FunctionElement[bool]):
    """Indexed trigram or substring search on PostgreSQL; substring elsewhere."""

    type = Boolean()
    inherit_cache = True
    name = "search_match"


@compiles(SearchMatch)
def _substring(element: SearchMatch, compiler: SQLCompiler, **kwargs: object) -> str:
    column, token = element.clauses
    return compiler.process(func.search_fold(column).contains(token, autoescape=False), **kwargs)


@compiles(SearchMatch, "postgresql")
def _trigram(element: SearchMatch, compiler: SQLCompiler, **kwargs: object) -> str:
    column, token = element.clauses
    folded = func.search_fold(column)
    return "(" + compiler.process(or_(folded.contains(token, escape="/"), folded.bool_op("%>")(token)), **kwargs) + ")"


def contains_search(
    column: ColumnElement | InstrumentedAttribute | Mapped, value: str, *, fuzzy: bool = False
) -> ColumnElement[bool]:
    """Build a bound search predicate, preserving literal wildcard characters."""
    value = fold_search(value)
    if fuzzy and len(value) >= 4 and not any(char in value for char in "%_/"):
        return SearchMatch(column, value)
    return func.search_fold(column).contains(value, autoescape=True)


def manual_search(
    model: type,
    label: ColumnElement | InstrumentedAttribute | Mapped,
    value: str,
    *,
    fields: Sequence = (),
    aliases: ColumnElement | InstrumentedAttribute | Mapped | None = None,
    alias_id: ColumnElement | InstrumentedAttribute | Mapped | None = None,
    filters: Sequence[ColumnElement[bool]] = (),
) -> tuple[ColumnElement[bool], ColumnElement[int]]:
    """Search manual choices, limiting typo-only rows before pagination."""
    identifier = model.id
    try:
        identity = UUID(value)
    except ValueError:
        pass
    else:
        return identifier == identity, case((identifier == identity, 0), else_=1)
    columns = (label, *fields)
    exact = [contains_search(column, value) for column in columns]
    fuzzy = [contains_search(column, value, fuzzy=True) for column in columns]
    equality = [func.search_fold(column) == fold_search(value) for column in columns]
    if aliases is not None and alias_id is not None:
        exact.append(identifier.in_(select(alias_id).where(contains_search(aliases, value))))
        fuzzy.append(identifier.in_(select(alias_id).where(contains_search(aliases, value, fuzzy=True))))
        equality.append(identifier.in_(select(alias_id).where(func.search_fold(aliases) == fold_search(value))))
    substring = or_(*exact)
    fuzzy_ids = (
        select(identifier).where(*filters, or_(*fuzzy), substring.is_not(True)).order_by(label, identifier).limit(200)
    )
    rank = case((or_(*equality), 0), (substring, 1), else_=2)
    return or_(substring, identifier.in_(fuzzy_ids)), rank
