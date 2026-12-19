# Import data

Run commands from the repository root. Install scraper and importer dependencies:

```bash
uv sync --all-groups
```

Database imports use the PostgreSQL settings in the root `.env`. Downloads and
scrapes write local snapshots; they do not normally update catalogue records.
Review a snapshot, then run its import command or upload it for reconciliation.
There is no command that runs every source: choose sources explicitly and follow
their access terms.

## Available importers

| Source | Data | Commands |
| --- | --- | --- |
| Theatre websites | Productions, people, credits and programme data | `scrape` → `staged_to_db` |
| Theapolis | Theatre, production, person and text observations | `theapolis download` → `theapolis import` |
| Theatertexte | Publisher catalogue | `theatertexte download` → `theatertexte import` |
| Rowohlt | Publisher catalogue and metadata | `rowohlt download` → `rowohlt import` |
| Deutscher Theaterverlag (DTVer) | Publisher catalogue | `dtver download` → `dtver import` |
| BNN | Authorized article snapshots and critique records | `bnn download` → `bnn import` |
| Theaterkompass | Organization and critique snapshots and import | `theaterkompass download` → `theaterkompass import` |
| Nachtkritik | Article, roundup and comment snapshots only | `nachtkritik` |
| Karlsruhe theatre blogs | Article snapshots only; no catalogue importer | `blogspot download` |

Commands are subcommands of `uv run python -m backend.ingestion.<module>`.
These are separate commands, not one shared invocation. The shared publisher
metadata service can also accept normalized records from other sources, but
there are no bundled downloaders for those publishers.

## Common workflows

### Theaterkompass

`theaterkompass download` is incremental within its `--directory`: existing
organization and critique snapshots are reused, and each newly downloaded detail
is saved atomically under `.cache/`. Feeds and overview pages are still fetched
to discover new records; existing details are not refreshed automatically.
Requests allow up to three minutes for slow pages, with transient-error retries.
Exhausted detail requests are reported after processing the remaining records;
the command fails without publishing an incomplete snapshot. Rerun the same
command to retry missing details without downloading successful ones again.

### Theatre websites

Bundled scraper configs include `karlsruhe`, `stuttgart` and
`badische-landesbuehne`. Scraping saves staged JSON; select the target theatre
when uploading:

```bash
uv run python -m backend.ingestion.scrape scrape --config karlsruhe
uv run python -m backend.ingestion.staged_to_db \
  --json path/to/snapshot.json \
  --organization-name "Badisches Staatstheater Karlsruhe"
```

The upload also accepts an Open Repertoire v2 document. Matching stays within
the selected theatre. Reuploads are idempotent; ambiguous matches wait in
**Produktionskonflikte**. Missing credits do not delete existing credits.
Performance venue labels match case-insensitively against venue names. A unique
venue operated or explicitly used by the theatre is linked automatically;
multiple associated matches, matches elsewhere and conflicting existing links
require review. Unknown labels remain unlinked. Reviewed choices remain in
effect on reimport while the matching evidence is unchanged. Existing labels
are matched on import, not retroactively when a venue is added; managed crawls
skip unchanged records.
For productions tagged Schauspiel, Performance or Jugend, `Chor` imports as
an actor with character `Chor`; opera, musical and concert tags take
precedence. Reimports do not remove existing person types.

### Karlsruhe season programme and performances

The Karlsruhe adapter reads the published season programme and calendar,
including monthly performance dates, venue evidence, cancellations and
reschedules. It also stages season-specific premiere and revival entries;
these do not change a production's original premiere.

Accepted schedule updates replace only dates asserted by this source in months
checked. Manual dates and other-source assertions remain, and older snapshots
cannot roll schedules back. Bounded or failed crawls do not publish partial
schedules; full crawls can withdraw accepted productions missing from the
published programme. Unresolved struck-out performance times fail rather than
being guessed. The [crawler guide](../crawling/README.md) covers daily refresh.

### Theapolis

The default download is a resumable local SQLite archive. Import the archive
after download:

```bash
uv run python -m backend.ingestion.theapolis download
uv run python -m backend.ingestion.theapolis import
```

The default import scope is organizations in Germany, Austria or Switzerland
with at least two productions; use `import --all` for the full archive.
Downloads can be resumed by rerunning the command. Imports commit in batches,
so rerun after failure to continue safely. Director and creator IDs use
separate namespaces; conflicting identities stay available for review. See
[Theapolis details](../../specs/theapolis-downloader.md).

### Publisher catalogues

Run the matching downloader and importer from the table. For example:

