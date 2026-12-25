"""Read-only HTTP access to the public archive."""

import datetime as dt
from collections.abc import Awaitable, Callable
from itertools import starmap
from pathlib import Path as FilePath
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, tuple_
from sqlmodel import SQLModel, col, select

from backend.entity_management import (
    CatalogModel,
    EntityNotFoundError,
    catalog_page,
    get_entity_graph,
    get_organization_profile,
    get_people_productions,
)
from backend.language_detection import LanguageRequest, LanguageSuggestion, detect_language, require_internal_token
from backend.models import Organization, Person, Production, Text
from backend.orif import ORIF_MEDIA_TYPE, orif_document
from backend.scd2 import SCD2History
from backend.search import SearchError
from backend.user_management import get_session

EntityId = Annotated[UUID, Path(description="Current or merged entity UUID.")]
NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Entity not found"}}
RATE_LIMITED: dict[int | str, dict[str, Any]] = {
    429: {"description": "Public request limit exceeded; retry after a short delay."}
}
ORIF_STANDARD_URL = "https://buehnenverein.github.io/open-repertoire/"
PUBLIC_SITE = FilePath(__file__).resolve().parents[1] / "frontend" / "static" / "site"


class CatalogPage(SQLModel):
    """A public catalog page and its total matching count."""

    items: list[dict[str, Any]]
    total: int


class ORIFPage(SQLModel):
    """A bounded page of complete organization ORIF snapshots."""

    items: list[dict[str, Any]]
    next_cursor: UUID | None


def _catalog_router(model: CatalogModel) -> APIRouter:
    router = APIRouter(responses=RATE_LIMITED)

    @router.get("", response_model=CatalogPage)
    def read_catalog(
        q: Annotated[
            str, Query(description="Search by the archive's public fields; an empty query lists all records.")
        ] = "",
        limit: Annotated[int, Query(ge=1, le=100, description="Maximum number of records to return (1-100).")] = 12,
        offset: Annotated[int, Query(ge=0, description="Number of matching records to skip.")] = 0,
    ) -> CatalogPage:
        """List or search public records. Results include ``items`` and the total matching count."""
        try:
            items, total = catalog_page(model, q, [], limit=limit, offset=offset)
        except SearchError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return CatalogPage(items=items, total=total)

    @router.get("/{entity_id}", responses=NOT_FOUND)
    def read_entity(entity_id: EntityId) -> dict[str, Any]:
        """Get a public entity with its available relationships and source links.

        Merged identifiers resolve to the surviving entity. Internal reviewer
        identities and private user data are not included.
        """
        try:
            return get_entity_graph(model, str(entity_id))
        except EntityNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    return router


app = FastAPI(
    title="TheatreDB public API",
    version="0.1.0",
    description="""Read-only access to TheatreDB's public theatre archive.

Use the resource endpoints to search organizations, productions, people, and
texts, or fetch a record by its UUID. Search and entity responses contain only
public archive data. Unknown entities return `404`; invalid query parameters
return `422`.

The ORIF endpoints export **Open Repertoire Interchange Format (ORIF) v2**
documents. Organization and production routes return one theatre document;
person routes return one document per theatre. ORIF responses use
`application/ld+json`. The organization bulk feed returns JSON pages of full
snapshots; it is not a change log.

The service is read-only. Successful public GET responses are cacheable for 60
seconds; errors are not cacheable. The deployment's Traefik proxy allows up to
120 requests per minute per client address with a burst of 30; excess requests
receive `429`. See the endpoint descriptions for pagination, response shapes,
and consistency guarantees.
""",
    openapi_tags=[
        {"name": "organizations", "description": "Public theatre organization search and entity details."},
        {"name": "productions", "description": "Public production search and entity details."},
        {"name": "people", "description": "Public person search and entity details."},
        {"name": "texts", "description": "Public work/text search and entity details."},
        {
            "name": "open-repertoire",
            "description": "Read-only ORIF v2 exports. See the official standard linked below.",
            "externalDocs": {"description": "Official Open Repertoire v2 standard", "url": ORIF_STANDARD_URL},
        },
    ],
)


