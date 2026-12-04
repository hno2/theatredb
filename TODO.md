
- [ ] Images
- [ ] Merge with theatrekompass
- [x]
- [ ] Should seperate for productions in the future vs. already done.
- [ ] Default is Schauspiel, check all False Positives.
- [/] Texts can be multi-lang and might have multi-lang or alternative titles. Match them.
- [ ] Theatres can have shortcuts, findable. Give them
- [ ] Icons for sources, e.g. Wikipedia. --> Use Favicon
- [ ] Types of Theatre (Staatstheater: https://de.wikipedia.org/wiki/Liste_von_Staatstheatern)
- [x] Person with multiple roles in Prod shows up multiple times
- [x] Country import from theapolis contains both Bundesland as well as country
- [ ] Not all persons are imported from Theapolis (e.g. Cinderalla Example from BST)
- [/] Each Management Page should show the number of entries in general
- [x] THeapolis only import german ?
- [ ] Better Overview Page on the front
- [ ] Nice easy graph Hamlet over time
- [ ] Besetzung looks not nice, too much vertical space, not enough, at one glance?
- [ ] Better colour schema
- [ ] Production Page Tag styling
- [ ] Production Sort SChauspiel/Crew
- [ ] Handle/Understand Alt names Theatre/Person
- [ ] Fix Favicon
- [ ] Understand Wikidata mapping
- [ ] Page top level nav (go back to theatre, page before)
- [ ] Details sort by number productions, beschreibung shortened not in expander
## Sources
- [ ] TheatreBW
- [ ] Theaterverlage https://www.concordtheatricals.de/

## Performance / reuse follow-up

- [x] **Startup:** management pages still run migration/queue checks per rerun.
  Move checks to explicit startup; preserve reset/reinitialize behavior. No naive global cache.
  See [database lifecycle](backend/user_management.py) and [reset CLI](backend/db.py).
- [x] **CRUD reads:** paginate/filter in SQL; fetch selected entity's sources with a scoped join,
  not both full tables. Keep native Streamlit tables.
  See [generic management UI](frontend/management/uifactory.py).
- [x] **Text detail:** batch productions by family member; avoid loading every text just to
  render one family. See [text management](frontend/management/texts.py).
- [x] **People matching:** publisher missing-credit paths still scan all people per name.
  Reuse one request-local lookup; keep ambiguity checks and source identity boundaries.
  See [publisher imports](backend/ingestion/publishers.py) and [text resolver](backend/texts.py).
- [x] **Bulk text writes:** batch display-title lookups and scope lineage checks to affected paths.
  Preserve cycle validation, advisory locking and transaction visibility.
  See [model flush hooks](backend/models.py).
- [x] **Upload overview:** aggregate coverage in SQL; scope conflict counts and source reads.
  Overview currently loads productions, memberships and upload history into Python.
  See [import status](backend/import_status.py).
- [x] **Duplicate discovery:** reuse one session and batch production candidates and credits.
  Keep limits and explicit review. Retain individual queries for other types, where batching did not help.
- [x] **Large public lists:** add SQL pagination/search for organization overview; fetch only
  linked sources on organization pages. See [public views](frontend/views/).
- [x] **Crawler fetches:** measured on PostgreSQL 18.4. Combining checkpoint/cache reads
  did not reduce median crawl time (1,215 ms separate vs. 1,324 ms combined over 61 URLs).
  Retain separate sessions and independent HTTP-cache durability.
- [ ] **Cross-tab drafts:** lazy review tabs clean up inactive widgets. Add explicit draft
  persistence only if workflows need unsaved inputs across tabs; saved records unaffected.
- [/] **Deployment checks:** benchmarked local PostgreSQL 18.4 and smoke-tested installed
  Streamlit 1.67. Production network latency remains unmeasured.

## Personal library and authentication follow-up

- [ ] Enforce active admin checks at interactive backend mutation boundaries, not only in navigation.
- [ ] Recheck account status and OIDC token expiry on protected actions; clear personal state on logout.
- [ ] Mount OIDC secrets read-only in production and test a real provider login, identity persistence,
  and logout without exposing credentials.
- [ ] Test the library migration and concurrent writes against PostgreSQL.
- [ ] Add source-backed performance dates for upcoming/recent shows, distinct from premiere dates.
- [ ] Allow optional visit venues and partial dates; preserve venue details if productions change.
- [ ] Add playlist reordering with accessible controls and persistent positions.
- [ ] Provide personal-data export and an explicit account-deletion flow.

## My Collection UX (user journey follow-ups)

- [ ] **First visit / sign-in:** explain that visits, readings, ratings and lists are
  private; retain the intended collection action through sign-in and return to it.
- [ ] **Find the right entry:** distinguish text editions with author/language/year;
  distinguish similarly named productions by theatre and premiere precision. Offer
  a catalogue link when the bounded add-search results do not include the target.
- [ ] **Log and confirm:** after adding a reading/visit, reveal it in Tagebuch.
  Warn about an existing same-day visit without preventing genuine repeat visits;
  show explicit save/error status and offer undo for accidental additions.
- [ ] **Revisit and correct:** edit a visit's date or remove one directly from the
  timeline; keep the production-level review independent of repeat visits. Provide
  an explicit clear-rating action and explain that the review is not per visit.
- [ ] **Browse a long diary:** test alternating cards, mobile stacking and keyboard
  focus at 375 px; add a compact list alternative or year navigation if long histories are
  hard to scan. Preserve filter choices and unsaved review drafts across tabs.
- [ ] **Understand the map:** explain why readings, unspecified productions and
  theatres without coordinates cannot be mapped; keep hover/focus and filters
  synchronized. Do not imply theatre coordinates are the actual visited venue.
- [ ] **Organize lists:** show existing membership on each card, make existing-list
  selection versus new-list creation unambiguous, and support renaming/reordering
  only once the basic add/remove journey has been checked with users.
- [ ] **Plan from Merkliste:** move smoothly from a wanted text to a specific staging
  and then a logged visit; never label premiere hints as confirmed performance dates.

## Stretch
- [ ] Also have planned performances/ # number of performances
- [ ] Plus show overview via which theatres have a config.
- [ ] critiques form newspapers, access via archive.ph
- Rezensionen Zeit.de
- scrapAI
- Rezensionen https://www.ndr.de/kultur/buehne/theaterberichte

## Open Repertoire (ORIF) follow-up

See [specs/open-repertoire.md](specs/open-repertoire.md).

- [ ] Run migration `0012` against a PostgreSQL copy of production data (backup first); verify
  rewritten review payloads and crawl definitions, and test downgrade.
- [ ] Announce the API field renames to API consumers (breaking change), or add a deprecation note/version.
- [ ] Export all performance dates as ORIF events once source-backed dates exist (see library follow-up);
  then character names survive even without a premiere event.
- [ ] Month/year premieres are not exported: decide on a fallback (e.g. omit event, keep in description).
- [ ] Store a timezone per organization instead of assuming Europe/Berlin (AT/CH theatres).
- [ ] Map `dateModified` from entity/SCD2 history timestamps.
- [ ] Add ORIF fields we could source: images/`logo`, `offers`/tickets, accessibility, `contentWarning`.
- [ ] Export organization venues as event `location`s instead of the theatre address only.
- [ ] Import: use all `isBasedOn`/`workPerformed` works, not just the first; use event locations for venues.
- [ ] Bulk export endpoint (all productions of all theatres / since date) for feed consumers.
- [ ] Validate exports against the official ORIF JSON schema in CI (currently only checked manually).
- [ ] Contact Bühnenverein: register TheatreDB as ORIF producer/consumer; track ORIF v3 changes.
