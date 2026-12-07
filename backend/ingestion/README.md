# Ingestion

Theatre ingestion is **scrape → staged JSON → upload → review conflicts**.
Standalone scraping never writes to the database. The importer validates the
whole file before writing; conflict-free matches may apply automatically, while
ambiguous matches wait for review. See the [crawler guide](../crawling/README.md)
for managed background crawls. Import behavior and data guarantees are in the
[product specification](../../specs/specification.md).

All downloaders (BNN, DTVer, Theapolis, Rowohlt, configurable theatres) and
managed crawls share one HTTP transport, `backend.crawling.http.Fetcher`:
same-origin checks on every redirect, request spacing, 5 MiB bodies,
Content-Type checks and 429/5xx/timeout retries honoring `Retry-After`.
`parallel()` there is the shared ordered worker pool. Parsers stay per site.

## Karlsruhe season programme and performances

The bundled `karlsruhe` config uses a dedicated calendar adapter alongside the
existing detail/credit extraction. It reads the website's advertised Spielzeit,
starts in September and checks every published month, including past months and
the January–summer rollover. It follows programme subcategories for Schauspiel,
Oper, Ballett, Junges Staatstheater, Konzert, Digitaltheater, Gastspiele and
Händel-Festspiele. Extras and Kunst + Vermittlung calendar entries are excluded.
Department labels become source tags; Digitaltheater and Gastspiel also have
controlled profile tags.

Credit duties use the central mapping in `backend/config.py`: voice types
(including Bariton/Baritone) map to `singer`, Dirigent/Dirigentin and Musikalische
Leitung to `conductor`, and named instruments or bands to `musician`. Unknown
character/job labels default to `other`, not `actor`, and retain their original
title during import. Job words (Mitarbeit,
Assistenz, Einstudierung, Konzept, Beratung, …) map to `other` explicitly. A
production tagged with exactly one department in `DEPARTMENT_PERFORMER_TYPES`
(Schauspiel → `actor`, Oper → `singer`, Ballett → `dancer`) types its
remaining character roles and its `Mit` cast accordingly; without a single
department they stay `other` (`Mit` stays `actor`). Inferred character labels
are imported as `character_name` for actors, singers and dancers. A fully empty spacer row
resets the previous role, and an empty role heading continues it, except for
names matching the config's `ensemble_names` (orchestra, choir, Statisterie),
which never inherit a role or a department type. `Uraufführung` rows describe
the work and are skipped.

Biography enrichment keeps named Karlsruhe profiles even when no biography
paragraph meets the minimum length. Their description stays empty; production
tables and footer text are not used as substitute biographies.

```bash
uv run python -m backend.ingestion.scrape scrape --config karlsruhe --all
```

The Karlsruhe adapter follows every published Spielplan month from September,
all configured programme departments, and enriches linked person profiles once.

The staged JSON contains:

- `performance_dates`: active starts in local theatre time (`YYYY-MM-DDTHH:MM`),
  or date-only when the site publishes no time. Introductions and end times are
  not performance starts.
- `performance_venues`: optional date-keyed venue names for those starts.
  Karlsruhe dates carry the Spielort shown beside each appointment, including
  locations outside the theatre; names are not restricted to the organization's
  configured venues.
- `schedule`: `covered_months` and `events`, named after ORIF Event fields:
  stable source `identifier`, `start_date`, `event_status`
  (`EventScheduled`, `EventCancelled`, `EventRescheduled`),
  `previous_start_date` (rescheduled only) and the source notice as
  `description`. Vorstellungsausfall is `EventCancelled`: evidence, not an
  active date. A Vorstellungsänderung with a struck-out time is
  `EventRescheduled` with the old time in `previous_start_date`; one without a
  time change (cast, venue) stays `EventScheduled` with its notice. Struck-out
  titles/times are not imported as active. An unresolved struck-out time stops
  the crawl rather than guessing.
- `season_entries`: programme section classifications (`premiere` or `revival`)
  and their season-specific date, independent of the original production premiere.

Uploading this JSON uses the normal theatre matching/review flow. Accepted season
evidence creates the theatre season and its programme entries; pending matches
retain this evidence until review. Schedule updates replace only dates previously
asserted by this source within checked months. Other-source assertions and
unrelated manual dates remain. Older snapshots cannot roll schedules back.
Moving a stable event ID to another production withdraws its old assignment.
Full managed crawls also stage withdrawals for accepted productions no longer
present anywhere in the published programme/calendar; bounded crawls do not.
Partial or failed fetches never publish a schedule.
For an already accepted source identity, calendar corrections are applied even
when changed descriptive fields need review; those fields remain untouched.

For automatic daily refreshes, configure this bundled config as an enabled
managed theatre source; see the [crawler guide](../crawling/README.md).

## Karlsruhe theatre blogs (download only)

The two blogs `badisches-staatstheater-karlsruhe.blogspot.com` and
`basta-ka.blogspot.com` share one Blogger downloader:

