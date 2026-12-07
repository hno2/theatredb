# Product specification

## Purpose

TheatreDB brings theatre organizations, productions, people, texts, and source
records together for research. The interface provides public browsing and
administrative tools for imports, review, and data maintenance.

## Main workflows

- Browse theatre and production details, with source links.
  Production details link back using the theatre name alone, show description
  and cast together, and preview up to five related productions per group (same
  text, theatre, or director). The same-text list expands when more are available.
  Cast credits are grouped by task, with linked people on one line and character
  names in parentheses. Character names shared by everyone in a multi-person
  task group are omitted. Text credits sit under the title unless included
  with that person in the cast list. Related rows open
  individual productions; separate links open the theatre or director’s
  production list. The same-text and same-director cards include premiere
  counts and charts below their lists, with production titles on hover.
  Directly linked translations and adaptations have a matching card grouped
  by publication year. Sources appear at the bottom.
- Review theatre general information, scoped production-history coverage, and
  the current Spielzeit; browse assessment colours and filters on the overview.
- Manage explicit theatre-season programmes and people from organization
  management. A production may be recorded as a premiere or Wiederaufnahme
  with an optional season-specific date, including co-productions. Ensemble
  membership and multiple optional functions at the house are separate from
  production credits. Theatre pages show the recorded entries by season;
  neither programme nor ensemble is claimed complete. In organization
  management, one action adds unassigned house productions whose premiere
  intervals overlap 1 September through 31 August, including year-only dates.
  Existing season assignments are not overwritten; uncertain matches require
  editorial review, and Wiederaufnahmen are added manually. The current season
  is always selectable; editors can create further seasons even before adding
  entries. Productions may be removed from a season without deleting them.
- Search and filter productions across the full dataset.
- Management supports multiple selected records and a shared field overview:
  matching values are shown directly, differing values as “Mehrere”. Only explicitly
  chosen fields are saved, atomically for the whole selection. Lists can be appended
  without duplicates or deliberately replaced; bulk foreign-key edits select existing
  records only. JSON and protected assessment fields remain outside bulk editing.
  Productions use detail tabs for editing, Profil & Inhalt, and Cast & Crew.
  Bulk profile/content editing can add “Schauspiel” to every selected production
  without removing existing tags, or replace only chosen facets.
- Upload theatre production JSON. Conflict-free changes can be applied
  automatically; ambiguous matches wait for review.
- Import Theapolis data incrementally. Existing conflicting values are kept,
  missing details and credits are added, and absent export records are not
  deleted.
- Review other-source imports and reported duplicates before accepting them.
- Manage and merge organizations, people, productions, texts, awards, and
  sources. Conflicting person or text fields require an explicit choice.
- Run source-owned crawls from **Verwaltung → Quellen → Crawler**.

## Description mentions

- Read-only descriptions on person, text, theatre and production pages, directory
  entries, and production cards can link mentioned existing people, texts and theatres.
  Stored Markdown, exports, credits, and domain relationships remain unchanged.
- Matching uses names, person alternate names, and text title variants. Recorded
  authorship, production credits, theatre memberships and staging relationships
  disambiguate matches. A named play linked to the displayed person's recorded
  production can be linked even when several texts share that title.
- Only uniquely graph-supported, context-compatible matches link automatically.
  Medium-confidence names, equally connected versions and conflicting role/date
  evidence remain plain text until reviewed. A year may be writing, publication
  or staging evidence; ensemble wording does not create a membership.
- Hover or keyboard focus shows recorded metadata and a short description excerpt.
  Escape dismisses the preview; click/tap follows the ordinary detail link.
  Theatre visibility still follows the current verified-theatre filter.
- **Verwaltung → Datenabgleich & Duplikate → Erwähnungen in Beschreibungen** provides
  admin-triggered scans in pages of 50 descriptions and a separate review inbox.
  Choose a candidate or search for another existing record, then approve or reject
  with a reason. Scanning the same page does not duplicate cases or reset decisions.
  Public browsing never creates cases or modifies data.
