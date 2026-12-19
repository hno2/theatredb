# Background crawls

Manage crawls in **Verwaltung → Quellen → Crawler**. A separate worker fetches
pages, validates extracted data and submits changed records through the existing
theatre-import or review workflow. For behavior and data guarantees, see the
[product specification](../../specs/specification.md).

## Run

For local development, start PostgreSQL and the app as described in the
[repository README](../../README.md), then run the worker in another terminal:

```bash
uv run python -m backend.crawling.worker
```

For Docker, create the external `web` network once if it does not exist, then
start the app and worker:

```bash
# Run once, only if the network is missing:
docker network create web
docker compose up -d --build
```

View worker logs with `docker compose logs -f crawl-worker`. App and worker
initialize the PostgreSQL queue schema automatically. SQLite is supported for
tests only.

Existing queue schemas are not automatically upgraded. When upgrading to
Procrastinate 3.12, apply its packaged `03.12.00` pre-migrations in order;
the index migration must run outside a transaction. The post-migrations remove
older APIs and must wait until all old workers and clients have stopped.
Restart the worker after upgrading. Existing queued jobs must be preserved.

## Configure

- **Theater (YAML):** use a bundled scraper config and select an existing theatre.
- **Other source (JSON):** define listing URLs, selectors and fields for generic
  review proposals under **Datenabgleich & Duplikate → Andere Quellen & gemeldete
  Duplikate**. Config is data; it cannot run Python or shell commands.

Minimal generic-source config:

```json
{
  "kind": "records",
  "base_url": "https://example.org",
  "listing": {
    "urls": ["https://example.org/people"],
    "selector": "a.person",
    "include": "/people/"
  },
  "entity_type": "person",
  "fields": {
    "name": {"selector": "h1", "required": true}
  }
}
```

Listing URLs must stay on the configured origin. Crawls use the shared
transport in `http.py` (also used by the CLI downloaders) plus a conditional
`CrawlPage` cache and checkpoints. Selectors and fields are
validated before a run; relationship fields need a dedicated adapter. Respect
source permissions and robots policies. Artifacts are stored under
`data/crawls/` locally and in the `crawl-data` Docker volume.

The editor is an internal, administrator-managed tool, not a public config API.
Saving validates the definition and can enable it immediately. Starting a
bounded crawl is not a dry run: accepted records still follow the production
import/review rules. Generated configs are not currently supported. Any future
self-service authoring must stage an inactive draft, validate it against the
staged schema, show a diff and preview to an authorized reviewer, and require
explicit approval before activation; failed validation must not change the
active definition.

### Daily Karlsruhe refresh

Save the current bundled `karlsruhe` YAML as an enabled theatre crawler for
Badisches Staatstheater Karlsruhe. Existing saved definitions are frozen copies:
reselect/re-save the bundled config once when upgrading from the old
Schauspiel-only definition.

Restart the crawl worker after deploying this change. Its Procrastinate periodic
task queues enabled Karlsruhe adapters daily at **05:00 UTC**, with full programme
and calendar coverage and without biography downloads. The worker must stay
running. A source lock and the existing active-run constraint prevent overlapping
crawls; a full run already queued that UTC day suppresses another daily run.
Disabled sources and other adapters are not scheduled. Daily jobs use the same
HTTP cache, atomic import, review cases and audited writes as manual runs.
No separate cron service or external automation is needed.

The [ingestion guide](../ingestion/README.md#karlsruhe-season-programme-and-performances)
documents cancellation/change evidence, season entries and date replacement.

## Test

```bash
uv run --all-groups pytest -q tests/test_crawling.py
THEATERDB_TEST_POSTGRES=1 uv run --all-groups pytest -q tests/test_crawling.py
```

The second command requires PostgreSQL credentials with `CREATEDB`; it creates
and removes a disposable test database.
