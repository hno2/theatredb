"""Title equivalence and author-constrained groups; stored title spellings stay intact."""

import re
import unicodedata
import uuid
from collections import defaultdict
from functools import lru_cache
from itertools import batched

from sqlmodel import Session, col, select

from backend.config import canonical_role
from backend.models import Text, TextContribution, TextTitle

_ARTICLE = re.compile(r"^(?:der|die|das|den|dem|des|ein|eine|einen|einem|einer|eines|a|an|the)\s+")


@lru_cache(maxsize=16384)
def text_title_key(title: str) -> str:
    """Ignore articles, case, accents, punctuation and spacing; fold umlaut spellings."""
    title = unicodedata.normalize("NFKC", title).casefold()
    title = " ".join(re.sub(r"[^\w\s]", " ", title).split())
    title = _ARTICLE.sub("", title, count=1)
    title = "".join(
        char for char in unicodedata.normalize("NFKD", title) if not char.isspace() and not unicodedata.combining(char)
    )
    return title.replace("ae", "a").replace("oe", "o").replace("ue", "u")


def text_author_ids(session: Session, text_ids: set[uuid.UUID] | None = None) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Return complete direct author sets, never treating other contributors as authors."""
    authors: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    batches = batched(text_ids, 500, strict=False) if text_ids is not None else (None,)
    for batch in batches:
        statement = select(TextContribution.text_id, TextContribution.person_id, TextContribution.role)
        if batch is not None:
            statement = statement.where(col(TextContribution.text_id).in_(batch))
        for text_id, person_id, role in session.exec(statement):
            if canonical_role(role) == "author":
                authors[text_id].add(person_id)
    return authors


def text_title_keys(session: Session, texts: list[Text]) -> dict[uuid.UUID, set[str]]:
    """Include attested title variants as well as primary titles from bulk imports."""
    keys = {text.id: {text_title_key(text.title)} for text in texts}
    for batch in batched(keys, 500, strict=False):
        for text_id, title in session.exec(
            select(TextTitle.text_id, TextTitle.title).where(col(TextTitle.text_id).in_(batch))
        ):
            keys[text_id].add(text_title_key(title))
    return keys


def duplicate_text_groups(session: Session, texts: list[Text]) -> list[set[uuid.UUID]]:
    """Group shared title keys only when complete, non-empty author identities agree."""
    authors = text_author_ids(session, {text.id for text in texts})
    by_key: dict[tuple[str, frozenset[uuid.UUID]], set[uuid.UUID]] = defaultdict(set)
    for text_id, keys in text_title_keys(session, texts).items():
        if authors.get(text_id):
            for key in keys:
                if key:
                    by_key[key, frozenset(authors[text_id])].add(text_id)
    neighbors: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for identities in by_key.values():
        if len(identities) > 1:
            for identity in identities:
                neighbors[identity].update(identities)
    groups = []
    while neighbors:
        group: set[uuid.UUID] = set()
        frontier = {min(neighbors)}
        while frontier:
            group.update(frontier)
            frontier = set().union(*(neighbors.pop(identity, set()) for identity in frontier)) - group
        groups.append(group)
    return groups