- Decisions are bound to the description hash and parsed text span. Edited descriptions
  require a fresh scan; stale cases remain as history and display a warning.
  Relevant graph/target changes invalidate an open approval preview: refresh the
  evidence before deciding. Merged targets follow redirects; deleted targets do
  not produce links.
- Candidate labels are cached for at most 30 seconds; graph evidence, decisions,
  target existence and preview metadata are read fresh. Preview reads are batched
  by target type and repeated mentions reuse the same preview.
- The inline component renders ordinary source Markdown, including emphasis, lists,
  headings and tables, with raw HTML disabled and safe link schemes. Existing links,
  code and embedded HTML are not annotation targets. Streamlit-specific directives
  use native rendering without previews instead of losing their formatting.
  Private reviews, critics, rights/source notes and editable fields are not enriched.
  No external model or API is used; missed mentions and unavailable graph evidence
  are safer than guessed identities.

## Ingestion

- Standalone theatre scrapes write staged snapshots, never directly to the
  database. Validate and compare snapshots before uploading.
- Theatre uploads accept staged JSON or Open Repertoire v2 documents
  ([open-repertoire.md](open-repertoire.md)), match within the selected
  organization, validate the full file before writes, and are idempotent. Ambiguous production or text matches
  wait for review; missing credits do not delete existing data.
- Publisher text metadata may come from supplied records or HTML. No live
  publisher crawling is bundled. Known identities may fill blanks; changed
  non-empty metadata waits for review.
- Theapolis imports use source IDs prefixed by `directors:` or `creators:`.
  Default import includes German, Austrian, or Swiss organizations with at
  least two distinct productions in the snapshot; `--all` selects the full
  export. The full snapshot and source URLs are validated before writes. Imports
  run in batches of up to 500 organizations, people, then productions. Committed
  batches survive failures; rerun to resume without duplicates.
- Imports fill missing values and credits, preserve conflicting values in source
  observations, and never delete records missing from an export. Unchanged
  observations do not rewrite entities or credits; newer snapshots still
  advance observation timestamps. Embedded NULs are removed from text values
  with warnings, but NULs in source IDs reject the import.
- Production character names `Spiel`, `Ensemble`, `diverse Rollen`,
  `verschiedene`, `verschiedene Rollen`, and `Hauptrolle` are stored as empty
  (case-insensitive, ignoring surrounding whitespace). Task names and raw source
  observations remain unchanged. Existing character labels are backfilled.
- Person names lose leading `nach` / `frei nach`, including source phrases such
  as `frei nach dem Buch/Film von`, and leading `von` before a full name
  (case-insensitive). The shared model gate applies before validated imports and
  ORM inserts/updates, including secondary names. Prefix-only names are rejected;
  particles inside names remain unchanged.
- Theatre imports and publisher credit lookup reuse names differing only in case,
  accents, hyphens, or whitespace, including recorded secondary names. Theatre
  credits also match missing/expanded middle initials when exactly one person in
  that production matches; first names, surnames, and suffixes must still agree.
  Incoming spelling variants become secondary names. Structured initial matching
  uses `nameparser`; unconstrained fuzzy similarity never establishes identity.
  Existing-person duplicate discovery uses the same rules and still requires review.
  `python -m backend.db normalize-people` previews an existing-data cleanup;
  `--apply` performs compatible merges with references and audit history retained.
  Conflicting metadata/source IDs and ambiguous initial matches are not auto-merged.
- Production import review can omit any incoming-only person credit, including
  links to known people, for the current decision. Select one or more rows in
  the new-links table and use Streamlit's native delete action. Person names,
  functions and character names can be corrected inline, and new rows can add
  people (including coauthors split from a combined name). The read-only result
  column and field comparison update after every confirmed change, using the
  same validation and matching as save without writing to the database.
  Edits rerun only the merge screen, not the surrounding queue. Each preview
  reuses a lightweight person-name index within its request; subsequent previews
  and save still read fresh database state.
  Invalid drafts show errors and cannot be saved. Corrections are not applied
  as renames of existing people.
  Changing a person's identity drops the original profile URLs and biography
  from that credit. Existing credits appear separately in a
  read-only table and cannot be omitted. Omitted authors/translators are also
  excluded from incoming text metadata, and the decision records the omitted
  preview indices, edits and manually added credits.
