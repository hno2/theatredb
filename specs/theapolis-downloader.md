# Theapolis importer

## Workflow

`backend.ingestion.theapolis download` captures the source in a local,
resumable SQLite archive. `import` applies observations to PostgreSQL; download
does not write catalogue records. `details` can backfill cast and crew evidence
for an existing archive.

The importer processes changed observations in batches. A failed run can leave
earlier batches committed; rerunning the same archive resumes without duplicate
records. The default scope is DACH organizations with at least two distinct
productions. `import --all` selects all organizations in the archive.

## Identity and preservation

Director and creator IDs have separate source namespaces; participation-profile
IDs are separate from both. IDs, not display-name similarity, establish source
identity. Equivalent-name merges are limited to unambiguous groups; distinct
Theapolis profiles with the same name remain separate. Conflicting metadata
stays available for manual review.

Imports fill missing descriptions, credits and other fields without deleting
records or credits absent from the source. Conflicting canonical values are
preserved alongside source evidence. Text matching requires an equivalent
normalized title and the same complete, non-empty author set.

The archive workflow is the supported path for full cast and crew data. The
legacy two-file JSON export contains directors and creators only.