```bash
uv run python -m backend.ingestion.blogspot download --limit 3
uv run python -m backend.ingestion.blogspot download
```

Default: both blogs. Repeat `--blog badisches-staatstheater-karlsruhe` or
`--blog basta-ka` to select sources. `--limit` caps posts **per blog**;
`--directory` overrides `data/staged/blogspot`, and `--concurrency` defaults to 4.
Use only with permission to download and retain the authors' texts.

Discovery paginates each blog's public Blogger JSON feed; full post pages supply
the body, never feed summaries or homepage teasers. Requests use the shared HTTP
transport with same-origin redirects and at least 0.25 s spacing. Post text is
Markdown (including cast/team text); comments, navigation, sharing controls,
images and embedded media are excluded. Snapshots retain the original title,
author names, labels, publication/update timestamps normalized to UTC, download
timestamp, canonical URL and Blogger identity.

Atomic snapshots live in `<directory>/<blog>/articles/<post-id>.json`; separate
blog directories prevent ID collisions. Reruns validate and reuse existing
snapshots without refreshing edited posts. Remove a specific snapshot to fetch
it again. Each blog's `manifest.json` stays incomplete for bounded, failed or
interrupted runs. Missing/repeated pages and changing post counts stop explicitly;
rerun to resume. Completeness means all posts exposed by the feed during that run.

All posts are retained, including announcements and non-reviews. There are **no
database writes, AI calls, critique classification or production/person links**.
The eventual decider and entity mapping are deliberately deferred.

## BNN articles (authorized local use only)

Use this downloader only with BNN's permission to download and retain article
texts. It makes no AI calls and does not publish articles in the frontend.
Search hits include announcements, interviews and unrelated news: imported
`Critique` rows have `is_review = NULL` until a later review/classification step.
The decision model is deliberately deferred.

### Export login cookies

The Python downloader cannot automatically use your main browser's login.
Do not paste passwords, tokens or cookies into chat.

1. In Chrome/Chromium or Firefox, sign in at `https://bnn.de` and verify that
   an article opens in full. If using Safari, sign in with one of those browsers
   for this export.
2. Use a cookie exporter you trust that operates locally and supports
   **Netscape cookies.txt** format, including **HttpOnly** and session cookies.
   Grant access only to BNN; export the current site's cookies, not all sites.
   JavaScript `document.cookie` is insufficient because it omits HttpOnly cookies.
3. Save the export as `data/private/bnn/cookies.txt`, inside the gitignored
   `data/` directory, then restrict access:

   ```bash
   chmod 600 data/private/bnn/cookies.txt
   ```

Treat this file like a password. Do not commit, upload or share it. The downloader
loads only cookies for `bnn.de`/`.bnn.de`, sends requests only to `https://bnn.de`,
and refuses redirects elsewhere. Export fresh cookies if access expires.
It never copies cookies into snapshots, logs, the database or crawler config.

### Download and import

Start with a bounded check, then run without `--limit`:

```bash
uv run python -m backend.ingestion.bnn download \
  --cookies data/private/bnn/cookies.txt --limit 3
uv run python -m backend.ingestion.bnn download \
  --cookies data/private/bnn/cookies.txt
uv run python -m backend.ingestion.bnn import
```

Default queries: `theater`, `konzert`, `oper`, `musical`, `ballett`, `tanz`,
`rezension`, `kritik`. They cover all dates exposed by search. Repeat `--query`
to replace that set, for example `--query schauspiel --query operette`.
Listing pages and articles are fetched concurrently (`--concurrency`, default 4)
with requests at least 0.25 s apart. Saved articles are found by filename and
not re-read. Pagination follows BNN's
reported result count, including offsets beyond its visible 500-result pager.
Repeated/missing pages, changing totals, HTTP errors and paywalls stop the run
explicitly after shared transport retries; teasers are never accepted as complete articles. Like the other
downloaders, BNN uses `download`, `parse_listing`, `parse_detail` and a private
`_Fetcher`; download shows one tqdm bar per query, import one for all articles.

Articles are atomically saved per BNN ID in `data/staged/bnn/articles/`.
Rerunning reuses validated existing snapshots and deduplicates overlapping
queries. Existing files are not refreshed; remove a specific article snapshot
if it must be downloaded again. `--directory` overrides the staging directory
for every command. `manifest.json` records completed queries; `complete` stays
false for bounded or interrupted runs. Picture galleries have no article text;
they are skipped and listed under `skipped`. Even a complete run means **complete for
those search queries**, not a guarantee of every relevant article in BNN's
archive. Search omissions and content changes during a long run remain possible.

Download never writes domain records. Explicit `import` validates all article
files first, applies the normal database migrations, then imports in one
transaction using existing audited writes.
Reimports update by BNN article ID without duplicates, preserving classification.
The critique model retains source, canonical URL, title/subtitle, lead, full body
(Markdown: headings, emphasis, lists, quotes; no links or images),
author names, publication/modification/download timestamps (UTC), section,
keywords and source metadata. Critiques are separate from dramatic works and
user-written library reviews; no production/person links are guessed.

