# TheatreDB

TheatreDB is a searchable archive of theatres, productions, people and dramatic
texts. Records keep their sources, and uncertain import matches go to editorial
review.

## What you can do

- Browse and search linked theatre, production, person and text records.
- Explore credits, text versions, source records and theatre programmes.
- Save a private reading and theatre diary, ratings and lists after signing in.
- Review imported data and manage the shared catalogue as an administrator.
- Use the public read-only API and Open Repertoire exports.
- Filter text-related productions by premiere date. Premiere dates are not
  confirmed performance dates.
- Use the focus switch for Schauspiel, Performance and youth productions,
  excluding Oper/Operette. Related people, theatres and texts appear only when
  linked to matching productions; untagged productions stay hidden. The switch
  changes the view, not stored data.

## Run locally

Create a root `.env` with PostgreSQL credentials:

```dotenv
POSTGRES_USER=theaterdb
POSTGRES_PASSWORD=replace-this
POSTGRES_DB=theaterdb
```

Install dependencies, start the database, apply migrations and launch the app:

```bash
uv sync --all-groups
docker compose up -d --wait db
uv run python -m backend.db migrate
uv run python -m frontend.dev
```

Open <http://localhost:8501>. Sign-in needs local OIDC settings; see
[development](specs/development.md#sign-in-and-development-access). For the
full Docker app and worker, see the [crawler guide](backend/crawling/README.md).

## Import data

Each source has its own command and permissions. The common workflow is to
download or scrape a local snapshot, then validate and import it. Ambiguous
matches go to the review queues; no single command runs every importer.
See the [importer table and commands](backend/ingestion/README.md).

## Documentation

- [Product behavior](specs/specification.md)
- [Data quality](specs/data-quality.md)
- [Personal library](specs/user-library.md)
- [Importers](backend/ingestion/README.md)
- [Managed crawls](backend/crawling/README.md)
- [Development and deployment](specs/development.md)
- [Open Repertoire](specs/open-repertoire.md)
