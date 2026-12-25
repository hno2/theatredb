# Development commands

Run commands from the repository root.

## UI translations

The language setting under **sidebar username → Einstellungen** (or **Einstellungen**
when signed out) is session-local and defaults to German. Gettext
messages use English source strings and the German catalog at
`frontend/locale/de/LC_MESSAGES/messages.po`. After editing the catalog, rebuild
and commit its runtime binary:

```bash
msgfmt --check -o frontend/locale/de/LC_MESSAGES/messages.mo frontend/locale/de/LC_MESSAGES/messages.po
```

The English UI translation is still incomplete; untranslated pages remain in
German. Text descriptions use their English data when available and otherwise
fall back to the original.

## Local app reload

Set `THEATERDB_ENV=development` in `.env`, then run:

```bash
uv run python -m frontend.dev
```

The development launcher watches Python files under `backend` and `frontend`
and restarts the entire Streamlit process on edits. Streamlit's own module
watcher is disabled in this mode: re-importing SQLModel models in the same
process would register tables twice. Restarts reset in-memory session state.
Schema changes still require migrations.

The development launcher binds to `127.0.0.1` by default. Streamlit flags can
be appended, for example `--server.port=8502`. With production or unset mode,
the launcher runs Streamlit normally. Environment variables override `.env`.
Docker and production keep their existing launch commands.

## Easy Edit

Administrators can use **Datenabgleich & Duplikate → Easy Edit** to extract
production proposals from pasted text. Set `AI_BASE_URL=http://127.0.0.1:8888/v1`,
`AI_API_KEY` to the server's configured key, and `AI_MODEL` to its model ID in
the crawl worker's environment (or ignored `.env`). Start the worker with
`uv run python -m backend.crawling.worker`; Docker Compose runs `crawl-worker`.
The endpoint is reached from the worker, so `127.0.0.1` inside Docker refers to
that container, not the host. For a model on the Mac host, set
`AI_WORKER_BASE_URL=http://host.docker.internal:8888/v1` when starting Compose;
otherwise the worker uses `AI_BASE_URL`. Restart the worker after changing its
environment. To disable thinking with Unsloth Studio, set
`AI_DISABLE_THINKING=1`; this sends the Unsloth-specific `enable_thinking: false`
on all AI requests. Leave it unset for providers that do not support it.
Easy Edit waits up to 15 minutes for a response. Do not commit credentials.
Easy Edit requires an AI provider that supports `response_format: json_schema`;
it validates the response again locally.

The configured service receives the pasted text; it and the resulting
proposals are retained in review records. The background task and its result
survive leaving the page; failures can be retried there. Check the editable extraction, then
choose the producing theatre and review each production comparison before
approval. Names are suggestions, not proof of identity. The source is recorded
as pasted text rather than an invented URL. Up to 30,000 characters and 20
productions are accepted per submission. Descriptions contain only the page's
production description, not reviews or date, location, contact, or people
details. Press quotations are not extracted. New proposals contain an
ORIF-shaped `production` and separate `evidence` for the theatre, venue, and
events without a source-provided UTC offset. They are incomplete review drafts,
not valid ORIF exchange documents; missing identifiers and URLs are not invented.
Existing proposals remain reviewable.

## Database

```bash
uv run python -m backend.db status
uv run python -m backend.db migrate
```

After changing models, generate and review a migration, then apply it:

```bash
uv run python -m backend.db revision -m "describe the change"
uv run python -m backend.db migrate
```

Back up before migrations. In Docker, run database commands with
`docker compose run --rm app python -m backend.db ...`.
Migration 0033 interprets existing naive merge-undo timestamps as UTC. If
database sessions previously used another timezone, review those values before
upgrading; the original timezone was not stored.

## Sign-in and development access

Browsing is public. Personal lists, ratings and visits need sign-in via
Streamlit's native OIDC (`st.login`). Configure a provider in the ignored
`.streamlit/secrets.toml`:

```toml
[auth]
redirect_uri = "http://localhost:8501/app/oauth2callback"
cookie_secret = "REPLACE_WITH_A_STRONG_RANDOM_SECRET"

[auth.google]
client_id = "REPLACE_WITH_CLIENT_ID"
client_secret = "REPLACE_WITH_CLIENT_SECRET"
server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"
```