For an unlocked article saved as HTML, extraction works offline:

```bash
uv run python -m backend.ingestion.bnn page --html "/path/to/saved-article.html"
```

Only article paragraphs, intermediate headings and text lists/quotes are kept;
photos/captions, embedded media, ads, related stories and BNN AI summaries are
excluded. The introduction is retained separately as `description`. Cookie-based
HTTP access must still be verified with a fresh local export; a saved browser
page alone cannot verify authentication transport.

## Scrape a theatre

Run commands from the repository root. Install scraper dependencies if needed:

```bash
uv sync --all-groups
```

`--config` accepts `karlsruhe`,
`stuttgart`, `badische-landesbuehne`, or a YAML/JSON config path. Bundled configs
are in this folder.

Inspect exactly one page, or run a bounded scrape before scraping everything:

```bash
uv run python -m backend.ingestion.scrape page --config karlsruhe \
  --url https://www.staatstheater-karlsruhe.de/programm/info/3899/
uv run python -m backend.ingestion.scrape scrape --config karlsruhe \
  --limit 1 --no-people
```

A full scrape fetches all configured productions and linked profiles:

```bash
uv run python -m backend.ingestion.scrape scrape --config karlsruhe
```

Scrapes save timestamped snapshots under `data/staged/<source>/`. Follow source
permissions and robots policies; requests stay on the configured origin.

## Validate and compare

The staging contract is [staging.schema.json](staging.schema.json), defined by
[staging.py](staging.py).

```bash
uv run python -m backend.ingestion.scrape validate path/to/productions.json
uv run python -m backend.ingestion.scrape diff before.json after.json
uv run python -m backend.ingestion.scrape schema
```

`page` fetches one URL only. `check` compares one page with a local baseline;
review changes before using `--accept` to advance the baseline:

```bash
uv run python -m backend.ingestion.scrape check --config karlsruhe \
  --url https://www.staatstheater-karlsruhe.de/programm/info/3899/
uv run python -m backend.ingestion.scrape check --config karlsruhe \
  --url https://www.staatstheater-karlsruhe.de/programm/info/3899/ --accept
uv run python -m backend.ingestion.scrape --help
```

## Upload for review

Select an existing theatre by name or ID. This is also available in the
Streamlit reconciliation page.

```bash
uv run python -m backend.ingestion.staged_to_db \
  --json data/staged/staatstheater-karlsruhe.de/<snapshot>_productions.json \
  --organization-name "Badisches Staatstheater Karlsruhe"
```

The file may also be an Open Repertoire v2 document; see
[specs/open-repertoire.md](../../specs/open-repertoire.md). Matching is limited
to that theatre. Re-uploading is idempotent; unresolved
conflicts go to **Produktionskonflikte**. Missing credits are not treated as
deletions.

To recheck stale text identity and translation-source cases once, run:

```bash
uv run python -c "from backend.reconciliation_recheck import recheck_pending_text_cases; print(recheck_pending_text_cases())"
```

This commits only unique, conflict-free matches. Publisher imports also resolve
unlinked translations automatically when title, complete author set, source,
translator identity and metadata are unambiguous. Partial author matches,
other dependent lineage cases, and conflicting metadata remain open for review.

Optional `performance_dates` are local ISO dates (`2026-03-01`) or
minute-precision date-times (`2026-03-01T19:30`). Reuploads add dates without
deleting existing dates. ORIF exports omit date-only performances because ORIF
requires a time.

Snapshots may include an optional `text` object, independently of the production
title:

```json
{
  "title": "Production title",
  "url": "https://theatre.example/production",
  "text": {
    "title": "German play title",
    "original_title": "Original play title",
    "original_language": "en",
    "language": "de",
    "authors": ["Original Author"],
    "translators": ["German Translator"],
    "based_on": {"title": "Source novel", "authors": ["Novel Author"]}
  }
}
```

`based_on` accepts a title or recursively nested text metadata. Optional `genre`,
`published`/`published_precision`, `composers`, and `lyricists` are also accepted.
Languages use two-letter codes or `mul`. Without `text`, the existing production
author credits and title are used; canonical translator credits also inform text
matching. Adapters remain production memberships, not text authors. Ambiguous
texts create persistent `link_text` cases retaining the production IDs; no
arbitrary text is attached.
An author-only upload preserves an already linked specific text, even when the
production's display title differs. Translator refinement without explicit text
metadata starts from the linked text's title, not the production display title.

