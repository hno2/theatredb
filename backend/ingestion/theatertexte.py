"""Download theatertexte.de catalogue observations for offline import."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gettext
import json
import logging
import re
import uuid
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp
import pycountry
from markdownify import markdownify
from pydantic import BaseModel, ConfigDict, Field
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode
from sqlmodel import Session, col, select
from tqdm import tqdm

from backend.crawling.http import REDIRECTS, Fetcher, location, parallel
from backend.date_precision import parse_date
from backend.ingestion.publishers import (
    PublisherText,
    _source_record,
    ingest_text_metadata,
    publisher_name,
    save_publisher_observation,
)
from backend.ingestion.scraper_utils import known_person_type
from backend.ingestion.snapshots import digest, write_json
from backend.ingestion.staging import HttpURL, NonEmptyText
from backend.models import EntityType, Organization, ReconciliationCase, Source, SourceRecord, Text
from backend.reconciliation import normalize, propose_record, queue_duplicate, resolve_id
from backend.theatertexte_mapping import organization_case, organization_key, organization_mappings

SITE = "https://www.theatertexte.de"
LISTING = f"{SITE}/nav/2/2/3"
DIRECTORY = Path("data/staged/theatertexte")
FETCHER = Fetcher(SITE, delay=0.1)
SEARCH = f"{SITE}/nav/2/2/2/searchP"
LOG = logging.getLogger(__name__)
_PERFORMANCE_KIND = r"(?:Uraufführung|UA|DSE|DEA|SEA|ÖEA|EA|DE|U)"
_CREATOR_ROLE = r"\(?\b(Komponist|Autor|Textdichter|Librettist|Herausgeber)(?::?innen|:?in)?\b:?\)?"
_INSTRUMENTATION_FIELDS = (
    "Musik",
    "Instrumentierung",
    "Musik/Instrumentierung",
    "Musikalische Besetzung",
    "Instrumentalbesetzung",
    "Orchestrierung",
    "Orchester",
)
_SIDEBAR_FIELDS = {
    "Originalsprache",
    "Sprache",
    "Übersetzer:in(nen)",
    "Bearbeiter:in(nen)",
    "Werkangaben",
    "Publikation",
    "Zusatzinformation",
    "Dekorationshinweis",
    "Besetzung",
    "Besetzungshinweis",
    "Dauer",
    "Mundart",
    "Bstnr/Signatur",
    "Rechtevertretung",
    "Aufführungsgeschichte",
    "In TTX seit",
    "Herausgeber:in(nen)",
    *_INSTRUMENTATION_FIELDS,
}


class Work(BaseModel):
    """A work and its publisher and performance-history evidence."""

    model_config = ConfigDict(extra="forbid")

    text: PublisherText
    publisher: NonEmptyText
    publisher_url: HttpURL | None = None
    performance_history: list[NonEmptyText] = Field(default_factory=list)


def work_url(value: str) -> str:
    """Canonicalize the publisher-scoped work identity, discarding navigation parameters."""
    url = urljoin(LISTING, value)
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.theatertexte.de" or parts.path != "/nav/2/2/3/werk":
        raise ValueError(f"Invalid theatertexte work URL: {url}")
    query = parse_qs(parts.query, keep_blank_values=True)
    if any(len(query.get(key, [])) != 1 or not query[key][0] for key in ("verlag_id", "wid")):
        raise ValueError(f"Invalid theatertexte work identity: {url}")
    return f"{LISTING}/werk?{urlencode({key: query[key][0] for key in ('verlag_id', 'wid')})}"


def parse_listing(html: str) -> list[str]:
    """Validate the displayed archive count before returning distinct work identities."""
    tree = HTMLParser(html)
    match = re.search(r"<span>\s*(\d+)\s*</span>\s+Neueintr", html)
    if match is None:
        raise ValueError("Missing theatertexte archive count")
    urls = []
    for node in tree.css('a[href*="/werk?"]'):
        href = node.attributes.get("href")
        if not href:
            raise ValueError("Work link has no URL")
        urls.append(work_url(href))
    if len(urls) != int(match[1]):
        raise ValueError(f"Archive count mismatch: expected {match[1]}, got {len(urls)}")
    return list(dict.fromkeys(urls))


def _text(node: LexborNode | None) -> str:
    return " ".join(node.text(separator=" ", strip=True).split()) if node is not None else ""


def _names(value: str) -> list[str]:
    result = []
    for raw_name in re.split(r"\s*[/;]\s*", value):
        name = " ".join(raw_name.split())
        if "," in name:
            family, given = name.split(",", 1)
            given, separator, suffix = given.partition(",")
            name = f"{given.strip()} {family.strip()}{separator}{suffix}".strip()
        if name:
            result.append(name)
    return list(dict.fromkeys(result))


def _fields(sidebar: LexborNode) -> dict[str, str]:
    fields = {}
    for paragraph in sidebar.css("p"):
        current = None
        values: list[str] = []
        labels = [node for node in paragraph.css("b") if _text(node).endswith(":")]
        headings = {node.mem_id: _text(node)[:-1].strip() for node in labels}
        label_nodes = {child.mem_id for node in labels for child in node.traverse(include_text=True)}
        for node in paragraph.traverse(include_text=True):
            if label := headings.get(node.mem_id):
                if current is not None:
                    fields[current] = "\n".join(values)
                current, values = label, []
            elif node.tag == "-text" and node.mem_id not in label_nodes and current is not None:
                values.extend(line for raw in node.text().splitlines() if (line := raw.strip()))
        if current is not None:
            fields[current] = "\n".join(values)
    return fields


def _publisher(main: LexborNode) -> str:
    for label in main.css("b"):
        if _text(label) != "Vertrieb:":
            continue
        node = label.parent.next if label.parent else None
        while node is not None and node.tag == "-comment":
            node = node.next
        if node is not None and node.tag == "-text" and (name := _text(node)):
            return name
    raise ValueError("Missing theatertexte publisher name")


def _creator_fields(metadata: dict, sidebar: LexborNode) -> None:
    values = []
    for node in sidebar.traverse():
        if node.tag == "span" and "font-size:22px" in (node.attributes.get("style") or ""):
            break
        if node.tag == "i":
            values.append(_text(node))
    _creators(metadata, values)


def _creators(metadata: dict, values: list[str]) -> None:
    preceding = None
    for index, value in enumerate(values):
        if re.fullmatch(_CREATOR_ROLE, value):
            preceding = value if index == 0 or re.fullmatch(_CREATOR_ROLE, values[index - 1]) else None
            continue
        following = values[index + 1] if index + 1 < len(values) else ""
        label = re.search(_CREATOR_ROLE, value) or re.fullmatch(_CREATOR_ROLE, following)
        if label is None and preceding:
            label = re.fullmatch(_CREATOR_ROLE, preceding)
        preceding = None
        names = _names(re.sub(_CREATOR_ROLE, "", value).strip())
        if names:
            role = label[1] if label else ""
            field = (
                "composers"
                if role.startswith("Komponist")
                else "lyricists"
                if role.startswith(("Textdichter", "Librettist"))
                else "editors"
                if role.startswith("Herausgeber")
                else "authors"
            )
            metadata[field] = list(dict.fromkeys([*metadata.get(field, []), *names]))


def _sidebar_tags(metadata: dict, fields: dict[str, str]) -> None:
    if "Mundart" in fields:
        metadata["keywords"] = list(dict.fromkeys([*metadata.get("keywords", []), "Mundart"]))
        if dialect := " ".join(fields["Mundart"].split()):
            metadata["keywords"] = list(dict.fromkeys([*metadata["keywords"], f"Mundart: {dialect}"]))
    if any(label in _INSTRUMENTATION_FIELDS or re.search(r"\b(?:Musik|Instrumentierung)\b", label) for label in fields):
        metadata["genre_labels"] = list(dict.fromkeys([*metadata.get("genre_labels", []), "Musiktheater"]))


def _detail_fields(metadata: dict, sidebar: LexborNode, main: LexborNode) -> None:  # ruff: ignore[complex-structure]
    heading = sidebar.css_first('span[style*="font-size:22px"]')
    description = main.child
    while description is not None and description.tag in {"-text", "-comment"}:
        description = description.next
    if description is not None and description.tag == "div" and not description.attributes.get("id"):
        body = markdownify(description.html or "").strip()
        if body:
            metadata["description"] = body
    if heading is not None and heading.parent is not None:
        title_spans = heading.parent.css("span")
        if len(title_spans) > 1 and (subtitle := _text(title_spans[1])):
            metadata["original_title"] = (
                subtitle[1:-1].strip() if subtitle.startswith("(") and subtitle.endswith(")") else None
            )
            if not metadata["original_title"]:
                metadata.pop("original_title")
                metadata["subtitle"] = subtitle
    for paragraph in sidebar.css("p"):
        spans = [_text(span) for span in paragraph.css("span")]
        if spans and spans[0] in {"Sprechtheater", "Musiktheater"}:
            labels = [label.strip() for label in spans[1].split(",") if label.strip()] if len(spans) > 1 else []
            if spans[0] == "Musiktheater":
                labels.insert(0, spans[0])
            metadata["genre_labels"] = list(dict.fromkeys(labels))
            metadata["genre"] = "play" if spans[0] == "Sprechtheater" else None
            if age := re.search(r"\bab\s+(\d+)\s+Jahr(?:e|en)?\b", " ".join(spans[2:]), re.IGNORECASE):
                metadata["suggested_min_age"] = int(age[1])
            break


def _cast_fields(metadata: dict, fields: dict[str, str]) -> None:
    if "Besetzung" in fields:
        previous = any(metadata.get(f"{field}_min") is not None for field in ("women", "men", "total_cast"))
        for field in ("women", "men", "total_cast"):
            metadata.pop(f"{field}_min", None)
            metadata.pop(f"{field}_max", None)
        cast = " ".join(fields["Besetzung"].split())
        counts = _cast_counts(cast)
        metadata.update(counts)
        _cast_note_counts(metadata, fields.get("Besetzungshinweis", ""))
        simple = counts and re.fullmatch(r"(?:\d+(?:\s*(?:[-\u2013]|bis)\s*\d+)?\s*(?:D|H|Darst\.)[\s,;/()]*)+", cast)
        notes = " ".join(fields.get("Besetzungshinweis", "").split())
        metadata["cast_note"] = "\n".join(filter(None, (None if simple else fields["Besetzung"], notes))) or None
        if previous and not any(metadata.get(f"{field}_min") is not None for field in ("women", "men", "total_cast")):
            metadata["review_reason"] = "Frühere feste Besetzungszahlen sind durch die Quellenangaben nicht gesichert."
    elif notes := fields.get("Besetzungshinweis"):
        metadata["cast_note"] = " ".join(notes.split())


def _cast_counts(cast: str) -> dict[str, int | None]:
    if re.search(
        r"\b(?:oder|alternativ|wahlweise|beliebig|flexibel|circa|etwa|ungefähr|ca\.|geschlechts\w*)",
        cast,
        re.IGNORECASE,
    ):
        return {}
    counts = {}
    number = r"(?:(mindestens|mind\.|höchstens|maximal|max\.)\s*)?(\d+)(?:\s*(?:[-\u2013]|bis)\s*(\d+))?"
    for field, pattern in (
        ("women", rf"(?<![\w\-\u2013])(?<!\d[.,]){number}\s*D(?!\w)"),
        ("men", rf"(?<![\w\-\u2013])(?<!\d[.,]){number}\s*H(?!\w)"),
        ("total_cast", rf"(?<![\w\-\u2013]){number}\s*(?:Darsteller(?:[/:]innen)?|Darst\.)(?!\w)"),
        ("women", rf"\bDamen(?:/Anzahl)?:\s*{number}(?=\s*(?:$|[;.,]|Herren|Damen|Rollen))"),
        ("men", rf"\bHerren(?:/Anzahl)?:\s*{number}(?=\s*(?:$|[;.,]|Herren|Damen|Rollen))"),
    ):
        if match := re.search(pattern, cast, re.IGNORECASE):
            qualifier, lower, upper = match[1], int(match[2]), int(match[3] or match[2])
            if lower <= upper:
                counts[f"{field}_min"] = (
                    None if qualifier and qualifier.casefold().startswith(("max", "höchst")) else lower
                )
                counts[f"{field}_max"] = None if qualifier and qualifier.casefold().startswith("mind") else upper
    if match := re.fullmatch(r"(\d+)\s*D\s*[,;/]\s*(\d+)\s*H", cast, re.IGNORECASE):
        total = int(match[1]) + int(match[2])
        counts.update(total_cast_min=total, total_cast_max=total)
    return counts


def _cast_note_counts(metadata: dict, note: str) -> None:
    if re.search(
        r"\b(?:wahlweise|beliebig|flexibel|Rollenkombinationen|verkleinert|vergrößert)\b", note, re.IGNORECASE
    ):
        for field in ("women", "men", "total_cast"):
            metadata.pop(f"{field}_min", None)
            metadata.pop(f"{field}_max", None)
    elif note_counts := _cast_counts(" ".join(note.split())):
        metadata.update(note_counts)
        if any(key.startswith(("women_", "men_")) for key in note_counts):
            metadata.pop("total_cast_min", None)
            metadata.pop("total_cast_max", None)


def _credit_fields(metadata: dict, fields: dict[str, str]) -> None:
    _cast_fields(metadata, fields)
    for source, target in (("Sprache", "language"), ("Originalsprache", "original_language")):
        if value := fields.get(source):
            codes = _languages(value)
            if codes:
                metadata[target], metadata[f"{target}s"] = codes[0], codes
    if translator := fields.get("Übersetzer:in(nen)"):
        metadata["translators"] = _names(translator)
    if adapter := fields.get("Bearbeiter:in(nen)"):
        metadata["adapters"] = _names(adapter)
    if editor := fields.get("Herausgeber:in(nen)"):
        metadata["editors"] = _names(editor)
    if editor := re.search(r"(?m)^\s*Herausgeber:\s*([^\n]+)$", fields.get("Zusatzinformation", "")):
        metadata["editors"] = list(dict.fromkeys([*metadata.get("editors", []), *_names(editor[1])]))
    _work_fields(metadata, fields)


@cache
def _language_names() -> dict[str, str]:
    german = gettext.translation("iso639-3", pycountry.LOCALES_DIR, languages=["de"]).gettext
    names = {}
    for language in pycountry.languages:
        code = getattr(language, "alpha_2", language.alpha_3)
        for name in (language.name, german(language.name)):
            names[re.sub(r"\s*\([^)]*\)", "", name).casefold()] = code
    names.update(
        {
            "niederdeutsch": "nds",
            "latein": "la",
            "schwäbisch": "swg",
            "sizilianisch": "scn",
            "mazedonisch": "mk",
            "griechisch": "el",
        }
    )
    return names


def _languages(value: str) -> list[str]:
    codes = []
    for name in re.split(r"\s*(?:[,;/]|\bund\b)\s*", re.sub(r"\([^)]*\)", "", value), flags=re.IGNORECASE):
        key = " ".join(name.split()).casefold()
        if code := _language_names().get(key):
            codes.append(code)
        elif key:
            LOG.warning("Unrecognized Theatertexte language: %s", name)
    return list(dict.fromkeys(codes))


def _work_fields(metadata: dict, fields: dict[str, str]) -> None:
    for source, target in (
        ("Werkangaben", "work_note"),
        ("Publikation", "publication_note"),
        ("Zusatzinformation", "additional_note"),
        ("Dekorationshinweis", "scenery_note"),
        ("Rechtevertretung", "rights_note"),
        ("Bstnr/Signatur", "publisher_catalogue_number"),
        ("Dauer", "duration_note"),
    ):
        if value := fields.get(source):
            metadata[target] = " ".join(value.split())
    instrumentation = [
        f"{label}: {' '.join(fields[label].split())}" for label in _INSTRUMENTATION_FIELDS if fields.get(label)
    ]
    if instrumentation:
        metadata["instrumentation"] = "\n".join(instrumentation)
    if duration := fields.get("Dauer"):
        metadata.pop("duration_minutes", None)
        if match := re.fullmatch(r"\s*(\d+)\s*(?:min\.?|Minuten)\s*(?:,\s*abendfüllend)?\s*", duration, re.IGNORECASE):
            metadata["duration_minutes"] = int(match[1])
    labels = metadata.get("genre_labels", [])
    for label, genre in (("Oper", "opera"), ("Musical", "musical")):
        if any(value.casefold() == label.casefold() for value in labels):
            metadata["genre"] = genre
            break
    if not metadata.get("genre") and "Musiktheater" in labels:
        metadata.pop("genre", None)
    _work_credits(metadata, fields.get("Werkangaben", ""))
    if "de" in metadata.get("languages", []) and re.search(
        r"\bnicht\s+in\s+deutscher\s+Übersetzung\b", fields.get("Zusatzinformation", ""), re.IGNORECASE
    ):
        metadata["review_reason"] = "Sprache nennt Deutsch, Zusatzinformation verneint eine deutsche Übersetzung."


def _release_fields(metadata: dict, sidebar: str) -> None:
    if matches := re.findall(r"(?m)^Frei zur (?:U/?DSE|DSE|UA)\s*$", sidebar):
        metadata["released_for_udse"] = True
        metadata["rights_note"] = "\n".join(
            dict.fromkeys([*metadata.get("rights_note", "").splitlines(), *(match.strip() for match in matches)])
        )


def _work_credits(metadata: dict, value: str) -> None:
    # Only role-labelled clauses are credits; free prose stays evidence.
    for clause in re.split(r"\s*/\s*|\n|(?<=[a-z])\.\s+(?=[A-Z])", value):
        if match := re.fullmatch(
            r"(?:Neufassung und )?(Songtexte|Liedtexte|Libretto|Musik)\s+von\s+([^/;]+)", clause.strip().rstrip(".")
        ):
            field = "composers" if match[1] == "Musik" else "lyricists"
            metadata[field] = list(dict.fromkeys([*metadata.get(field, []), *_names(match[2])]))
    if not metadata.get("based_on") and (
        match := re.search(
            r'\bnach\s+(?:dem\s+(Roman|Film)\s+)?[„"»]([^“"«]+)[“"«]\s+von\s+([^/;\n]+)',
            value,
            re.IGNORECASE,
        )
    ):
        metadata["based_on"] = {
            "title": match[2].strip(),
            "authors": _names(match[3]),
            **({"genre": "novel" if match[1].casefold() == "roman" else "film"} if match[1] else {}),
        }


def parse_detail(html: str, url: str) -> Work:
    """Extract work-specific fields only, never publisher contact or registration content."""
    url = work_url(url)
    tree = HTMLParser(html)
    sidebar, main = tree.css_first("#linkespalte"), tree.css_first("#hauptspalte")
    if sidebar is None or main is None:
        raise ValueError(f"Missing theatertexte work columns: {url}")
    title = _text(sidebar.css_first('span[style*="font-size:22px"]'))
    if not title:
        raise ValueError(f"Missing theatertexte work title: {url}")
    fields = _fields(sidebar)
    query = parse_qs(urlsplit(url).query)
    identifier = f"{query['verlag_id'][0]}:{query['wid'][0]}"
    metadata: dict = {
        "title": title,
        "url": url,
        "external_id": identifier,
    }
    _creator_fields(metadata, sidebar)
    _detail_fields(metadata, sidebar, main)
    _sidebar_tags(metadata, fields)
    _credit_fields(metadata, fields)
    _release_fields(metadata, sidebar.text(separator="\n", strip=True))
    if metadata.get("original_title") and not (metadata.get("translators") or metadata.get("adapters")):
        metadata["subtitle"] = f"({metadata.pop('original_title')})"
    if len(metadata.get("authors", [])) > 1 and not (metadata.get("translators") or metadata.get("adapters")):
        description = metadata.get("description", "")
        if re.search(r"\b(?:übersetz\w*|bearbeit\w*|textfassung\w*)", description, re.IGNORECASE):
            metadata["review_reason"] = (
                "Mehrere Autoren; Beschreibung nennt Übersetzung oder Bearbeitung. Rollen prüfen."
            )
    history = [line.strip() for line in fields.get("Aufführungsgeschichte", "").splitlines() if line.strip()]
    publisher = _publisher(main)
    metadata["source_metadata"] = {
        "publisher": publisher,
        "performance_history": history,
        "sidebar": sidebar.text(separator="\n", strip=True).strip(),
        "fields": fields,
    }
    publisher_link = next(
        (node.attributes.get("href") for node in main.css("a[href]") if _text(node) == "Werk auf Homepage des Verlags"),
        None,
    )
    work = Work(
        text=PublisherText.model_validate(metadata),
        publisher=publisher,
        publisher_url=publisher_link,
        performance_history=history,
    )
    serialized = " ".join(work.model_dump_json().casefold().replace("\\n", " ").split())
    if any(value in serialized for value in ("nutzer registrieren", "verlagsportrait", "bezugsbedingungen")):
        raise ValueError(f"Unexpected publisher or registration content in work data: {url}")
    return work


def _retained_fields(lines: list[str], fields: dict[str, str]) -> dict[str, str]:
    retained = fields
    fields = {}
    current = None
    values: list[str] = []
    for line in lines:
        label = line.endswith(":") and line[:-1].strip() in _SIDEBAR_FIELDS
        if label or line.startswith("Frei zur "):
            if current is not None:
                fields[current] = "\n".join(values)
            current, values = (line[:-1].strip() if label else None), []
        elif current is not None:
            values.append(line)
    if current is not None:
        fields[current] = "\n".join(values)
    return {**fields, **retained}


def reparse_work(work: Work) -> Work:
    """Recover new metadata from retained sidebar evidence without downloading again."""
    data = work.text.model_dump(mode="json", exclude_none=True)
    evidence = data.get("source_metadata", {})
    if not evidence.get("sidebar") and not evidence.get("fields"):
        return work
    lines = [line.strip() for line in evidence.get("sidebar", "").splitlines() if line.strip()]
    fields = _retained_fields(lines, evidence.get("fields", {}))
    if work.text.title in lines:
        header = lines[: lines.index(work.text.title)]
        if any(re.search(_CREATOR_ROLE, line) for line in header):
            for role in ("authors", "composers", "lyricists", "editors"):
                data[role] = []
            _creators(data, header)
    if "Sprechtheater" in lines and not data.get("genre"):
        data["genre"] = "play"
    if "Musiktheater" in lines:
        data["genre_labels"] = list(dict.fromkeys([*data.get("genre_labels", []), "Musiktheater"]))
    _sidebar_tags(data, fields)
    _credit_fields(data, fields)
    _release_fields(data, evidence.get("sidebar", ""))
    data["source_metadata"] = {**evidence, "fields": fields}
    return work.model_copy(update={"text": PublisherText.model_validate(data)})


def _path(directory: Path, url: str) -> Path:
    return directory / "works" / f"{digest(url)}.json"


class _SearchFetcher(Fetcher):
    async def _request(self, session: aiohttp.ClientSession, url: str) -> tuple[bytes, str] | str:
        if url != SEARCH:
            return await super()._request(session, url)
        fields = dict.fromkeys(
            [
                "autor",
                "komponist",
                "titel",
                "originaltitel",
                "uebersetzer",
                "bearbeiter",
                "synopse",
                "bereich",
                "ua_dse_de",
                "stoffrechte",
                "osp_sprache",
                "mundart",
                "Sprache",
                "verlag_id",
            ],
            "",
        )
        fields.update(
            damen_min="-1",
            damen_max="99",
            herren_min="-1",
            herren_max="99",
            darsteller_min="0",
            darsteller_max="0",
            dauer_min="0",
            dauer_max="0",
            alter="0",
        )
        async with session.post(url, data=fields, allow_redirects=False) as response:
            if response.status in REDIRECTS:
                return location(response, url)
            response.raise_for_status()
            return await self._read(response, url)


async def _catalogue_count(session: aiohttp.ClientSession) -> int:
    html = await _SearchFetcher(SITE).fetch(session, SEARCH)
    if not (match := re.search(r"(\d+)\s+Treffer", HTMLParser(html).text(separator=" ", strip=True))):
        raise ValueError("Missing theatertexte catalogue search count")
    return int(match[1])


async def download(directory: Path = DIRECTORY, *, limit: int | None = None, concurrency: int = 8) -> int:
    """Resume validated work snapshots; archive discovery never relies on the two-week feed."""
    if (limit is not None and limit < 1) or concurrency < 1:
        raise ValueError("Limit and concurrency must be positive")
    manifest_path = directory / "manifest.json"
    previous = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    last_success = previous.get("last_success")
    start = dt.date.fromisoformat(last_success).replace(day=1) if last_success else dt.date(1999, 1, 1)
    today = dt.date.today()
    manifest = {"last_success": last_success, "complete": False, "limit": limit}
    write_json(manifest_path, manifest)
    urls: dict[str, None] = {}
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=90),
        connector=aiohttp.TCPConnector(limit=concurrency),
        headers={"User-Agent": "TheatreDB-Theatertexte/1.0"},
        trust_env=True,
    ) as session:
        month = start
        while month <= today:
            page = await FETCHER.fetch(session, f"{LISTING}?archiv={month.year}-{month.month}")
            urls.update(dict.fromkeys(parse_listing(page)))
            if limit is not None and len(urls) >= limit:
                break
            month = dt.date(month.year + (month.month == 12), month.month % 12 + 1, 1)
        if limit is None and last_success is None:
            total = await _catalogue_count(session)
            if len(urls) != total:
                raise ValueError(f"Archive contains {len(urls)} unique works; catalogue search reports {total}")
        selected = list(urls)[:limit]

        async def work(url: str) -> None:
            path = _path(directory, url)
            if path.exists():
                cached = Work.model_validate_json(path.read_text(encoding="utf-8"))
                if cached.text.url != url:
                    raise ValueError(f"Work snapshot identity mismatch: {path}")
                return
            record = parse_detail(await FETCHER.fetch(session, url), url)
            write_json(path, record.model_dump(mode="json", exclude_none=True))

        with tqdm(total=len(selected), desc="Theatertexte", unit="work") as progress:
            await parallel(selected, work, concurrency, progress=progress)
    if limit is None:
        manifest.update(last_success=today.isoformat(), complete=True)
        write_json(manifest_path, manifest)
    return len(selected)


_MONTHS = {
    "januar": 1,
    "jan": 1,
    "jänner": 1,
    "februar": 2,
    "feb": 2,
    "märz": 3,
    "maerz": 3,
    "mär": 3,
    "april": 4,
    "apr": 4,
    "mai": 5,
    "juni": 6,
    "jun": 6,
    "juli": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "oktober": 10,
    "okt": 10,
    "november": 11,
    "nov": 11,
    "dezember": 12,
    "dez": 12,
}
_PERFORMANCE_DATE = re.compile(
    r"(?<![\d./-])(?:"
    r"\d{1,2}\.\s*\d{1,2}\.\s*\d{4}"
    r"|\d{4}-\d{2}(?:-\d{2})?"
    rf"|(?:\d{{1,2}}\.\s*)?(?:{'|'.join(_MONTHS)})\.?\s+\d{{4}}"
    r"|\d{1,2}\.\s*\d{4}"
    r"|[12]\d{3})(?![\d/-])",
    re.IGNORECASE,
)


def _performance_date(value: str) -> str:
    if re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value):
        parsed, precision = parse_date(value)
    else:
        if match := re.fullmatch(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", value):
            iso = f"{int(match[3]):04d}-{int(match[2]):02d}-{int(match[1]):02d}"
        elif match := re.fullmatch(r"(\d{1,2})\.\s*(\d{4})", value):
            iso = f"{int(match[2]):04d}-{int(match[1]):02d}"
        else:
            match = re.fullmatch(r"(?:(\d{1,2})\.\s*)?([^\d.]+)\.?\s+(\d{4})", value)
            if match is None:
                raise ValueError(f"Unrecognized performance date: {value}")
            iso = f"{int(match[3]):04d}-{_MONTHS[match[2].strip().casefold()]:02d}"
            if match[1]:
                iso += f"-{int(match[1]):02d}"
        parsed, precision = parse_date(iso)
    return parsed.isoformat()[: {"year": 4, "month": 7, "day": 10}[precision]]


def parse_performance(line: str) -> dict | None:
    """Keep explicit premiere date precision; retain ambiguous entries as source evidence."""
    match = re.match(
        rf"^(?:({_PERFORMANCE_KIND})\b(?:\s*\([^)]*\))?[:\s]+)+(.+)$",
        line,
        re.IGNORECASE,
    )
    if not match:
        return None
    tag = "UA" if match[1].casefold() in {"ua", "u", "uraufführung"} else match[1].upper()
    content = match[2]
    dates = list(_PERFORMANCE_DATE.finditer(content))
    if len(dates) != 1:
        return None
    try:
        date = _performance_date(dates[0][0])
    except ValueError:
        return None
    before = re.sub(r"\b(?:am|im|vom)\s*$", "", content[: dates[0].start()], flags=re.IGNORECASE)
    venue = (before + " " + content[dates[0].end() :]).strip(" ,.")
    director = None
    if direction := re.search(r"\b(?:R|Regie)\s*:\s*(.+?)\)?$", venue, re.IGNORECASE):
        director = direction[1].strip()
        venue = venue[: direction.start()].rstrip(" ,.;(")
    venue, credits = _performance_credits(venue)
    director = next((credit["name"] for credit in credits if credit["role"] == "director"), director)
    if not venue or re.search(rf"\b(?:{_PERFORMANCE_KIND}|R|Regie)\s*:", venue, re.IGNORECASE):
        return None
    result = {"premiere": date, "organization": venue, "director": director, "tags": [tag]}
    if others := [credit for credit in credits if credit["role"] != "director"]:
        result["credits"] = others
    if len(date) < 10:
        result["premiere_precision"] = "year" if len(date) == 4 else "month"
    city, separator, name = venue.partition(",")
    venue_word = r"theater|théâtre|theatre|schauspiel|bühne|oper"
    # shortcut: split city-first entries only with a recognizable venue name; extend for other formats when needed.
    if separator and re.search(venue_word, name, re.IGNORECASE) and not re.search(venue_word, city, re.IGNORECASE):
        result.update(organization=name.strip(), address_locality=city.strip())
    return result


def _performance_credits(venue: str) -> tuple[str, list[dict[str, str]]]:
    parts = re.split(r"\s*·\s*", venue)
    credits = []
    labelled = False
    for part in parts[1:]:
        if match := re.fullmatch(r"(.+),\s*(Regie|Ausstattung|Bühnenbild|Kostüme|Musikalische Leitung|Leitung)", part):
            labelled = True
            if role := known_person_type(match[2]):
                credits.append({"name": match[1].strip(), "role": role})
    if labelled:
        venue = parts[0].strip()
    return venue, credits


def _performance_people(session: Session, source: Source, performance: dict, key: str, url: str) -> dict:
    credits = list(performance.get("credits", []))
    context: dict = {}
    if director := performance["director"]:
        credits.insert(0, {"name": director, "role": "director"})
        context["directors"] = [director]
    for credit in credits:
        suffix = ":director" if credit["role"] == "director" else ":" + credit["role"] + ":" + digest(credit["name"])
        credit_key = key + suffix
        person = propose_record(
            EntityType.PERSON,
            {"name": credit["name"], "type": [credit["role"]]},
            source_id=source.id,
            record_key=credit_key,
            external_id=credit_key,
            context={"evidence_url": url},
            session=session,
        )
        context.setdefault("credits", []).append({"case_id": str(person.id), "role": credit["role"]})
    return context


def _performance_proposals(
    session: Session,
    source: Source,
    work: Work,
    text: Text | ReconciliationCase,
    organizations: dict[str, list[Organization]],
    mappings: dict[str, Organization],
    performance_keys: set[str],
) -> int:
    count = 0
    lines = []
    for line in work.performance_history:
        if lines and re.match(r"^(?:R|Regie):", line, re.IGNORECASE):
            lines[-1] += ", " + line
        else:
            lines.append(line)
    for line in (
        entry
        for history_line in lines
        for entry in re.split(rf"\s*[/;,.-]\s*(?={_PERFORMANCE_KIND}:)", history_line, flags=re.IGNORECASE)
    ):
        performance = parse_performance(line)
        if performance is None:
            if re.match(rf"^{_PERFORMANCE_KIND}\b", line, re.IGNORECASE):
                LOG.warning("Unparsed performance history at %s: %s", work.text.url, line)
            continue
        key = "performance:" + digest([work.text.url, line])
        if key in performance_keys:
            count += 1
            continue
        context: dict = {"performance_history": line, "evidence_url": work.text.url}
        incoming = {
            "name": work.text.title,
            "premiere": performance["premiere"],
            "tags": performance["tags"],
            "url": work.text.url,
            **(
                {"premiere_precision": performance["premiere_precision"]} if "premiere_precision" in performance else {}
            ),
        }
        if isinstance(text, Text):
            context["text_ids"] = [str(text.id)]
        else:
            context["dependencies"] = [{"case_id": str(text.id), "field": "text_id"}]
        city = performance.get("address_locality")
        mapped = mappings.get(organization_key(performance["organization"], city))
        matches = (
            [mapped]
            if mapped
            else [
                org
                for org in organizations.get(normalize(performance["organization"]), [])
                if not city or not org.address_locality or normalize(org.address_locality) == normalize(city)
            ]
        )
        if len(matches) == 1:
            incoming["organization_id"] = str(matches[0].id)
        else:
            organization = organization_case(
                session,
                source.id,
                {"name": performance["organization"], **({"address_locality": city} if city else {})},
                work.text.url,
            )
            context.setdefault("dependencies", []).append({"case_id": str(organization.id), "field": "organization_id"})
        context.update(_performance_people(session, source, performance, key, work.text.url))
        propose_record(
            EntityType.PRODUCTION,
            incoming,
            source_id=source.id,
            record_key=key,
            external_id=key,
            context=context,
            reason="Theatertexte Aufführungsgeschichte",
            session=session,
        )
        performance_keys.add(key)
        count += 1
    return count


def _rowohlt_links(session: Session, works: list[Work]) -> tuple[list[SourceRecord | None], dict[int, set[uuid.UUID]]]:
    sources = session.exec(select(Source).where(col(Source.name).in_(["Rowohlt", "Rowohlt Theater Verlag"]))).all()
    links: list[SourceRecord | None] = []
    blocked: dict[int, set[uuid.UUID]] = {}
    for index, work in enumerate(works):
        if not work.publisher_url or publisher_name(work.publisher) != "Rowohlt":
            links.append(None)
            continue
        reference = PublisherText(title=work.text.title, url=work.publisher_url)
        records = [record for source in sources if (record := _source_record(session, source.id, reference))]
        targets = {resolve_id(session, EntityType.TEXT, record.entity_id) for record in records}
        if len(targets) > 1:
            ordered = sorted(targets)
            for duplicate in ordered[1:]:
                queue_duplicate(
                    EntityType.TEXT,
                    ordered[0],
                    duplicate,
                    reason="Theatertexte: gleicher Rowohlt-Verlagslink",
                    session=session,
                )
            blocked[index] = targets
        links.append(records[0] if records and index not in blocked else None)
    return links, blocked


def _record_work_publisher(
    session: Session,
    source: Source,
    work: Work,
    result: Text | ReconciliationCase,
    linked: SourceRecord | None,
    publishers: dict[str, Source],
) -> None:
    if not work.publisher_url:
        return
    name = "Rowohlt" if publisher_name(work.publisher) == "Rowohlt" else work.publisher
    publisher = publishers.get(name) or session.exec(select(Source).where(Source.name == name)).first()
    if name == "Rowohlt" and publisher is not None:
        current = _source_record(session, publisher.id, PublisherText(title=work.text.title, url=work.publisher_url))
        if current:
            if linked and resolve_id(session, EntityType.TEXT, linked.entity_id) != resolve_id(
                session, EntityType.TEXT, current.entity_id
            ):
                queue_duplicate(
                    EntityType.TEXT,
                    linked.entity_id,
                    current.entity_id,
                    reason="Theatertexte: gleicher Rowohlt-Verlagslink",
                    session=session,
                )
                return
            linked = current
    own = _source_record(session, source.id, work.text)
    own_id = resolve_id(session, EntityType.TEXT, own.entity_id) if own else None
    linked_id = resolve_id(session, EntityType.TEXT, linked.entity_id) if linked else None
    if own_id and linked_id and own_id != linked_id:
        queue_duplicate(
            EntityType.TEXT,
            own_id,
            linked_id,
            reason="Theatertexte: gleicher Rowohlt-Verlagslink",
            session=session,
        )
        return
    if publisher is None:
        parts = urlsplit(work.publisher_url)
        publisher = Source(name=name, base_url=f"{parts.scheme}://{parts.netloc}/")
        session.add(publisher)
        session.flush()
    publishers[name] = publisher
    observation = {
        "source_id": str(publisher.id),
        "title": work.text.title,
        "url": work.publisher_url,
        **({"original_title": work.text.original_title} if work.text.original_title else {}),
    }
    if isinstance(result, Text):
        save_publisher_observation(session, result, observation)
    else:
        existing = result.context.get("publisher_observations", [])
        if observation not in existing:
            result.context = {**result.context, "publisher_observations": [*existing, observation]}
            session.add(result)


def import_works(session: Session, works: list[Work]) -> tuple[int, int]:
    """Import texts through publisher reconciliation and queue performance-history proposals."""
    if not works:
        raise ValueError("No theatertexte work snapshots found")
    works = [reparse_work(work) for work in works]
    observations = [work.text.model_dump(mode="json", exclude_none=True) for work in works]
    linked_records, blocked = _rowohlt_links(session, works)
    for index in blocked:
        observations[index]["review_reason"] = "Rowohlt-Verlagslink verweist auf mehrere Texte; bitte prüfen."
    failed: set[int] = set()

    def on_error(index: int, error: ValueError) -> None:
        failed.add(index)
        work = works[index]
        LOG.error("Skipping Theatertexte work %r (%s): %s", work.text.title, work.text.url, error)

    with tqdm(total=len(works), desc="Theatertexte import", unit="work") as progress:
        results = ingest_text_metadata(
            session,
            "theatertexte.de",
            observations,
            progress=progress,
            on_error=on_error,
            linked_records=linked_records,
        )
    imported_works = [(index, work) for index, work in enumerate(works) if index not in failed]
    source = session.exec(select(Source).where(Source.name == "theatertexte.de")).one()
    mappings = organization_mappings(session, source.id)
    performance_keys = {
        key
        for key in session.exec(
            select(ReconciliationCase.record_key).where(
                ReconciliationCase.source_id == source.id,
                ReconciliationCase.entity_type == EntityType.PRODUCTION,
            )
        )
        if key is not None
    }
    organizations: dict[str, list[Organization]] = {}
    for organization in session.exec(select(Organization)):
        organizations.setdefault(normalize(organization.name), []).append(organization)
    publishers: dict[str, Source] = {}
    performance_count = 0
    for (index, work), result in tqdm(
        zip(imported_works, results, strict=True),
        total=len(results),
        desc="Theatertexte performances",
        unit="work",
    ):
        if index in blocked and isinstance(result, ReconciliationCase):
            result.context = {
                **result.context,
                "candidate_ids": sorted(
                    set(result.context.get("candidate_ids", [])) | {str(identity) for identity in blocked[index]}
                ),
            }
            session.add(result)
        elif index not in blocked:
            _record_work_publisher(session, source, work, result, linked_records[index], publishers)
        performance_count += _performance_proposals(
            session, source, work, result, organizations, mappings, performance_keys
        )
    return len(results), performance_count


def main(argv: list[str] | None = None) -> None:
    """Download a resumable archive or import its validated snapshots."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download")
    downloader.add_argument("--directory", type=Path, default=DIRECTORY)
    downloader.add_argument("--limit", type=int)
    downloader.add_argument("--concurrency", type=int, default=8)
    importer = commands.add_parser("import")
    importer.add_argument("--directory", type=Path, default=DIRECTORY)
    args = parser.parse_args(argv)
    if args.command == "download":
        count = asyncio.run(download(args.directory, limit=args.limit, concurrency=args.concurrency))
        print(f"Downloaded {count} theatertexte observations to {args.directory}")
    else:
        from backend.user_management import _get_engine, init_db  # ruff: ignore[import-outside-top-level]

        paths = sorted((args.directory / "works").glob("*.json"))
        works = []
        for path in tqdm(paths, desc="Theatertexte snapshots", unit="work"):
            try:
                works.append(Work.model_validate_json(path.read_text(encoding="utf-8")))
            except ValueError as error:
                LOG.error("Skipping invalid Theatertexte snapshot %s: %s", path, error)
        if not works:
            raise ValueError("No theatertexte work snapshots found")
        init_db()
        with Session(_get_engine()) as session:
            texts, performances = import_works(session, works)
            print("Committing Theatertexte import...", flush=True)
            session.commit()
        print(
            f"Imported {texts} texts; queued {performances} performance proposals; skipped {len(paths) - texts} works"
        )


if __name__ == "__main__":
    main()