For production, use a separate OIDC client, cookie secret and HTTPS redirect URI.
The Streamlit app is served under `/app`; keep the landing page at `/` and the
standalone privacy policy at `/datenschutz`. Set the production OIDC redirect
URI to `https://theater.simonklug.de/app/oauth2callback` and register that exact
URI with Google. Local Streamlit URLs use `http://localhost:8501/app/`.
Before the first release with this route layout, install the updated
`deploy-production` helper and `compose.production.yml` on the server; the
deployment workflow uses those operator-managed copies. Update the production
OIDC `redirect_uri` and Google's authorized redirect URI before enabling login
on the new path.
The production Compose override mounts `data/streamlit` from the production
checkout read-only at `/home/nonroot/.streamlit` in the app container, where
Streamlit reads its global secrets. Without a secrets file, browsing remains
available but sign-in is not configured. On the server, from the production
checkout, install a prepared secrets file readable only by the container user
(UID 999):

```bash
sudo install -d -m 700 -o 999 -g 999 data/streamlit
sudo install -m 600 -o 999 -g 999 /path/to/production-secrets.toml data/streamlit/secrets.toml
```

Keep both copies out of Git and restrict access to the source file too. Register
the exact production `redirect_uri` with the provider. Reinstall the updated
production Compose override on the server as described below, then redeploy to
apply the mount or changes to the secrets file. The crawler worker does not
receive the secrets.

Profile uploads live in the ignored `data/profile-images` directory, bind-mounted
into the app container. Create it writable by container UID 999 before deployment:
`sudo install -d -m 700 -o 999 -g 999 data/profile-images`. Back it up alongside
the database; database backups do not include uploaded images.

New sign-ins are readers. The **Verwaltung** pages are shown only to admins.
Admins also see an edit icon beside the title on theatre, person, production
and text detail pages; it opens the corresponding management page with that
record selected and its edit tab active.
Verify the account's issuer and subject, then promote its unique user ID;
never select an account by display name or email:

```sql
UPDATE "user" SET is_admin = true WHERE id = 'REPLACE_WITH_VERIFIED_USER_UUID';
```

For local work without a provider, set `THEATERDB_ENV=development`. Every
visitor then acts as one admin (`dev:local`), marked **Dev-Zugang** in the
sidebar. Never expose a development-mode app to untrusted users, including
through Docker or a reverse proxy. Production and unset mode do not enable dev
access; the production Compose override sets `THEATERDB_ENV=production`.

For manual testing, use a **disposable local PostgreSQL database**. Set
`DATABASE_URL` to its connection URL and `THEATERDB_ENV=development`,
then run:

```bash
uv run python -m backend.db migrate
uv run python -m backend.db seed-dev --confirm-database YOUR_DATABASE_NAME
```

The seed creates a fictional catalogue, `dev:local` if needed, and three sharing
friends with recent visits, public profile descriptions and sample image URLs.
Each production has a placeholder description, critic excerpts, and four ratings
with private reviews (average 3.75), so public and personal stars can be compared
immediately. Already-seeded databases are left unchanged;
use a fresh disposable database to see updated fixtures.
It leaves existing dev-account settings and fixture
edits unchanged; partial fixtures or conflicting handles are errors. Start the
app with `DATABASE_URL` set to the same URL and `THEATERDB_ENV=development`.
Friends are not separately sign-in capable. Discard the database when finished.
The seed requires explicit development mode and a loopback host; ensure
localhost is not a tunnel to a remote database.
If `THEATERDB_DATABASE_URL` is also set, it must select the same database.
If a disposable database has the removed development-only revision `0033`,
recreate it before running migrations.
The profile, diary-precision and automatic-list changes are consolidated in
`0034`. Recreate disposable development databases using the superseded PR
revisions `13c27ab44b17` or `5fc44f312da4` before migrating.

## Private language suggestions

Text editing can suggest languages from the title. Install the inference group
(`uv sync --all-groups`) and set the same random `THEATERDB_INTERNAL_API_TOKEN`
in the app and API environments; generate one with `openssl rand -hex 32`.
Keep it in the ignored `.env`, not in source control. Compose uses
`http://api:8000`; locally, use `uv run --all-groups uvicorn backend.api:app
--host 127.0.0.1 --port 8000` and start the app with `uv run --all-groups python
-m frontend.dev`. Keep the inference group enabled in other `uv run` commands
sharing this environment too. Set `THEATERDB_INTERNAL_API_URL` if the private
API is elsewhere.