- Theapolis intentionally merges people with equivalent normalized names,
  including records from earlier imports, unless the group has several distinct
  Theapolis profiles. This can merge different people who share a name. Texts
  merge on normalized title plus identical non-empty author set. Groups with
  conflicting fields are logged and left for manual resolution. Compatible Theapolis-only groups merge in bounded transactions
  with references, source identities, redirects, decisions, and audit history
  preserved; groups involving other sources retain the reviewed merge path.
  Other-source matching uses its own review workflow.
- Reviewed person merges also consolidate affected texts when normalized titles
  and complete, non-empty author sets match. Heading-case titles are preferred;
  productions, other credits, sources, redirects and audit history are retained
  in the same transaction. Conflicting text metadata is logged and left for
  manual resolution; different coauthors or non-author credits alone never
  establish a match.
- Shared text matching in theatre JSON, publisher, and Theapolis imports ignores
  leading German/English articles (`der/die/das`, inflected forms of `ein`,
  `a/an/the`), case, accents, punctuation (including German/English quotation
  marks), and whitespace. German umlauts match
  `ae/oe/ue` spellings, and `ß` matches `ss`, including in combination with article
  and punctuation normalization. Broader title equivalence
  requires identical, complete, non-empty author identities. Display titles remain
  intact and attested variants are retained. `python -m backend.db normalize-texts`
  previews equivalent-title duplicates; `--apply` atomically merges compatible
  groups with references and audit history. Conflicting metadata/source IDs,
  translators/adapters, known languages, or source-work lineage prevent automatic
  consolidation.
- **Verwaltung → Texte → Fassungen aufräumen** searches candidates and a separate
  original work, then reviews relationship and author-credit changes in batches.
  Suggested selection requires matching title keys and complete known author
  identities; publisher credit observations can suggest translator/adapter
  roles. Editors can change each credit action and must preview before saving.
  Source links and production text IDs stay untouched; no texts are merged.
  Conflicting work families and changed previews are rejected. `Vorlage / nach`
  remains a separate work and does not rewrite author credits. **Kein Bezug**
  records a reversible review decision without changing credits or lineage;
  previously rejected candidates can be shown and reconsidered.
- Theapolis premiere types (including `UA`) become production tags.
  Organization directory descriptions and public person biographies are
  downloaded and fill empty descriptions; supplied production descriptions
  follow the same rule. Missing descriptions are not invented.

## Managed crawls

- Each `Source` owns its crawler configuration and run history. At most one
  run per source can be active.
- Theatre crawls use the theatre import workflow; generic source crawls create
  review proposals. Unchanged payloads are skipped.
- Requests stay on the configured origin and are bounded and rate-limited.
  Successful imports, payload hashes, and run success commit together.
- Failed or cancelled runs do not publish partial domain data. HTTP cache pages
  may still be saved; crawl artifacts live under `data/crawls/`.

## Texts and works

- A **Text** is a readable or licensable version. Alternative titles and
  languages belong to that version; its display title is searchable too.
- `languages` is an ordered list: first language is primary, `[]` means
  unknown, and `mul` means multilingual or unspecified. Alternative titles may
  include a two-letter language code. Genres are `play`, `musical`, `opera`,
  `novel`, `film`, or `other`.
- Translations and published adaptations form a work family.
  **Vorlage / nach** links separate works, such as a novel and its musical.
- Self-links, duplicate links, and cycles are rejected. Director-specific
  production adaptations remain credits unless published as their own text.
- Text management shows credits, related works, versions, and productions.
  Ambiguous imported matches wait for review.