```bash
uv run python -m backend.ingestion.theatertexte download
uv run python -m backend.ingestion.theatertexte import
```

Publisher imports fill missing canonical fields. Changed non-empty observations
and ambiguous text/person matches go to review. Theatertexte refreshes new
catalogue additions; it does not detect edits or withdrawals of older entries.
Theatertexte trusts distinct full author names and text titles: fuzzy similarity
alone does not require review or merge records. Conflicting metadata and ambiguous
identities still need review. Performance proposals keep the work-page source link,
map premiere types to tags, and separate direction credits from theatre names.
Explicit day, month and year dates retain their precision; ambiguous dates,
date ranges and entries without a venue remain source evidence.
Creator markers such as `Komponist:in` determine credit roles; separately listed
authors are retained. Sidebar `Mundart` adds keyword tags `Mundart` and, when
specified, `Mundart: <dialect>`. Music/instrumentation fields and the Musiktheater
category add the `Musiktheater` genre label without replacing other labels.
Explicit `Sprache` and `Originalsprache` retain all listed language codes,
including three-letter codes for historical languages and dialects.
Opera/musical labels also populate the canonical genre. Zero cast counts and
explicit ranges are preserved; flexible casting remains a note rather than a
guessed headcount. Work, publication, rights, scenery and additional notes,
instrumentation, catalogue numbers and duration are retained as text metadata.
Only an explicit fixed minute duration becomes a numeric duration; approximate
or ranged durations retain their source wording.
Import reparses retained sidebar evidence in older snapshots, so these fields
can be recovered by importing again without downloading. Missing HTML-only
evidence still requires fresh downloads. Changed non-empty imported metadata
requires review; no existing canonical values are overwritten automatically.
Parser fixes apply to new proposals; existing review cases are not rewritten.
Inferred originals retain the work-page and publisher source links, while source
record identities stay on the imported version. Rerunning the import fills missing
original source links. Explicit Rowohlt publisher links match across import orders;
conflicting existing links or metadata require review. Older Rowohlt source names
remain intact. Without a publisher link, normal title and author matching applies.
Linked German translations supply the public work-family
heading (most productions first, then title); the original title appears in italics.
Originals, translations and adaptations remain separate records; titles are not
translated or matched by language guesses.
Under **Datenabgleich & Duplikate → Theatertexte: Theater zuordnen**, admins can
map all pending cases for a source theatre name and city in one step. Only
remembered mappings and unique exact name+city matches are preselected; fuzzy
matches require an explicit choice. Mappings retain their audit decisions and
are reused by later imports. A reviewer may additionally save the source name
as an alternative or historical name, with optional dates and evidence; dates
are never inferred from performances. Use **Vorschläge
aktualisieren** after importing organizations; no queue reset or reimport is
needed. Reimport also preserves existing performance cases instead of creating
new ones when their organization match changes.
Rowohlt and DTVer preserve source observations when a field cannot be
normalized safely. Rights notes describe publisher metadata; they do not grant
permission to perform a work.
Rowohlt import also reads German contributor biographies from the retained play
responses, including older snapshots. It fills empty person descriptions only
for unambiguous credited matches; conflicting biographies or identities go to
review. English biographies remain in the source evidence.

### BNN articles

Use only with permission to download and retain article text. Export fresh
BNN-only cookies locally in Netscape format to the gitignored
`data/private/bnn/cookies.txt`; protect the file as a credential. Never commit
or share it.

```bash
uv run python -m backend.ingestion.bnn download \
  --cookies data/private/bnn/cookies.txt
uv run python -m backend.ingestion.bnn import
```

Imported articles are not published in the frontend. Review classification is
not inferred from search results.

### Karlsruhe theatre blogs

`blogspot download` saves snapshots only. It does not write catalogue records.
Use it only with permission to download and retain the authors' texts.

### Nachtkritik

`uv run python -m backend.ingestion.nachtkritik --limit 1` downloads a bounded
sample. Omit `--limit` to traverse the archive. Snapshots separate articles,
roundup paragraphs and comments; there is no importer or review screen yet.
The downloader stops rather than silently omit paginated comments. A manifest
records whether archive traversal completed.

## Review and managed crawls

Imports preserve conflicting source evidence for review rather than silently
overwriting curated values. Absence from a source snapshot is not a deletion
instruction. Theatre uploads and other-source proposals use their respective
review queues.

For scheduled or UI-managed crawls, see the
[crawler guide](../crawling/README.md). Crawls use the same theatre import or
review workflows and require a running worker.