Shared title matching also ignores a leading German/English article, case,
accents, punctuation, and spaces: `Ein Sommernachtstraum` matches
`Sommer-Nachts Traum`, and `A Summernights Dream` matches `The Summernights Dream`.
German umlauts also match `ae/oe/ue` spellings, and `ß` matches `ss`;
articles and punctuation combine with this rule (`Die Lücke` matches `Luecke.;!*`).
German/English quotation marks are ignored for matching too; stored titles stay intact.
These broader matches require identical, complete, non-empty author identities.
Title variants are retained; stored display titles do not have their articles stripped.
The same rules apply to publisher imports and Theapolis text consolidation.
For existing records, `uv run python -m backend.db normalize-texts` is a read-only
preview; after a backup and pausing workers, add `--apply` for audited atomic merges.
Conflicting metadata/source IDs, translators/adapters, known languages, or
source-work lineage are reported and skipped.

## Publisher metadata

`backend.ingestion.publishers.ingest_text_metadata(session, source_name, records)`
imports a list of normalized text metadata dictionaries with a required `url`
and optional publisher `external_id`. The caller commits the transaction, including
the import-history record used by the admin overview.
The source registry covers **theatertexte.de**, **Rowohlt**, **S. Fischer**,
**Felix Bloch Erben**, **Henschel**, **Verlag der Autoren** (`VdA`), and
**Deutscher Theaterverlag** (`dtver`).
Source URLs are retained in `EntitySource`; full observations, including `UA`,
are retained in `SourceRecord`. Ambiguous observations are retained on the
text-link review case instead.
Approved text-link cases can persist these observations with
`resolve_publisher_observations(session, text, observations)`; each observation
contains `source_id`. The single-observation helper is
`save_publisher_observation(session, text, observation)`.
Reimports resolve publisher identity before matching titles. Changed nonempty text
metadata queues review without creating a duplicate or overwriting canonical text
fields; known identities only fill missing fields and credits automatically.
An optional `review_reason` explicitly holds an observation for text-link review
before matching or creating texts, including on reimport. Its complete source
metadata stays on the review case; an approved decision remains idempotent.

New publisher observations reuse exactly one normalized title (including title
variants) and complete author-set match automatically. Partial author matches,
multiple work families, and similar titles with the same authors need review.
Similarity checks use those authors' work families, including single-word title
typos, with a minimum normalized title similarity of 0.8.
Genuinely new titles are created automatically; different known authors can
identify separate works with the same title. Existing source identities remain
authoritative, and conflicts in known metadata still require review.

Ambiguous person names do not abort an import or select an arbitrary namesake.
Each affected text/production credit gets its own **person** review case with
candidate IDs and the publisher's record URL. Other credits and records continue
importing. No ambiguous name is carried over to another record.

Use **Verwaltung → Datenabgleich & Duplikate**: every entity type has a counted
queue, side-by-side colored field comparison, source links, and actions that
prefer the left or right side. Existing records link to their
management editor. For duplicates, the chosen side survives; gaps and lists
are combined and references preserved. **Beide behalten** closes a duplicate
case without merging either record. Deleting a duplicate requires explicit
confirmation. For eligible source proposals, **Beide behalten** creates a
separate record; it is disabled when creation is not possible or source
identity conflicts prevent it. Duplicate and source-proposal keep-both decisions
run in the background on the PostgreSQL queue and require the crawl worker
(`python -m backend.crawling.worker`). The next case opens immediately; failures
return to the queue with an error. Theatre-upload production decisions remain synchronous.
Imports retain their selected target; the side chooses field
values, not an unreviewed identity. Text management uses the same
review renderer. Legacy aggregate credit cases can be split into individual
person decisions explicitly from this desk.

The same text resolver handles publisher and theatre metadata. German labels
`Titel`, `Originaltitel`, `Originalsprache`, `Autor`/`Autoren`, `Übersetzung`,
`Sprache`, `Beschreibung`/`Inhalt`/`Klappentext` (→ `description`), and
`UA`/`Uraufführung` are accepted. `StagedText.description` fills an empty text
description only. `UA` is retained verbatim as
`world_premiere`, not mistaken for a text publication date. Names may be lists
or a single unsplit string; dates and language codes must use the staging format.

This entry point makes **no network requests** and accepts normalized publisher
metadata only. No publisher-specific selectors are bundled for the other publishers:
verified page fixtures and source permissions are still needed before configuring
their crawls. The existing managed crawler's production/person pipeline is not
silently repurposed as a text crawler.

### Theatertexte downloader

Use only with permission to copy the catalogue. The downloader discovers works
in the monthly additions archives from 1999 onward, including years omitted from
the site's archive menu. An initial unlimited run checks its unique work count
against the catalogue search count before downloading details:

```bash
uv run python -m backend.ingestion.theatertexte download --limit 20
uv run python -m backend.ingestion.theatertexte download
uv run python -m backend.ingestion.theatertexte import
```

Work snapshots are atomic, validated and resumable under
`data/staged/theatertexte/works/`; `--directory` selects another location.
`--concurrency` defaults to eight, with shared request spacing and retry
handling. Limited or failed runs do not advance the completed baseline. Later
runs check every archive month since the last successful run and fetch only
previously unseen works, even after a long gap. This additions-only refresh
does **not** detect edits or withdrawals of older works.