@app.middleware("http")
async def cache_public_api_responses(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Cache successful public GET responses briefly; never cache API errors."""
    response = await call_next(request)
    if request.method == "GET" and request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = (
            "public, max-age=60, stale-while-revalidate=300" if response.status_code == 200 else "no-store"
        )
    elif request.method in {"GET", "HEAD"} and request.url.path in {"/", "/datenschutz", "/datenschutz/"}:
        response.headers["Cache-Control"] = (
            "public, max-age=300, s-maxage=300, stale-while-revalidate=60"
            if response.status_code == 200
            else "no-store"
        )
    return response


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
def public_homepage() -> FileResponse:
    """Serve the public landing page without starting a Streamlit session."""
    return FileResponse(PUBLIC_SITE / "index.html")


@app.api_route("/datenschutz", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/datenschutz/", methods=["GET", "HEAD"], include_in_schema=False)
def public_privacy_policy() -> FileResponse:
    """Serve the dedicated, crawler-readable privacy policy."""
    return FileResponse(PUBLIC_SITE / "datenschutz.html")


@app.post("/internal/language", include_in_schema=False, dependencies=[Depends(require_internal_token)])
def suggest_language(request: LanguageRequest) -> list[LanguageSuggestion]:
    """Classify a title for the internal editor."""
    return detect_language(request.title)


for resource, model in (
    ("organizations", Organization),
    ("productions", Production),
    ("people", Person),
    ("texts", Text),
):
    app.include_router(_catalog_router(model), prefix=f"/api/{resource}", tags=[resource])


class ORIFResponse(JSONResponse):
    """JSON-LD response for Open Repertoire documents."""

    media_type = ORIF_MEDIA_TYPE


orif = APIRouter(
    tags=["open-repertoire"],
    default_response_class=ORIFResponse,
    responses={**NOT_FOUND, **RATE_LIMITED},
)


def _orif_document_with_history(organization: dict, productions: list[dict]) -> dict[str, Any]:
    """Attach the latest public entity-history timestamps before building an ORIF snapshot."""
    entities: list[tuple[str, dict[str, Any]]] = [("organization", organization)]
    for production in productions:
        entities.append(("production", production))
        entities.extend(
            ("text", text)
            for text in production.get("texts") or ([production["text"]] if production.get("text") else [])
        )
    identities = list(dict.fromkeys((kind, str(entity["id"])) for kind, entity in entities))
    modified: dict[tuple[str, str], dt.datetime] = {}
    if identities:
        with get_session() as session:
            modified = {
                (kind, entity_id): timestamp
                for kind, entity_id, timestamp in session.exec(
                    select(
                        SCD2History.entity_name,
                        SCD2History.entity_id,
                        func.max(SCD2History.valid_from),
                    )
                    .where(
                        tuple_(SCD2History.entity_name, SCD2History.entity_id).in_(identities),
                        SCD2History.is_current,
                        SCD2History.operation == "update",
                    )
                    .group_by(SCD2History.entity_name, SCD2History.entity_id)
                )
            }

    def with_timestamp(kind: str, entity: dict[str, Any]) -> dict[str, Any]:
        timestamp = modified.get((kind, str(entity["id"])))
        if timestamp is not None and timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=dt.UTC)
        return {**entity, "date_modified": timestamp}

    organization = with_timestamp("organization", organization)
    dated_productions = []
    for row in productions:
        production = with_timestamp("production", row)
        if texts := production.get("texts"):
            production["texts"] = [with_timestamp("text", text) for text in texts]
        elif text := production.get("text"):
            production["text"] = with_timestamp("text", text)
        dated_productions.append(production)
    return orif_document(organization, dated_productions)


def _orif_documents_with_history(productions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group productions by theatre and attach their current modification timestamps."""
    grouped: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for production in productions:
        if organization := production.get("organization"):
            grouped.setdefault(str(organization["id"]), (organization, []))[1].append(production)
    return list(starmap(_orif_document_with_history, grouped.values()))


@orif.get(
    "/orif/organizations",
    response_model=ORIFPage,
    response_class=JSONResponse,
    summary="Page through theatre ORIF exports",
    description="""Return up to 25 complete ORIF v2 documents, ordered by organization UUID.

Pass the previous page's `next_cursor` as `after` to continue. A null cursor
means the feed has ended. Each item is a current full snapshot, not a patch.
Pages are not a single database snapshot; edits or removals between requests
are not represented as a consistent change stream. Rescan to reconcile
deletions.""",
)
def read_organizations_orif_page(
    limit: Annotated[int, Query(ge=1, le=25, description="Page size (1-25). Defaults to 10.")] = 10,
    after: Annotated[
        UUID | None, Query(description="Return organizations with UUIDs greater than this cursor.")
    ] = None,
) -> ORIFPage:
    """Return a UUID-ordered page of complete organization ORIF snapshots."""
    statement = select(Organization.id).order_by(col(Organization.id)).limit(limit + 1)
    if after is not None:
        statement = statement.where(col(Organization.id) > after)
    with get_session() as session:
        organization_ids = list(session.exec(statement))

    has_more = len(organization_ids) > limit
    items = []
    for organization_id in organization_ids[:limit]:
        profile = get_organization_profile(str(organization_id))
        items.append(_orif_document_with_history(profile, profile["productions"]))
    return ORIFPage(items=items, next_cursor=organization_ids[limit - 1] if has_more else None)


def _graph(model: CatalogModel, entity_id: UUID, max_depth: int = 3) -> dict[str, Any]:
    try:
        return get_entity_graph(model, str(entity_id), max_depth=max_depth)
    except EntityNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@orif.get(
    "/organizations/{entity_id}/orif",
    summary="Export one theatre and its productions",
    description="Returns a complete ORIF v2 document with the theatre and its public productions.",
)
def read_organization_orif(entity_id: EntityId) -> dict[str, Any]:
    """Export a theatre and all its productions as one Open Repertoire (ORIF v2) document."""
    try:
        profile = get_organization_profile(str(entity_id))
    except EntityNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return _orif_document_with_history(profile, profile["productions"])


@orif.get(
    "/productions/{entity_id}/orif",
    summary="Export one production",
    description="""Returns one ORIF v2 document containing the production and its theatre.

Productions without an associated theatre cannot be represented in ORIF and
return `404`. The response uses `application/ld+json`.""",
)
def read_production_orif(entity_id: EntityId) -> dict[str, Any]:
    """Export one production, wrapped in its theatre's Open Repertoire (ORIF v2) document."""
    production = _graph(Production, entity_id)
    if not (organization := production.get("organization")):
        raise HTTPException(status_code=404, detail="Production has no theatre; ORIF requires an organization")
    return _orif_document_with_history(organization, [production])


@orif.get(
    "/people/{entity_id}/orif",
    summary="Export a person's theatre productions",
    description="""Returns an array with one ORIF v2 document per theatre in which the person has a production credit.

An empty array means no exportable productions were found. Productions without
a theatre are omitted. Each document uses `application/ld+json` semantics.""",
)
def read_person_orif(entity_id: EntityId) -> list[dict[str, Any]]:
    """Export a person's productions as Open Repertoire (ORIF v2) documents, one per theatre."""
    person = _graph(Person, entity_id, max_depth=0)
    return _orif_documents_with_history(get_people_productions([str(person["id"])]))


app.include_router(orif, prefix="/api")
