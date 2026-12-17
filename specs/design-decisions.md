# Design decisions

Short record of current design choices and constraints.

## Data integrity

- Keep each source record and its provenance. Apply unambiguous import changes;
  send ambiguous matches to review rather than guessing.
- Theapolis IDs keep director and creator namespaces separate. Its deliberate
  exact-name person merge (skipped when several distinct Theapolis profiles
  share the name) and title-plus-authors text merge are exceptions, not general
  identity rules; conflicting fields require a human merge.
- Productions with different known premiere years are separate, even when
  titles match. Unknown years still use normal matching checks.
- Text versions are separate from works. Resolve lineage and translator
  metadata through shared title and identity checks.
- Reject invalid text-language codes, self-links, and lineage cycles rather
  than silently dropping data.

## Operations

- Alembic migrations own the PostgreSQL schema. Review generated migrations:
  autogeneration cannot infer renames, enum changes, or data migrations.
- Back up before schema changes. Reset is destructive and intended only for
  deliberate database recreation.
- Crawl imports, payload hashes, and successful run state commit together.
  HTTP cache pages commit separately and may remain after a failed crawl.

## Performance and UI

- Entity URLs use single-segment name slugs with stable UUIDs (Streamlit has no
  nested routes). The name is cosmetic; renamed entities and old `detail?kind=…&id=…`
  links still resolve. Detail browser titles include the entity name.
- Detail return links use this browser tab's navigation history and exact source
  URL, including filters. Direct visits fall back to the relevant directory;
  unavailable browser storage leaves that ordinary keyboard-accessible link intact.
  Bind browsing filters, selected tabs and pagination to query parameters so they
  survive the new Streamlit sessions created by ordinary links.
- Keep page content just below Streamlit's toolbar. Detail navigation separates
  an explicit "Zurück zu …" action from the current entity type; production theatre
  links are labelled metadata below the title, not a second breadcrumb.

- Put catalogue search and direct-to-detail suggestions before borderless filters.
  Keep entity IDs in suggestions, including alternative text titles and duplicate names.
- Keep result counts and removable, value-labelled filter chips beside results, outside
  collapsed filter panels. Reset clears search and active filters, not sorting.
  Empty lists offer a reset or, in management, the "Neu anlegen" form.
- Show productions as bordered, fully clickable cards with linked headings and a
  right chevron. Keep theatre links independent and append missing cities inline.
  Group upcoming premieres by Berlin calendar date in responsive three-column grids;
  load six more at a time without repeating previewed entries in the main catalogue.
- Keep catalogue charts on the public statistics page, independent of catalogue filters.
- Batch text-family roots and joined credits; build graphs per request rather
  than keeping a stale global ORM cache.
- Use `jsonschema` Draft 2020-12 for AI JSON, local references only, and reject
  non-finite numbers.
- Match credit separators before trimming whitespace. Share parsing logic to
  preserve Unicode behavior.
- Use native Streamlit tabs and run only the active review panel. Save edits
  before switching tabs; inactive widgets follow Streamlit cleanup.
- Candidate matching is deterministic first: independent bounded text blocks
  are unioned before scoring, and hard identity conflicts cannot become
  high-confidence matches. The optional local/OpenAI-compatible reranker sees
  at most 20 conflict-free candidates and returns explanation only.
- Fast merge confirmation is separate from merge correctness: conflict-free
  text batches require exact title and complete identical author sets, commit
  atomically, and retain one guarded Undo token per merged pair.
- Text details separate metadata, work family, productions, and sources. Editing
  shows core fields first and collapses only empty secondary fields. Main genre
  remains one controlled category; genre details and keywords accept multiple
  existing or new values.
- Combine homepage metrics into one SQL statement. Keep counts live instead
  of adding cache invalidation.
- Show all matching organizations on the homepage without pagination. Only
  organizations with valid coordinates appear on the map.
- Inherit text credits from ancestors in memory after one fetch. Do not scan
  all people to recover display spelling or treat same-name people as one.
- Reuse validated publisher metadata and identity lookups when saving, while
  keeping standalone saves validated too.