For a complete redownload, choose a **new, empty** directory rather than the
existing snapshot directory:

```bash
uv run python -m backend.ingestion.theatertexte download --directory data/staged/theatertexte-redownload
uv run python -m backend.ingestion.theatertexte import --directory data/staged/theatertexte-redownload
```

The download can be resumed in that directory. Import is a separate database
write and does not undo earlier imports; changed source observations and
uncertain work relationships enter review rather than silently rewriting texts.
Theatertexte parenthesized original titles and named translators/adapters are
retained. When no original can be established, or only descriptive prose
indicates contributor roles, the observation waits for review.

Snapshots retain work metadata, the publisher name, a work-specific publisher
URL when present, and performance-history lines. Registration prompts, publisher
contact information, portraits and terms are excluded. Imports use the shared
publisher reconciliation workflow. Dated premieres with an identifiable
theatre are queued as production proposals; directors marked `R:` or `Regie:`
are separate person-review dependencies. Ambiguous theatre, person and text
identities require review before a production is created. Unparsed performance
history remains in the source observation; premiere lines that cannot be
interpreted are logged. The supplied work URL is evidence for each history
entry, not a unique production URL.

### Rowohlt downloader

Rowohlt's public API supplies a paginated catalogue and play details. Downloads
write a validated publisher JSON snapshot, not database rows:

```bash
uv run python -m backend.ingestion.rowohlt download --play-id 8915
uv run python -m backend.ingestion.rowohlt download --limit 10
uv run python -m backend.ingestion.rowohlt download
uv run python -m backend.ingestion.rowohlt import
```

The default snapshot is `data/staged/rowohlt/plays.json`; use `download --output`
and `import --json` for another path. A successful download atomically replaces
the snapshot; failed downloads leave the previous file untouched. Full downloads
follow every catalogue page and fetch each unique play detail, sequentially with
a 200 ms pause before each request. A full run can take several minutes.
The CLI uses the existing `tqdm` terminal progress bars: downloads count validated
plays, with the catalogue total (capped by `--limit`) providing percentage and ETA;
imports count processed observations, including observations queued for review.
Failed detail requests do not advance the download bar. Bars close on completion
or failure; final success messages are only printed after saving or committing.
`import` validates the complete file before initializing the database, then
commits the shared publisher import in one transaction. Known identities replay
idempotently; conflicting metadata waits for text-link review.

Like the other API downloader, Rowohlt uses module-level `download`, `_fetch`,
and `_download_pages` helpers; `parse_detail` verifies and normalizes one API
response. `normalize_play` remains available for offline metadata normalization. Rowohlt
consumes structured API responses and remains separate from the configurable
theatre HTML pipeline.
The shared `ingest_text_metadata` accepts optional `progress`; existing non-CLI
callers remain silent by default.

Normalized fields include descriptions, subtitles, publisher genre labels,
keywords, minimum age, separate women/men/total cast minima and maxima, cast notes,
and title variants. Zero is a valid count; unknown stays `null`. Gender ranges
are independent of total cast size (doubling and flexible casting). Contradictory
upstream ranges are omitted with an explicit warning, never sorted or guessed;
the full original detail response remains in `SourceRecord.payload.source_metadata`,
including rights restrictions, contributor IDs and biographies, keyword hierarchy,
awards, links, original subtitles, premiere information and related records.
API timestamps and premiere dates are not text publication dates.

Rowohlt `description` (German) and `descriptionEnglish` (English) are converted
from HTML to Markdown with the installed `markdownify` library, preserving
paragraphs, emphasis, lists and links. They populate `Text.description` and
`Text.description_en` respectively; the existing description field stays
compatible with current readers. Missing English does not copy German or invent
a translation. `subtitleEnglish` and `castNoteEnglish` populate `subtitle_en` and
`cast_note_en`; these labels remain plain text.

Rights/material flags are normalized into nullable booleans:
`isFreeForSchoolAmateurPlay` → `is_free_for_school_amateur_play`,
`isNovelOrFilmMaterial` → `is_novel_or_film_material`,
`releasedForUdse` → `released_for_udse`, `hasRoleBook` → `has_role_book`, and
`foreignRights` → `foreign_rights`. Explicit `false` is retained; absent flags
remain unknown, not false. `freeTextSchoolAmateurPlay` and `foreignRightsText`
become Markdown `school_amateur_note` and `foreign_rights_note`. Flags and notes
are publisher observations, not an automatic grant of performance rights.
Re-download to obtain the new fields. Imports fill blanks only; existing
nonempty descriptions that differ after Markdown conversion wait for review
rather than overwriting previous imports or manual edits.

English foreign-rights titles are title variants, not proof of a translation.
`originalTitle` explicitly identifies the source title, so it creates a
translation edge even when a translator credit is missing; the source language
stays unknown unless the API says otherwise. Existing matching source titles and
authors are reused; title collisions without that source edge wait for review.
`originalSubtitle` belongs to source text. `translations` and
`translationsEnglish` describe licensed translation availability and premiere
information, not identified translated texts, so they are retained as Markdown
notes and do not create speculative lineage.

