# Product specification

## Purpose

TheatreDB is a source-backed catalogue for researching theatres, productions,
people and dramatic texts. Public browsing is separate from editorial
management and private user collections.

## Current functionality

- Search linked records and browse productions, theatres, people and texts.
- Follow credits, text versions, production histories and recorded sources.
- Record theatre seasons and production entries without implying that either
  is complete.
- Review source conflicts, duplicates and uncertain relationships before
  changing canonical records.
- Browse and filter production profiles and content using controlled taxonomy.
  Manual editorial choices survive imports.
- Edit multiple records in the normal management form: only changed fields
  are saved atomically. Shared list values can be removed or supplemented
  without removing individual values; differing free-text fields are disabled.
  Bulk foreign keys select existing records, while structured and protected
  assessment fields remain outside bulk editing.
- Keep a private reading/watch diary, ratings and lists for signed-in users.
- Export and import Open Repertoire v2 records; serve public catalogue reads
  through the read-only API.
- Run source-owned crawls through the management interface and worker.

## Data semantics

- Source observations and provenance are retained. Imports can fill gaps, but
  conflicting non-empty values and ambiguous identities require review.
- Missing records in an export do not imply deletion. Theatre snapshots are
  scoped to a selected organization.
- A theatre's historical names and other aliases belong to the same organization.
  Record their type, known date precision and evidence separately; an approved
  source-name mapping alone does not establish a name's period or type. Historical
  production labels require an unambiguous, fully covered premiere interval.
- A **text** is a specific language/version. Translation and adaptation links
  group related versions; `based_on` links separate works.
- A **production** is a staging, not an individual performance. Premiere dates
  and recent premieres are not evidence of scheduled or completed shows.
- A **venue** is a separate physical place with its own address and optional
  operator. An organization can use another organization's venue. A production's
  individual performance dates can be linked to different venues; the producing
  organization's address does not establish a performance location. Deleting a
  venue assignment leaves the date; removing a date removes its assignment.
  Existing organization venue names are migrated without copying the
  organization's address. The old names remain as import evidence, not the
  editable venue catalogue.
- Imported and editor-approved tags remain distinct. Published taxonomy is
  used for public facets; rejected suggestions do not become public tags.
- Description mentions link only to uniquely supported catalogue records.
  Ambiguous mentions remain plain text until reviewed; source descriptions are
  not rewritten.
- Theatre uploads and CLI imports strip trailing `*` from person names; names
  starting with `*` remain unchanged and enter person review. Theatre author
  credits split on commas; publisher author names retain their comma ordering.
- Production matching keeps different leading ordinal or trailing series
  numbers distinct. Existing review cases remain available for manual review.

## Detailed contracts

- [Importer workflows and source limits](../backend/ingestion/README.md)
- [Managed crawls](../backend/crawling/README.md)
- [Open Repertoire v2 mapping](open-repertoire.md)
- [Editorial data-quality assessments](data-quality.md)
- [Personal library and authentication](user-library.md)
- [Development and operations](development.md)
