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

## Local MCP editor

The stdio server is separate from the public API. Run it from a trusted local
checkout with the database environment configured, after applying the usual
database migrations. Example VS Code `.vscode/mcp.json`:

```json
{
  "servers": {
    "theaterdb": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--locked", "--group", "mcp", "--group", "ingest", "python", "-m", "backend.mcp_server"],
      "env": {
        "THEATERDB_MCP_ACTOR": "my-editor",
        "THEATERDB_MCP_IMPORT_ORIGINS": "https://my-theatre.example"
      }
    }
  }
}
```

`THEATERDB_MCP_ACTOR` labels writes as `mcp:<actor>`; it is not an authentication
mechanism. The local process uses its configured database credentials. Do not
expose it over HTTP or share those credentials with untrusted clients. For URL
imports, explicitly allowlist trusted HTTPS origins (space-separated), including
any allowed redirect destinations. The server does not fetch link targets when
adding external sources. Extraction sends evidence to the configured Easy Edit AI
endpoint; only submit material that endpoint is allowed to see.

- Use `find_duplicates` or `search_similar` for IDs, then `preview_merge` and
  `merge_duplicates` for the same person, text or organization. Use `add_alias`
  for an alternate spelling or title; use `link_text_lineage` for a distinct work
  such as *Hamletmaschine*, derived from *Hamlet*. Credits, production works and
  GND/Wikidata identities have separate link tools.
- Use `extract_productions` with text or a URL, then `create_production` for
  each new production. Supply the theatre ID and resolved existing person/work
  IDs in the returned credit/work order. The server does not silently create
  master records, rewrite work authorship, or update a similar production.
  Proposals with missing or ambiguous matches stay in the existing Easy Edit
  review flow.
- Applied edits return an undo ID. `changelog` shows the operator's recent
  changes; `undo` records the reversal without erasing history. Undo refuses
  to overwrite later edits or remove later dependencies. Reversing a new
  production returns its proposal to pending and leaves the linked people and
  works intact.