Explicit adaptation labels (`Bearbeitet von`,
`Fassung von`) put adapters on the dramatic text and original authors on its
`based_on` source. Source-book titles/authors take precedence over inferred
same-title sources. Unspecified source medium stays `other` (existing novels or
films can match); novel/film material catalogue entries without an explicit
adaptation are source texts, not invented stage versions. Other editor labels
stay editor credits. Unstructured “nach” mentions remain in the observation
rather than creating speculative lineage.

### Deutscher Theaterverlag (DTVer) downloader

```bash
uv run python -m backend.ingestion.dtver download \
  --url https://www.dtver.de/de/theater/helges-leben-2830
uv run python -m backend.ingestion.dtver download --limit 10
uv run python -m backend.ingestion.dtver download
uv run python -m backend.ingestion.dtver import
```

Default output: `data/staged/dtver/catalogue.json`. Override with `download
--output` / `import --json`. The snapshot contains `texts` (validated
`PublisherText` observations), `authors`, `categories`, and explicitly
`unavailable` play/profile URLs. Downloading never
writes to the database. Import validates the complete snapshot before database
initialization, then uses the shared publisher resolver in one transaction.

API investigation found no public catalogue/detail API: conventional API routes
return 404, and the site's JavaScript only advertises an autocomplete endpoint
disallowed by robots.txt. The downloader therefore reads the public sitemap,
all theatre categories and their pagination, every author-directory letter,
play details, and author profiles. Sitemap entries also cover plays outside
the current category listings. Unique numeric URL suffixes identify plays;
title slugs and order numbers such as `RO 330` are not identities. Listing
and sitemap duplicates are fetched once per discovered play ID.

Requests use eight concurrent slots by default (`--concurrency`), a shared
100 ms minimum start interval (or a longer robots crawl delay), timeouts,
same-origin redirect validation, and bounded responses. Temporary failures
and HTTP 429/5xx are retried with logged backoff and `Retry-After` support.
Category totals must agree with the unique downloaded listing entries.
Failures leave the previous snapshot untouched; a successful snapshot is
written atomically with the existing snapshot helper. `--limit` intentionally
skips complete pagination/directory traversal and downloads only selected plays'
linked profiles. `--url` fetches one play and its linked profiles, whose work
lists supply role-labelled credits without a full catalogue crawl.
Stale play/profile URLs that explicitly return the theatre catalogue or author
directory are logged and retained under `unavailable`, with their entity types,
IDs and any listing evidence. They are reported separately and never imported
as fabricated texts or biographies.
HTTP failures, unexpected pages and redirects to a different play ID still fail
the download.

Descriptions and biographies use the existing Markdown extraction; cast
ranges, explicit zeros, contributors and explicit original titles use the
existing staged text fields. Do not equate player age groups with recommended
audience age. Unknown counts and languages stay unknown. Source observations
retain structured JSON-LD, category/listing summaries and credit lines,
duration, age groups, SKU, ordering details, rights notes, public links and
preview-PDF URLs. PDFs and full scripts are **not downloaded**. Biographies,
profile IDs, links and images are preserved in the snapshot and per-text source
metadata, not automatically merged into canonical person records. Publisher-
specific fields need no new database columns.

DTVer distributes works licensed from other publishers. Every observation
therefore belongs to the **DTVer source**, without inferring an original
publisher from SKU prefixes or the generic JSON-LD brand (prefix analysis:
[specs/dtver-order-prefixes.md](../../specs/dtver-order-prefixes.md)). Existing Rowohlt and
other publisher imports can match through the shared title/complete-author-set/
translation-credit resolver; DTVer source IDs remain independent.

