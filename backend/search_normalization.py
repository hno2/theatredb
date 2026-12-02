"""Deterministic search-only folding; never use this for entity identity."""

import sqlite3
import unicodedata

from sqlalchemy import Boolean, event, func, or_
from sqlalchemy.engine import Engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import InstrumentedAttribute, Mapped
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