The authenticated `/internal/language` route is outside the public proxy routes
and OpenAPI schema. Do not expose it through a proxy or distribute the token to
untrusted clients. The model downloads on first use and is cached in the API's
`model-cache` volume. Suggestions can be wrong, especially for short titles;
an editor must choose a suggestion and save the text. In a new-text form, enter
the title and click the refresh icon first.

## Checks

```bash
uv run --all-groups pytest
uv run --all-groups prek --all-files
```

For focused checks, select test nodes; when pytest-xdist is installed, use
`-n 0 --durations=10` to measure without worker contention.
Shared fixtures in `tests/conftest.py` build the
SQLite schema once per worker and copy it per test. `db` enables foreign keys;
`database` leaves them off for existing fixtures that require that behavior.
Modules can override the session-scoped `database_template` with a seeded
snapshot (see `tests/test_catalog.py` and `tests/test_focus.py`); never mutate
the template in a test.
Streamlit data caches are cleared between tests. Only its two expected
bare-mode logging notices are filtered; other warnings remain visible.

CI also runs PostgreSQL integration tests against a disposable PostgreSQL 19
service. SQLite remains useful for fast, isolated tests and its explicit
fallback paths; it cannot validate PostgreSQL migrations, search or the queue.
To run those integrations locally, start a disposable PostgreSQL instance,
set `THEATERDB_DATABASE_URL` to a dedicated empty test database and run:

```bash
export THEATERDB_TEST_POSTGRES=1
uv run --all-groups python -m backend.db migrate
uv run --all-groups pytest
```

The test user must be allowed to create and drop databases. Migration, queue,
and search tests create and remove their own databases; search tests use
rolled-back transactions. Never point tests at a
production database. Stop and remove the disposable instance afterward.

For responsive UI checks, use viewport widths of 390, 640, 768 and 1280 pixels.
Catalog filters sit above search; catalog and production content grids reflow
based on available width. Personal actions on text and production pages stack
at full width on viewports up to 640 pixels. Check theatre production previews
for compact spacing between tags and the next entry.

Management and catalog category filters share five-minute cached, distinct
database choices. Fields with more than 200 choices retain text search,
except controlled vocabularies such as person types (`VOCABULARY_FIELDS`);
free-text fields such as URLs and descriptions never become dropdowns.
Person details use Edit, Productions and Text Contributions tabs with link
counts. Relation tables support header sorting, editing and row deletion;
changes persist on Save. Add links using the form below the table.
Productions and Text Contributions use an `Auswahl` checkbox column (built-in row ticks never
reach Python in `st.data_editor`). With two or more ticked, Zusammenführen
(next to the green Save) opens a dialog asking which text survives and reuses
the regular text merge; Entfernen deletes the ticked links only. Text
Contributions sort alphabetically by title. Foreign-key pickers share a
five-minute `_fk_choices` cache, cleared after any management save or merge.
Productions include theatre and premiere year, newest premiere first.
Every management page stores its selection as repeated `<kind>=<UUID>` URL
parameters (`person`, `text`, `production`, `organization`, `award`, `source`)
and restores it on reload, so records can be deep-linked. Selected rows outside
the current results page remain visible until deselected; unrelated URL
parameters are preserved. The open person tab is stored as `tab=<name>`
(e.g. `tab=Productions`; omitted for Edit). In the Productions and Text
Contributions tabs, tick exactly one row to open the linked record on its
management page.
The production add form searches after two typed characters (500 ms debounce)
instead of loading all productions. Up to 50 suggestions, including theatre
and year, appear newest first with a loading spinner. Suggestions and linked
production context share a five-minute cache; production edits and link saves invalidate it.
Current person types remain selectable even when cached category choices are stale.

## Production deployments

The **Deploy production** workflow runs on every push to `main` and can also be
started manually. It tests the selected commit, publishes an amd64/arm64 image
to GHCR, and deploys its digest to the existing Compose project. The GitHub
`production` environment records the result and links to the live site.
The image embeds the tested commit SHA for the GitHub link in the imprint, including
when rolling back to an older image.

### Umami analytics

Umami uses the existing PostgreSQL server, but its own database and login. Its
Compose service is opt-in (`analytics` profile); application releases do not
recreate it. Its credentials live in ignored `data/umami/umami.env`, not the
app's `.env`. The tracker is enabled only with `UMAMI_WEBSITE_ID`, and only on
`theater.simonklug.de`. It ignores URL queries, fragments and referrers, honors
Do Not Track, and offers a browser-local opt-out on the legal page.