Detail pages group authors, translators and adapters under the same “Autor”
heading. Role-labelled listing cards and author work lists disambiguate these
credits. Explicit original-title fields establish translations; a parenthetical
`(Original: ...)` in a description is used only with an explicit translator or
adapter credit, not as evidence that any renamed play is a translation. Explicitly identified
source titles and source authors establish `based_on` lineage. As in the
Rowohlt importer, “Von <original>. Bearbeitung von <adapter>” credits the
original author with the same work, so the adaptation's own title becomes the
`based_on` title (e.g. Shakespeare's *Hamlet*) and links an existing canonical
text. A bare “nach <author>” without a source title, unclassified roles and
inconsistent credits explicitly queue review. Category titles become
`genre_labels`; “Alter” is player age, not audience age. Raw
evidence remains available for review, especially for “Theater der Welt”.
Linked author IDs supply the profile's canonical name while retaining the
display credit. Initials and shared-surname shorthand are expanded only against
an unambiguous linked profile; unresolved fragments and unsupported inline role
annotations require review rather than creating incomplete person names.

No separate language editions were advertised by the inspected live pages or
sitemap. The downloader retains advertised language links and can enrich
English descriptions/title variants from an explicitly linked English page
with the same numeric play ID. Such a localized page is not proof of a separate
translated text. Only explicit text-language labels/translation credits set
text language; the HTML interface language and English-looking titles do not.
Dialect labels remain in category/source metadata rather than being coerced
to unsupported ISO codes.

## Theapolis

Theapolis uses a separate API export and imports accepted domain records directly.
Configure PostgreSQL before importing.

```bash
uv run python -m backend.ingestion.theapolis download --concurrency 10
uv run python -m backend.ingestion.theapolis images --concurrency 10
uv run python -m backend.ingestion.theapolis import
```

`download` now defaults to a local content-addressed SQLite archive at
`data/staged/theapolis.de/theapolis.sqlite3`. No Postgres writes are made by
archive download. Production pages are committed independently; rerun the same
command to resume, or pass `--restart` if the upstream pagination has drifted.
`--max-pages` is for testing and cannot replace a full snapshot. Completed
refreshes still enumerate the upstream list; Theapolis list deltas are not
assumed. Postgres import, however, applies only changed in-scope records after
the first successful baseline. It remembers its checkpoint per archive and
import scope. Keep using the same archive file.

When switching from legacy downloads, add `download --reuse-profile-cache` to
copy fresh lookup results from the existing PostgreSQL cache into the archive.
This only reads Postgres. Positive and negative lookups are then cached locally
for 30 days. Large batches of remaining cache misses scan the paginated public
profile directory instead of searching one name at a time; only unique exact
matches request profile details.

To start offline with an existing full export:

```bash
uv run python -m backend.ingestion.theapolis seed --json path/to/full.source.json
```

`download --json path.json` and `import --json path.json` retain the legacy
format. Both import paths preserve stable source mappings and then apply the
name and text matching described below.

### Cast and crew

The public production list exposes directors and creators, not complete cast
and crew. Normal archive `download` now also fetches the paginated JSON API
`/api/de/productions/{id}/participations` for every production missing fresh
credits; productions the list reports with `numberOfParticipants: 0` are stored
as confirmed empty without a request. Cast, characters, music, crew and assistants are retained, along with
the raw API evidence. Profile IDs are scoped separately from creator/director
IDs; missing profiles use participation-scoped IDs, never guessed name matches.
Different credit names for the same numeric profile ID retain one person.
A credit without a custom name (`usedNameCheck`/`usedName`) shows the profile's
main name, so the downloader fetches the official `name` from
`/api/de/profiles/{id}` only for credits with a custom name (about 2%), once per
profile with a 30-day SQLite cache; a deleted profile (404) keeps the fallback.
That name takes precedence; other observed names are stored in `Person.alt_names`
and stay unchanged in the production's source context and raw evidence.
Otherwise the name on most credits without a custom name wins; ties prefer
accents and umlauts, hyphenated names and spelled-out initials, then fewer name
parts. Thus `Clarke-Hasters` wins over
`Clarke`, `Hans Herbert Diehl` over `Hans H. Diehl`, and `Martina Mann` over
`Martina Beate Mann`. These rules select names within an established identity,
never merge separate people. Manual main-name edits are not overwritten;
an imported main name can change only while it still matches its previous
source observation. The importer logs name variants rather than aborting.
Archive imports link a legacy director/creator ID to a numeric profile ID when
both feeds agree on the production, credit name, role and Theapolis profile URL
without ambiguity. Explicit feed aliases take precedence. Remaining separate
people are merged by normalized name (see below). No new download is needed for
this matching when the archive already has both feeds.
The legacy `download --json` interchange export remains director/creator-only;
use the archive workflow for full API credits.

To backfill an already downloaded archive without downloading its list or
repeating biography lookups:

```bash
uv run python -m backend.ingestion.theapolis details
```

After upgrading, run `uv run python -m backend.db migrate`, then `details` and
`import` to populate official names and alternatives. The first updated detail
capture refreshes older participation-cache entries once; no production-list
redownload or database reset is needed. Older archives still import with fallback
name selection. A normal unchanged import does not backfill previously skipped
records.

Detail downloads default to 32 concurrent requests with connection reuse and
existing HTTP retry/backoff. Use `details --concurrency N` or
`download --detail-concurrency N` to change that separately from list/profile
concurrency. Successful responses and their cache checkpoints commit in bounded
batches, with a final flush on interruption or error. Rerun after interruption to resume;
fresh participation results are reused for seven days, independently of
production-list timestamps (which may not reflect cast changes). The first
backfill necessarily needs at least one API request per production; later
imports still apply only changed records. Empty cast is confirmed only after
validating all reported pages and counts. API errors fail the download without
sealing the incomplete run or losing previous observations.

The explicit authorized JSON Lines feed remains supported:

```bash
uv run python -m backend.ingestion.theapolis details --file authorized-credits.jsonl
uv run python -m backend.ingestion.theapolis import
```

One line per production, using the list production ID and stable provider
person IDs:

```json
{"production_id":"123","theapolis_detail_status":"parsed","theapolis_detail":{"credits":[{"person_id":"person-367","name":"Example Performer","role":"Spiel","character":"Hamlet"},{"person_id":"person-992","name":"Example Director","role":"Regie","legacy_ids":{"directors":"17"}}]}}
```

Only supply `legacy_ids` for provider-verified aliases; `creators` is the other
supported scope. Use `confirmed_empty` with `credits: []` for a verified empty
detail; omit unobserved productions. Missing and empty data do not delete any
accepted memberships. Raw observations stay in the archive.

Export the current PostgreSQL Theapolis source-credit titles and their frequencies:

```bash
uv run python -m backend.ingestion.role_titles role-titles.csv
```

The export counts exact recorded credit labels, including assistant and leadership
prefixes, in the latest approved production source observations. It excludes
legacy director/creator-only observations without detail credits. Gesang and
Sopran classify as singer, separate from actor; dancers and puppeteers also have
their own types. Conducting, choir direction, sound design, directing assistance
and directing leadership have distinct categories. Musiktheaterregie, Sopran,
Choreografie / Direktion and the mapped directing assistant/leadership titles
remain distinct credits. Performance and sonstige Musiktheater stay unmapped.
Existing records are not rewritten: public person types and production credits
are classified on read, but filters on stored person types still search the
original values. Already-canonicalized actor credits cannot be distinguished
from acting without consulting their source observations.

Default import uses the DACH filter. Use `import --all` for the full export.
`import` logs total wall time on completion or failure.
Theapolis sends country and sometimes a state or canton in `organization.location.country`.
The shared [`backend.locations`](../locations.py) helper resolves country codes,
English/German country names, and unambiguous ISO subdivision names offline using
`pycountry`, storing regions in `Organization.region` and countries in
`Organization.country`. A small alias list covers local spellings absent from
the package. Country-only labels leave the region unset; unknown or ambiguous
labels are retained as-is with `--all`. Reimport the latest snapshot to repair
previously imported region labels that still match their stored source observation.
Partial exports, such as `download --max-pages 1`, are not selected by default.
See the [product specification](../../specs/specification.md) for filtering,
matching, conflict, and resume behavior.

Production premiere types come from the API's `type.pill` (for example `UA`
or `DEA`), falling back to `type.name`, and are retained as tags alongside genre.
Downloads fetch organization descriptions through the paginated organization
directory, not one request per production. Public person `biographyText` and
`extraBiographyText` are preserved as descriptions; HTML is converted to Markdown.
Production descriptions are imported when supplied; the production list and
detail endpoints sampled in November 2026 did not expose one.
Existing nonempty descriptions are never overwritten.

