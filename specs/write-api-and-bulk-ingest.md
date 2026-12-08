# Write API and bulk ingestion

## Current state

The public API is read-only. There is no public write API or durable import-job
service.

`EntityWriter` and session-bound reconciliation/import commands provide a
shared persistence boundary for in-process callers. Commands validate and
record history in the caller's session but do not commit. The Streamlit action,
CLI or worker owns the transaction. Existing wrappers retain their current
session and commit behavior.

Theatre imports use the staged production workflow. Other sourced records use
review proposals; Theapolis keeps its source-specific archive, batching and
checkpoint behavior. These pipelines must not be replaced with generic
name-based upserts.

## Requirements before exposing writes

- Authenticate and authorize each operation with a verified user or service
  identity. Never trust actor IDs or permissions supplied in a request body.
- Use resource-specific schemas and backend validation, not unrestricted ORM
  CRUD. Keep importer evidence distinct from explicit editor changes.
- Preserve scoped matching, review cases, provenance and audited history.
  Missing records in a submitted snapshot must not imply deletion.
- Make submission durable and idempotent before returning acceptance. Commit
  domain changes, review outcomes and job success together; bound each job and
  report partial progress only when partial commits are intentional.
- Protect concurrent edits with explicit revisions or equivalent locking.
  A preview is advisory unless its evidence is revalidated at commit.

The detailed route design and delivery plan are intentionally omitted until a
write API is approved and scoped.
