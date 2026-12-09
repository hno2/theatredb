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
| Karlsruhe theatre blogs | Article snapshots only; no catalogue importer | `blogspot download` |

Commands are subcommands of `uv run python -m backend.ingestion.<module>`.
These are separate commands, not one shared invocation. The shared publisher
metadata service can also accept normalized records from other sources, but
there are no bundled downloaders for those publishers.

## Common workflows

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
Rowohlt and DTVer preserve source observations when a field cannot be
normalized safely. Rights notes describe publisher metadata; they do not grant
permission to perform a work.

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

## Review and managed crawls

Imports preserve conflicting source evidence for review rather than silently
overwriting curated values. Absence from a source snapshot is not a deletion
instruction. Theatre uploads and other-source proposals use their respective
review queues.

For scheduled or UI-managed crawls, see the
[crawler guide](../crawling/README.md). Crawls use the same theatre import or
review workflows and require a running worker.