- The administrative review desk has counted queues for productions, people,
  texts, organizations, and awards, including text-link and lineage proposals.
  A case selector and previous/next buttons navigate without making a decision;
  alternative matching records can be selected separately. Reviews show source
  links, titles, credits, and a colored side-by-side field comparison, including
  publisher observations that only fill blanks. Left/right actions choose
  preferred values (and the surviving duplicate); links open original records
  for editing. Arrow keys trigger the three review actions outside interactive
  controls. For duplicate and source-proposal reviews, **Beide behalten** runs
  in the PostgreSQL background worker and leaves the next case available
  immediately; theatre-upload production decisions run synchronously. Decisions retain transaction,
  validation, history, dependency, and stale-preview checks. Duplicate discovery
  and manual submission work for all five types.
- Publisher matching automatically accepts one normalized title and complete
  author-set match, and creates genuinely new texts. Partial or ambiguous
  matches and similar titles with the same authors wait for review. Ambiguous
  people become individual credit-review cases without stopping an import or
  merging namesakes. Known metadata conflicts still require review.
- A text may have a `description` (blurb/synopsis). Imports fill it only when
  empty; it shows on the text detail page.
- Text publisher metadata includes `subtitle`, `keywords`, `genre_labels`,
  `suggested_min_age`, `cast_note`, and independent `women_min/max`,
  `men_min/max`, `total_cast_min/max` requirements. Counts are nonnegative;
  zero differs from unknown and each minimum must not exceed its maximum.
  Free-form publisher genres do not replace the canonical genre vocabulary.
  Imports fill blank fields only; changed known publisher observations require
  review. Full Rowohlt API responses are retained as source observations,
  including values too inconsistent to normalize safely.
- Rowohlt descriptions are Markdown in German (`description`) and English
  (`description_en`). English subtitles and cast notes use `subtitle_en` and
  `cast_note_en`. Missing translations stay unknown. Publisher rights/material
  flags (`is_free_for_school_amateur_play`, `is_novel_or_film_material`,
  `released_for_udse`, `has_role_book`, `foreign_rights`) are nullable booleans;
  false is preserved. Markdown rights notes use `school_amateur_note` and
  `foreign_rights_note`; these records do not grant performance permission.
  Rowohlt's explicit `originalTitle` creates a translation edge to the original
  work even if translator credit is absent; the source language remains unknown
  unless stated. A previously unlinked version may be linked automatically
  when the title, complete author set, original, translator identities, and
  metadata are unambiguous. Competing translations or conflicts wait for
  review. Confirming a source-work link for a version without known translator
  or adapter credits keeps the selected text and adds the incoming credits,
  rather than creating another version. Available-translation and premiere text
  is stored as Markdown notes, never mistaken for a specific translated edition.

## Production taxonomy

- Controlled vocabulary in `backend/taxonomy.py`, synced into `Tag` on every
  migrate. Two layers: **Profil** (form, premiere, practice, audience, context)
  and **Inhalt** (theme, period, setting, reference). Inactive codes stay for
  history.
- `ProductionTag` stores one row per production and code with status
  (`published`, `suggested`, `rejected`), origin (`manual`, `source`, `model`),
  evidence, and audit fields. Legacy `Production.tags` are mapped through
  vocabulary aliases on flush; unmapped strings stay legacy-only.
- Precedence: manual decisions are never overwritten or deleted by source
  mapping; source rows follow the legacy tags; model rows are suggestions until
  reviewed. Merges keep the manual row when both productions have the code.
- Public filters and badges only use `published` rows.
- The production catalog's legacy keyword filter excludes aliases already
  covered by controlled facets and is hidden when empty. Source tags are retained
  for provenance and card pills. Profiles retain unmapped keyword pills alongside
  published taxonomy badges without resurfacing rejected controlled aliases.
- Codes whose meaning matches a GND subject heading carry its URI in `Tag.uri`
  (`GND_CONCEPTS`); codes without an exact equivalent stay local.

## Optional integrations