On the vserver, point DNS for `analytics.theater.simonklug.de` to the server
and ensure Traefik can issue its HTTPS certificate. From the existing production
checkout, after this change is on `main` and its app image is deployed:

```bash
git pull --ff-only origin main
PROJECT=$(docker ps \
  --filter "label=com.docker.compose.project.working_dir=$PWD" \
  --filter label=com.docker.compose.service=db \
  --format '{{.Label "com.docker.compose.project"}}')
[[ $PROJECT =~ ^[a-z0-9][a-z0-9_-]*$ ]] || { echo "Expected one running database" >&2; exit 1; }
```

Create credentials and the separate database **once**. This refuses to overwrite
an existing credentials file. If database creation fails, retain that file and
inspect the existing role and database before retrying; do not delete them.

```bash
(
  set -euo pipefail
  umask 077
  mkdir -p data/umami
  chmod 700 data/umami
  [[ ! -e data/umami/umami.env ]] || { echo "Umami credentials already exist" >&2; exit 1; }
  password=$(openssl rand -hex 32)
  printf 'DATABASE_URL=postgresql://umami:%s@db:5432/umami\nAPP_SECRET=%s\nTWO_FACTOR_ENCRYPTION_KEY=%s\n' \
    "$password" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > data/umami/umami.env
  printf "CREATE ROLE umami LOGIN PASSWORD '%s';\nCREATE DATABASE umami OWNER umami;\n" "$password" |
    docker compose -p "$PROJECT" exec -T db sh -ec \
      'export PGPASSWORD="${POSTGRES_PASSWORD:-}"; exec psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "${POSTGRES_USER:-postgres}" -d postgres'
)
docker compose -p "$PROJECT" --profile analytics up -d --no-deps --wait --wait-timeout 180 umami
docker compose -p "$PROJECT" logs --tail=50 umami
curl -fsS http://127.0.0.1:3001/api/heartbeat
```

Traefik routing is disabled initially so the default login is not public.
From your workstation, open an SSH tunnel to the vserver:

```bash
ssh -L 3001:127.0.0.1:3001 USER@VSERVER
```

Open `http://127.0.0.1:3001` on your workstation, sign in as `admin` / `umami`,
change the default password, enable two-factor authentication, and add
`theater.simonklug.de` as a website. Back on the vserver, add
`UMAMI_TRAEFIK_ENABLED=true` to the existing `.env`, then enable HTTPS routing:

```bash
docker compose -p "$PROJECT" --profile analytics up -d --no-deps --force-recreate --wait --wait-timeout 180 umami
curl -fsS https://analytics.theater.simonklug.de/api/heartbeat
```

Add the website ID to the app's
existing `.env` as `UMAMI_WEBSITE_ID=...` (replace any earlier entry; do not
overwrite the rest of the file). Recreate the app using its currently deployed
image:

```bash
THEATREDB_IMAGE=$(docker inspect --format '{{.Config.Image}}' "$(docker compose -p "$PROJECT" ps -q app)")
export THEATREDB_IMAGE
docker compose -p "$PROJECT" -f docker-compose.yml -f /usr/local/lib/theatredb/compose.production.yml \
  up -d --no-deps --no-build --wait app
curl -fsS https://theater.simonklug.de/app/_stcore/health
```

Verify a pageview in Umami, then test the legal page's opt-out in the same
browser. Disable tracking by removing `UMAMI_WEBSITE_ID` and recreating the app.
Umami keeps data indefinitely until manually deleted. The existing deploy backup
contains only the TheatreDB database, **not** Umami: separately back up and
test restoring the `umami` database and its credentials if analytics data must
be preserved. Review the privacy notice and the legitimate-interest basis with
qualified counsel before enabling tracking.

### Procrastinate schema upgrades