Download again to collect organization descriptions and biographies. Older
positive profile-cache entries are refreshed once to include biography data.
Old exports remain importable and gain premiere tags from their raw source
metadata; new exports validate those tags and descriptions against staged JSON.

Every import merges Theapolis people with equivalent names (ignoring case,
accents, hyphens, and whitespace; director,
creator and profile records alike), unless the group contains two or more
distinct Theapolis profiles: those are treated as homonyms and left apart.
The survivor is the record linked to the Theapolis profile, so its URL stays.
Texts are merged when their normalized title (leading German/English article,
case, accents, whitespace and punctuation ignored) and their complete non-empty author set match; the merged text keeps the best
formatted title (heading case preferred, with deterministic tie-breaking).
Groups with other conflicting field values are skipped and logged for a manual
merge instead of aborting the import. Compatible Theapolis-only groups merge in
batches with their foreign-key references, source mappings, redirects, review
decisions, and audit history. Mixed-source identities, and texts with title
variants, lineage or library entries, use the reviewed merge path. Schema
migration `0006` indexes person references so matching does not scan every
credit table per name.

Theapolis production source links use the supplied slug when available.
Text review shows the source productions' permalinks when no direct work URL
exists, including for previously merged texts. Older links gain the slug when
their source observation is reimported.

To apply this matching to an existing database without importing:

```bash
uv run python -m backend.ingestion.theapolis merge-duplicates
```

To merge records manually, use **Verwaltung → Personen / Texte → Zusammenführen**.
Merging people also merges their compatible texts with the same normalized title
and complete non-empty author set, in the same transaction. Conflicting text
metadata is logged and requires a manual text merge.

To explicitly migrate stored pending Theapolis cases, back up the database first:

```bash
uv run python -m backend.ingestion.theapolis migrate-cases
```

Migration is idempotent and not run automatically. Ambiguous legacy IDs,
missing dependencies, or source collisions stop migration; resolve the reported
cases before retrying.

Other sources still use **Datenabgleich & Duplikate → Andere Quellen & gemeldete
Duplikate**; theatre-upload conflicts remain in **Produktionskonflikte**.
Download again to look up profiles skipped due to cross-role ID collisions.
Image downloads do not grant publication rights.