- GND (`backend/gnd.py`, lobid-gnd API, CC0) and Wikidata (`backend/wikidata.py`)
  are the authorities for people, texts and theatres, behind one provider
  interface (`backend/authority_match.py`). Selecting a person, theatre or
  family-root text in management looks both up automatically (linked record,
  else name search, cached for a day) and shows them side by side: a selectbox
  per authority (with "— nicht übernehmen —") and an "Eintrag öffnen" link. The
  chosen GND record's Wikidata link preselects that item. If the two records
  name each other they are shown as matching; if one names a different ID,
  applying is blocked. One click ("Bestätigen & übernehmen") links both IDs as
  reviewed `EntitySource`s in one transaction and fills blank fields only: person
  life dates, gender and up to 10 Latin-script same-surname variants; text
  creation/publication dates, genre (GND work form), titles, authors/composers
  and selected direct predecessors (`based_on`, one hop, one list for both);
  theatre founding and closing dates (GND predecessor/successor bodies are only
  reported); a blank description from Wikidata. Dates keep the most precise
  agreeing value whatever the source order (1749 and 1749-08-28 give the day);
  other differences are reported as conflicts. Same-name local records are reported, never merged.
- High confidence needs evidence beyond the name: a GND↔Wikidata cross-link
  (GND `sameAs`, Wikidata P227), or an exact name/title plus a matching life
  year, an author already linked to the same authority, or the theatre's city
  as GND place of business — and exactly one hit may pass. The panel marks
  such a hit; **Normdaten-Abgleich** runs this in bulk (batches, resumable),
  lets editors untick proposals, and applies them without lineage. Run people
  first so texts can use linked authors.
- The lineage form can still create a text stub from a Wikidata search hit.
- `Person.gender` is `m`, `f`, `none` (explicitly none), `div` or empty
  (unknown).
- AI is off unless `AI_BASE_URL`, `AI_API_KEY`, and `AI_MODEL` are all set.
  Each AI action requires opt-in. Suggestions go through review and cannot
  create candidate IDs. Suggested titles stay unverified until a database or
  Wikidata label confirms them.
- Publisher extraction accepts supplied HTML and CSS rules. Site-specific
  crawling rules need verified fixtures.

## Personal library and authentication

Signed-in users keep a private library: **Merken** (wish list), **Gelesen**
(texts), **Gesehen** (visits, optionally with production and date), 1–5 stars
with a private Rezension, and named lists such as **Must see**. Actions sit as
an icon row on text and production pages; **Meine Sammlung** shows Merkliste,
Tagebuch (including ratings/reviews) and Listen, each with a count badge. The diary
is a continuous vertical date spine with cards and muted dates alternating
left/right, shared catalogue styling, search and filters,
and the existing hover/focus-linked theatre map. Undated visits and opinions without
a visit are grouped under **Ohne Datum** below the dated timeline; the map follows
the diary filters and represents theatre
locations, not confirmed performance venues. An expandable add action searches
productions/texts to log a watch/read directly, and collection cards can add entries
to existing or new lists. Cards share right-aligned, borderless visit, bookmark,
rating and list icons in the same final row as the rating (or entry type).
Controls use equal 16px icon boxes, centered in 24px click targets, without
redundant popover chevrons. Ratings vertically center equal-size stars and an
explicit `3/5` count;
only the bookmark action removes a wish. Tabs have stable URLs
(`?tab=merkliste`, `?tab=tagebuch`, `?tab=listen`) independent of count badges.
Anonymous visitors browse freely and get a
gentle login nudge. Sign-in uses native Streamlit OIDC; `THEATERDB_DEV_AUTH=1`
gives local admin access. Catalogue management is admin-only.

A wanted text lists productions of its work family (translations/adaptations)
grouped as upcoming, recent or past premieres. These are premiere dates, not
confirmed performances; real show discovery needs a source-backed performance
extension. Full design and deviations: [personal-library specification](user-library.md).

## Data-quality assessments

The [data-quality specification](data-quality.md) defines editorial
verification, scoped production-history coverage, current-Spielzeit checks,
and overview map colours. Assessments are explicit, independently dated actions
with SCD2 history, not scores inferred from imports. Organization management
defaults to the current Spielzeit and reuses the theatre's programme URL as
evidence. Conflicting assessments require grouped choices during merges.

See the [ingestion guide](../backend/ingestion/README.md) and
[crawler guide](../backend/crawling/README.md) for operational details.