Alembic does not apply Procrastinate's SQL schema migrations. When upgrading to
a Procrastinate version with migrations, apply that version's `_pre_` scripts
before deploying it, deploy the same image to `app`, `api` and `crawl-worker`,
then apply its `_post_` scripts. Follow the
[Procrastinate migration guide](https://procrastinate.readthedocs.io/en/stable/howto/production/migrations.html)
and use the scripts from the target image (`procrastinate schema
--migrations-path`). `procrastinate schema --apply` is for an empty database,
not an existing queue.

The 3.12.0 upgrade requires `03.12.00_01_pre_add_lock_mode`,
`03.12.00_02_pre_retry_job_fail_on_queueing_lock_conflict` and
`03.12.00_03_pre_add_todo_doing_lock_index` before deployment, followed by
`03.12.00_50_post_add_lock_mode` and
`03.12.00_51_post_drop_id_lock_index` after all services run the new image.
The `03_pre` and `51_post` scripts use `CREATE/DROP INDEX CONCURRENTLY` and
must run outside a transaction.

### One-time setup

Configure production before enabling automatic deployment on `main`. Run these
commands on your workstation to create a key dedicated to GitHub Actions. Keep
the private key out of the repository and off the server.

```bash
ssh-keygen -t ed25519 -N '' -C theatredb-production -f ~/.ssh/theatredb-production
cat ~/.ssh/theatredb-production.pub
```

On the vserver, use Bash and log in as the non-root user who can already run
Docker for this stack. From the existing production checkout (not a new clone),
run the following as a block. It finds the running DB's Compose project by
its checkout path and refuses to proceed unless there is just one. Confirm
that the displayed containers are your existing production stack.

```bash
(
  set -euo pipefail
  [[ $(git branch --show-current) == main ]]
  [[ $PWD =~ ^/[a-zA-Z0-9._/-]+$ ]]
  project=$(docker ps \
    --filter "label=com.docker.compose.project.working_dir=$PWD" \
    --filter label=com.docker.compose.service=db \
    --format '{{.Label "com.docker.compose.project"}}')
  [[ $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || {
    echo "Expected one running Compose database for $PWD" >&2
    exit 1
  }
  git pull --ff-only origin main
  docker compose -p "$project" -f docker-compose.yml ps
  docker compose up --help | grep -- --wait-timeout
  command -v flock curl
  sudo install -d -m 755 /usr/local/lib/theatredb
  sudo install -m 755 deploy/deploy-production /usr/local/lib/theatredb/deploy-production
  sudo install -m 644 deploy/compose.production.yml /usr/local/lib/theatredb/compose.production.yml
  read -r -p 'Paste the workstation public key (one line): ' public_key
  [[ $public_key =~ ^ssh-ed25519[[:space:]][A-Za-z0-9+/=]+[[:space:]]theatredb-production$ ]]
  umask 077
  mkdir -p ~/.ssh
  chmod 700 ~/.ssh
  touch ~/.ssh/authorized_keys
  chmod 600 ~/.ssh/authorized_keys
  if awk -v key="$public_key" '
    BEGIN { split(key, k, " ") }
    { for (i = 1; i < NF; i++) if ($i == k[1] && $(i+1) == k[2]) found = 1 }
    END { exit !found }
  ' ~/.ssh/authorized_keys; then
    echo "Key already exists in authorized_keys; inspect and replace its entry instead" >&2
    exit 1
  fi
  printf '\nrestrict,command="/usr/local/lib/theatredb/deploy-production %s %s" %s\n' \
    "$PWD" "$project" "$public_key" >> ~/.ssh/authorized_keys
  printf 'Compose directory: %s\nCompose project: %s\nSSH user: %s\n' "$PWD" "$project" "$(id -un)"
  cat /etc/ssh/ssh_host_ed25519_key.pub
)
```

In [GitHub environment settings](https://github.com/hno2/theatredb/settings/environments),
create `production` and restrict deployment branches to `main`. Add:

| Kind | Name | Value |
| --- | --- | --- |
| Secret | `SSH_KEY` | Contents of the workstation's `~/.ssh/theatredb-production` private key |
| Variable | `SSH_TARGET` | `user@vserver-hostname`, using a host reachable from GitHub runners |
| Variable | `SSH_KNOWN_HOSTS` | `vserver-hostname ssh-ed25519 AAAA...`, using the actual host public key printed on the server |
| Variable | `SSH_PORT` | Omit for port 22; otherwise set the port and use `[vserver-hostname]:PORT` in the known-hosts entry |

Use the host key from your trusted server session, not an unverified network
scan. The dedicated Actions key is restricted to the deploy script; the
server account's Docker access is still effectively root access.

If the deploy log says the image digest is not a file or command, SSH ran it
directly instead of invoking the forced command. On the server, check the
`authorized_keys` of the user in `SSH_TARGET`: the public key matching
`SSH_KEY` must have the `restrict,command="..."` entry shown above, with the
correct production directory and project. Remove any unrestricted or
duplicate entries for that same key, rather than merely appending a restricted
entry after them. Confirm the installed deploy script and Compose override
exist, then rerun the workflow. Do not send an unrestricted shell command from
the workflow as a workaround.

### Release and rollback

1. A push to `main` starts a deployment automatically. To rerun it manually,
   select `main` in **Actions → Deploy production → Run workflow** and leave
   **Publish image without deploying** unchecked. To publish only, check that
   option on a manual run. Before the server's first pull, make the `theatredb`
   package public in GHCR so it can pull without a registry credential. The
   image contains public source, not the server's `.env` or database.
2. Each deployment pulls the same digest for `app`, `api` and `crawl-worker`,
   verifies that image can upgrade the live database, backs up PostgreSQL, and
   replaces those containers. A failed compatibility check leaves containers
   untouched. The app applies migrations at startup; deployment waits for its health check before
   starting the API and worker. The API is publicly routed at
   `https://theater.simonklug.de/api/`, with documentation at `/docs`.
   Expect a short interruption, and avoid
   deploying during active crawls. A successful deployment checks the
   public Streamlit and API endpoints and worker process, not crawler job execution.
   The public check retries transient HTTP errors while the proxy catches up;
   persistent failures still fail the deployment.
3. Keep the digest from the last successful Actions run. To roll back a
   compatible release, substitute the actual production directory, Compose
   project and prior digest in this command on the vserver:

   ```bash
   /usr/local/lib/theatredb/deploy-production /path/to/production PROJECT ghcr.io/hno2/theatredb@sha256:DIGEST
   ```

Backups are stored in `~/.local/state/theatredb/PROJECT/`. Set up off-host
retention and test restores separately. An image rollback does not roll
back database migrations; restoring a backup can lose writes made since
it was taken. For a schema-breaking release, plan a maintenance window
and verify the restore procedure before deploying.

### PostgreSQL major-version upgrade

The Compose database image is PostgreSQL 19. Existing PostgreSQL 18 data files
cannot be started by PostgreSQL 19; changing the image tag alone is not an
upgrade. The application migrations and the production deploy script do not
perform a PostgreSQL major-version upgrade. In particular, the deploy script
recreates app services only, so it does not upgrade a running database.

Before deploying this Compose change on an existing installation:

1. Schedule downtime, stop application/API/crawler writers, and take a verified,
   secure backup, including database data, roles and grants. Preserve the old
   cluster until the new one has been verified.
2. Use PostgreSQL's [major-version upgrade procedure](https://www.postgresql.org/docs/19/upgrading.html)
   (`pg_upgrade` or dump/restore) to migrate into a separate PostgreSQL 19 data
   directory. Use compatible database encoding, locale, roles and extension
   configuration. Do not initialize an empty database over existing data.
3. If using `pg_upgrade`, review PostgreSQL 19's
   [locale-related pg_trgm reindex guidance](https://www.postgresql.org/docs/19/release-19.html#RELEASE-19-MIGRATION);
   a dump/restore rebuilds indexes. Run `ANALYZE` after migration.
4. Point the database service's persistent mount at the verified PostgreSQL 19
   cluster, start it, and verify database contents and `pg_trgm`. Start the app
   to apply Alembic migrations; verify `python -m backend.db status` in the app
   container and test search before enabling API/crawler writers.

Do not roll back by pointing PostgreSQL 18 at PostgreSQL 19 files. Rollback
requires the retained old cluster or a tested backup, and can lose later writes.
`shm_size: 128mb` is the Docker `/dev/shm` limit, not `shared_buffers`. It was
adequate for the measured local workload; monitor parallel-query memory before
increasing it.

If the base Compose file or deployment scripts change, update the server
checkout and reinstall the two files before using the workflow again. For the
API service, this one-time update must happen before deploying the release:

```bash
git pull --ff-only origin main
sudo install -m 755 deploy/deploy-production /usr/local/lib/theatredb/deploy-production
sudo install -m 644 deploy/compose.production.yml /usr/local/lib/theatredb/compose.production.yml
```

Run these commands from the existing production checkout. Subsequent releases
deploy all three services automatically until the deployment files change again.
