# TheatreDB

TheatreDB helps research theatres, productions, people, texts, and their sources.

## Run locally

Add database settings to a root-level `.env` file:

```dotenv
POSTGRES_USER=theaterdb
POSTGRES_PASSWORD=replace-this
POSTGRES_DB=theaterdb
# Local only: act as admin without SSO (see specs/development.md)
THEATERDB_DEV_AUTH=1
# Local only: restart the app when backend or frontend Python files change
THEATERDB_DEV_RELOAD=1
```

Install project dependencies, start PostgreSQL, then start the app:

**Existing PostgreSQL 18 databases must be upgraded first.** Changing the Docker
image does not upgrade its data files. Follow the
[major-version upgrade guidance](specs/development.md#postgresql-major-version-upgrade)
before running these commands against an existing `db_data` directory.

```bash
uv sync --all-groups
docker compose up -d --wait db
uv run python -m backend.db migrate
uv run python -m frontend.dev
```

Open <http://localhost:8501>.
The launcher reads `THEATERDB_DEV_RELOAD` from `.env`. With `1`, Python edits
restart the whole app; in-memory session state resets. With `0` (the default),
it launches Streamlit normally.

The theatre catalog uses self-hosted MapLibre GL JS for viewport filtering.
Map tiles are fetched from CARTO. The map lists only theatres with coordinates
inside the visible area; `bbox=west,south,east,north` in the URL shares the
viewport alongside search and filter parameters. Map labels follow the sidebar
language when translations are available. To update the vendored map library,
change its version in `frontend/map_assets/package.json`, run `npm install --prefix frontend/map_assets`,
and copy `maplibre-gl.mjs`, `maplibre-gl-worker.mjs`, `maplibre-gl-shared.mjs`,
`maplibre-gl.css`, and `LICENSE.txt` from the package into `frontend/static/maplibre`.

To run the app and crawler worker in Docker instead:

```bash
docker network create web  # once, if the network does not exist
THEATERDB_COMMIT="$(git rev-parse HEAD)" docker compose up -d --build
```

Open <http://localhost:8501>. Stop Docker services with `docker compose down`.
The sidebar GitHub link shows the build commit; uncommitted changes are not
represented by that SHA. When building an image directly, pass
`--build-arg THEATERDB_COMMIT="$(git rev-parse HEAD)"` to `docker build`.
Without a build SHA, the link points to the repository and reports an unknown commit.

### Normalize existing people

After updating dependencies and applying pending migrations, preview name cleanup
and compatible duplicate merges:

```bash
uv sync --all-groups
uv run python -m backend.db migrate
uv run python -m backend.db normalize-people
```

Back up the database, inspect the reported groups, and pause imports/crawler workers
before applying:

```bash
uv run python -m backend.db normalize-people --apply
```

The default is read-only. `--apply` normalizes primary/secondary names and merges
matching people atomically, retaining secondary names, references, source records,
redirects, and history. Matching ignores case, accents, hyphens, and whitespace;
missing/expanded middle initials require an unambiguous shared production.
As with reviewed person merges, compatible works may also be consolidated.
Conflicting metadata or source IDs are reported and skipped. Ambiguous initial
matches remain separate for manual duplicate review. Greedy name equivalence can
still join different people with equivalent names; review the dry run carefully.
Standalone `Frei nach` placeholder people are listed under `removed` and deleted
only with `--apply`, together with their credits and source links. Productions,
texts, and valid people remain; deletion history is retained.

### Merge existing text-title variants

Theatre JSON and publisher imports share title matching that ignores leading
German/English articles, case, accents, punctuation, and spaces. For example,
`Ein Sommernachtstraum` matches `Sommer-Nachts Traum`, and `A Summernights Dream`
matches `The Summernights Dream`. German umlauts also match `ae/oe/ue` spellings,
and `ß` matches `ss`: `Der Sturm` matches `Sturm!`, and `Die Lücke` matches `Luecke`.
German/English quotation marks are ignored for matching; stored spellings stay intact.
Broader matches require identical, complete,
non-empty author identities; stored display titles and title variants are retained.

Preview equivalent-title duplicates already in the database:

```bash
uv run python -m backend.db normalize-texts
```

Back up the database, review the groups, and pause imports/crawler workers before applying:

```bash
uv run python -m backend.db normalize-texts --apply
```

The default is read-only. Applying merges is atomic and retains references, title
variants, source records, redirects, and audit history. Conflicting metadata/source
IDs, translators/adapters, languages, or source-work lineage are reported and skipped.
Author/title lookups are batched to stay within database parameter limits on large catalogs.
Different works by the same author can still have equivalent titles; inspect the dry run.

### Read-only API

After installing dependencies and applying database migrations as above, run:

```bash
uv run uvicorn backend.api:app --reload
```

Open <http://localhost:8000/docs> for the interactive API documentation.
The deployed API is available at <https://theater.simonklug.de/api/organizations>,
with documentation at <https://theater.simonklug.de/docs>.
The API uses the same database settings as the app; it does not create databases
or run migrations on startup.

- `GET /api/organizations`, `/api/productions`, `/api/people`, `/api/texts`:
  list or search with `q`, `limit` (default 12, maximum 100), and `offset`
  (default 0). Responses contain `items` and `total` matching records.
- `GET /api/{resource}/{uuid}`: get a public entity graph with relationships
  and source links. Merged IDs resolve to the surviving entity. Missing records
  return 404; invalid UUIDs or pagination parameters return 422.
- `GET /api/organizations/{uuid}/orif`, `/api/productions/{uuid}/orif`,
  `/api/people/{uuid}/orif`: export as
  [Open Repertoire](https://buehnenverein.github.io/open-repertoire/) v2
  (`application/ld+json`). People return one document per theatre. See
  [specs/open-repertoire.md](specs/open-repertoire.md).

Search and ranking reuse the public catalog helpers, including theatre context
for productions and alternative titles for texts. Production lists include
future and undated premieres. No UI filters or upcoming-preview exclusions are
applied. Internal reviewer identities are omitted from public organization data.

Only GET routes are available. The API is unauthenticated and intended for
public archive reads; it exposes no management, user, or crawler endpoints.

### Browse the archive

The **Entdecken** menu has separate pages for theatres, productions, people, and
texts. Search and filters can be shared as a URL, for example
`/produktionen?q=Hamlet&year_from=2012&year_to=2020`. The year filters refer to
founding, premiere, birth, or publication, respectively. The productions page
shows the next dated premieres first in a separate preview when no search or
filters are active; premieres shown there are left out of the list below.

Production results exclude premieres after today by default (undated entries
remain visible); the upcoming-premieres preview is unaffected. Use
`exclude_planned=false` to include future dates. Sort by `sort=Name` or
`sort=Premiere` (default newest first, names A-Z); `order=asc|desc` overrides
the direction. Widget changes keep the browser URL in sync.

Theatre listings show the city only if it is not already part of the name.
Full addresses still include the city.

Public Streamlit catalogs, suggestions and profile snapshots use bounded,
in-memory 30-second caches. Successful commits in the same app process invalidate
them immediately; crawler/API/SQL changes in other processes appear after at most
30 seconds on the next read. API and management entity reads remain uncached.
Personal library state and authentication are never shared through these caches.
Premiere-status caches also include today's UTC date. Hidden person tabs and
technical exports load only when opened.

Organization and production tags appear as pills. Their filters offer all stored
tags; selecting multiple tags matches any selected value. Organization tags are
independent of production tags and can be edited in organization management.

Administrators can use **Verwaltung → Übersicht** to see the latest theatre
import, publisher or Theapolis import, and successful crawl, plus open review
queues and organizations flagged for updates. Publisher and Theapolis history
starts when this feature is deployed; older imports cannot be reconstructed.
History records completed imports only. Theapolis commits batches, so a failed
run may have applied some changes even though it has no successful history entry.

Productions also carry a two-layer taxonomy: **Profil** (what it is: Sparte,
Premierenstatus, Arbeitsweise, Publikum, Kontext) and **Inhalt** (what it is
about: Thema, Handlungszeit, Schauplatz, Vorlage & Bezug). Each facet is a
filter (`tag_form=Tanz&tag_premiere=Uraufführung`); values within a facet match
any, facets combine with AND. Legacy tags map onto the vocabulary automatically;
after upgrading an existing database run once:

```bash
uv run python -m backend.taxonomy backfill
```

Production management edits assignments per facet. Manual choices always win
over source-mapped tags and survive re-imports and merges.
Mapped source values appear under their controlled facets, not in the production
catalog's **Schlagworte** filter; that filter is hidden when no unmapped keywords
remain. Backfill retains the original source tags, including production-card
pills. Production profiles show published taxonomy pills alongside unmapped
keywords; rejected assignments do not reappear as legacy pills.

## Docs

- [Production deployments](specs/development.md#production-deployments)
- [Sign-in and development access](specs/development.md#sign-in-and-development-access)
- [Product specification](specs/specification.md)
- [Personal library and sign-in](specs/user-library.md)
- [Design decisions](specs/design-decisions.md)
- [Development commands](specs/development.md)
- [Ingestion guide](backend/ingestion/README.md)
- [Crawler guide](backend/crawling/README.md)
# Public search

The **Search** page (`/suche`) searches theatres, productions, people and texts
from one line. Terms are ANDed across a production's title, theatre and location:
`Hamlet Karlsruhe`. Quote phrases, e.g. `"Prinz von Dänemark"`.
Explicit filters reuse catalog relationships and published taxonomy:
`theatre=Schaubühne & Hamlet`, `city=Karlsruhe`, `country=Deutschland`,
`tag=Schauspiel`, `genre=play`, `language=de`, `kind=production`.
Filtered results link to the existing catalogs; unknown filters produce an error.

PostgreSQL uses `pg_trgm` and versioned, deterministic `search_fold` expression
indexes (migration `0024`) for accents, German umlaut spellings and typo candidates.
This intentionally avoids immutable wrappers around the mutable `unaccent`
dictionary. Changing normalization requires rebuilding its indexes in a migration.
SQLite uses the same normalization with substring matching, without typo expansion.
Import/reconciliation identity matching is unchanged. Semantic search is not included.

Manual directory and picker searches use the same folding. PostgreSQL adds typo
candidates for terms of at least four characters, except terms containing `%`,
`_` or `/`; shorter terms use literal substring matching. Exact and substring
matches precede at most 200 typo-only candidates, with stable pagination.
Pickers remain limited to 50 results and require at least two characters where
previously required. Duplicate discovery retains its existing evidence and
similarity thresholds; import and automatic identity decisions are unchanged.

Migration `0024` requires permission to install `pg_trgm` (or an administrator
must install it beforehand). Its function does not use `unaccent` or a mutable
dictionary: it lowercases, decomposes Unicode with NFKD, removes combining
marks U+0300–U+036F, and folds `ß`/`ae`/`oe`/`ue`. Normalization changes require
a new migration and rebuilt indexes; PostgreSQL or collation/Unicode upgrades
that change folding likewise require reindexing all seven `ix_*_search_*`
indexes. Existing rows are indexed during migration; PostgreSQL maintains
the expression indexes on subsequent writes. Downgrade drops those indexes and
the function, but leaves the potentially shared `pg_trgm` extension installed.
