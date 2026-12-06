# PostgreSQL and Streamlit performance

Local benchmark, 2026-12-02. Intentionally uncommitted.
Branch: `perf/postgres-search-load-times`.
PR branch: `perf/public-search-performance-pr` (five improvements only; see final appendix).
Existing user changes remain uncommitted and form the benchmark baseline.

## Method

Existing PostgreSQL 18.4 database, approximately 1.69 GB: 114,224 productions,
92,988 people, 68,922 texts, 621,557 production credits, 1,321,327 history rows.
Seven timed iterations after one warm-up, same local process and SQLAlchemy pool.
Median and observed p95 (maximum of seven), not statistically robust production SLOs.
SQL statement counts include ORM loads. SELECT plans captured with
`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`. No production credentials/data exported.
Raw timings and plans are in the Copilot session files, outside the repository.

Streamlit measured through an isolated localhost instance's agent API, not browser
paint/network time: first navigation plus three reruns. Cold imports and shared
caches affect first-navigation comparisons. Existing instance on port 8501 untouched.

## Baseline

| Workload | Median ms | Observed p95 ms | SQL calls |
|---|---:|---:|---:|
| Theatre catalog, production count | 24.39 | 46.58 | 2 |
| Production catalog | 30.89 | 33.64 | 3 |
| People catalog, production count | 406.30 | 788.55 | 2 |
| People catalog, name | 963.70 | 1650.70 | 2 |
| Text catalog, production count | 162.57 | 349.03 | 4 |
| Text catalog, name | 64.91 | 72.60 | 4 |
| Production search: Hamlet | 334.23 | 566.99 | 3 |
| Production search: Hamlet Karlsruhe | 392.04 | 467.75 | 2 |
| Production search: theatre=Schaubühne & Hamlet | 446.35 | 571.45 | 2 |
| Person search: Brecht | 424.27 | 508.36 | 2 |
| Production suggestions: Hamlet | 212.47 | 278.73 | 1 |
| Pending review queue | 20.64 | 39.50 | 1 |
| Text review queue | 23.06 | 50.68 | 1 |
| Production detail graph | 1438.16 | 1607.79 | 2390 |
| Person detail graph | 4082.01 | 4264.38 | 4938 |
| Text detail graph | 22.65 | 24.19 | 15 |
| Theatre profile | 70.19 | 73.70 | 10 |

Baseline searches `Hamlet Karlsruhe` and `theatre=Schaubühne & Hamlet` return zero:
fixing their semantics must be reported separately from same-result speedups.

| Streamlit page | First navigation ms | Median rerun ms |
|---|---:|---:|
| Home | 1576.59 | 143.66 |
| Productions | 675.82 | 263.24 |
| People | 1841.13 | 591.39 |
| Texts | 552.08 | 265.86 |
| Production detail | 2211.70 | 1747.35 |

## Improvements

Each section records its commit, exact change, validation and benchmark
comparison. Semantic/vector search is explicitly out of scope.

### 1. Batched detail graphs

Eager-load relationships by requested depth; batch polymorphic source links instead
of querying twice for every serialized entity. Existing graph shape, redaction,
redirects and depth/cycle behavior preserved.

| Workload | Baseline median ms | After median ms | Change | SQL before / after |
|---|---:|---:|---:|---:|
| Production detail graph | 1438.16 | 230.10 | -84.0% | 2390 / 33 |
| Person detail graph | 4082.01 | 362.88 | -91.1% | 4938 / 29 |
| Text detail graph | 22.65 | 40.05 | +76.8% | 15 / 13 |

Small text graph regressed by 17 ms in this run; eager-loading overhead is not
free. Unchanged theatre profile also rose 70 -> 132 ms during the same run,
showing local timing variability. Final measurements will recheck both.
Person page UI exceeded the agent API's 30-second wait: graph optimization alone
cannot solve unbounded rendering of a prolific person's productions/collaborators.

Commit: `befcf7c`.

### 2. Catalog aggregation and covering indexes

Page name-sorted IDs before counting their productions; restrict selective
search counts to matching owners. Keep full-table aggregation for count-sorted,
unfiltered results. Migration `0023` adds a 27 MB person/production covering
index and a 2.4 MB production/text lookup index. Applied locally; Alembic reports
no schema drift. Normal transactional index creation needs a maintenance window
on a busy deployment.

| Workload | Baseline median ms | After median ms | Change |
|---|---:|---:|---:|
| People catalog, name | 963.70 | 15.04 | -98.4% |
| Theatre catalog, name | 23.27 | 10.02 | -56.9% |
| Text catalog, name | 64.91 | 51.82 | -20.2% |
| People catalog, production count | 406.30 | 204.83 | -49.6% |
| Text catalog, production count | 162.57 | 97.42 | -40.1% |

Unchanged production catalog varied from 31 to 47 ms; no speedup claimed there.
77 focused catalog/API/graph tests pass; lint and type checks pass. Distinct-credit
counts, empty/deep pages, totals and output shapes preserved.

Commit: `83c6a7f`.

### 3. Shared indexed public search

Migration `0024` installs `pg_trgm` and seven GIN expression indexes. Normalization
is a deterministic, versioned SQL/Python algorithm (Unicode decomposition, accent
removal, German umlaut/digraph folding), not a mutable `unaccent` dictionary
misdeclared immutable. Typo matching uses transaction-local word similarity 0.4;
short terms and explicit filters use substring/exact predicates. Import identity
rules are untouched. SQLite retains normalized substring matching only.

Public search uses AND across title/theatre/city and supports quoted phrases,
theatre/city/country/tag/genre/language/kind fields. A new `/suche` page groups all
entity types, favors exact/word matches, and maps supported structured terms to
existing catalog filter widgets in result links. Other structured terms stay in
the catalog's query. Invalid syntax is shown explicitly (HTTP API: 422).

| Workload | Baseline median ms | After median ms | Results before / after |
|---|---:|---:|---:|
| Production search: Hamlet | 334.23 | 143.37 | 398 / 516 |
| Hamlet Karlsruhe | 392.04 | 166.86 | 0 / 1 |
| theatre=Schaubühne & Hamlet | 446.35 | 72.10 | 0 / 2 |
| Göthe (production) | 373.99 | 174.52 | 0 / 776 |
| Brecht (person) | 424.27 | 140.90 | 114 / 532 |
| Production suggestions: Hamlet | 212.47 | 117.17 | 5 / 5 |

Hamlet search is 57.1% faster while returning additional typo candidates;
suggestions 44.9% faster. Comparisons include intentional semantic expansion
and are not same-result speedups. Plans confirm trigram and organization-ID
index scans. A preliminary run at PostgreSQL's stricter default word threshold
took 37 ms, but missed the intended Brcht/Brecht typo; those timings were rejected.

First implementation regressed to ~757 ms: an OR spanning production and theatre
predicates forced expensive normalization scans. Replaced with UNIONed indexed
ID sets before joining; final implementation above, not that regression.
PostgreSQL rollback-only integration tests and SQLite/UI tests cover terms,
phrases, fields, aliases, literals, UUIDs, errors and normalization parity.

Commit: `e53fafc`. 92 focused tests pass (2 intentional backend-specific skips).

### 4. Lazy hidden public content

Person tabs now execute only the selected body; collaboration groups are paged
(12 per group type), and production lists inside group expanders load on demand.
Technical JSON/ORIF payloads are built only when expanded on person/production
pages. Person UI requests only depth-1 profile data; its separately loaded full
production/collaboration data and HTTP API graph depths remain unchanged.

| Streamlit workload | Baseline | After | Notes |
|---|---:|---:|---|
| Production first navigation | 2211.70 ms | 2035.30 ms | Cold imports confound this comparison |
| Production median rerun | 1747.35 ms | 392.07 ms | -77.6%; includes graph optimization |
| Person first navigation | >30000 ms | 508.85 ms | Baseline timed out, not an exact speedup |
| Person median rerun | unavailable | 490.04 ms | Public data caches bypassed |

The benchmarked person has 986 productions and 5,563 cast/team credits: returning
all data for client-side filters/collaborations costs ~1.6 s under cProfile, before
UI work. 54 focused public-view tests pass, including tab switching, later pages,
explicit technical expansion and biography/filter behavior.

Commit: `aef2f03`.

**Measurement correction:** the first UI runs after edits retained old imported
modules in the running server (3,616 expanders, ~2.68 MB person snapshot).
Their apparent lazy/cache timings are rejected. The table above comes from a
fresh server with the final lazy renderer and all new public data decorators
bypassed. It returned only three expanders and a ~95 KB person snapshot. Final
cached measurements below also use a fresh server with file watching disabled.

### 5. Bounded public-data caching

A shared 64-entry `st.cache_data` pool stores detached public catalog pages,
suggestions, graphs, people-production snapshots, organization profiles, taxonomy,
catalog summaries/facets and text stagings. TTL: 30 seconds, memory only.
Each key includes loader identity, database-engine identity, local commit revision
and all query arguments. SQL filter keys include compiled values, but execution
still uses the original bound SQLAlchemy expressions. Equivalent person sets
share a key; text premiere-status keys include today's UTC date.

Successful outer SQLAlchemy Session commits invalidate all public reads in the
same process. Nested savepoints and rollbacks do not publish a new revision.
Other-process crawler/API/SQL changes have at most 30 seconds of cache staleness
on the next read. Returned values are independent copies. Private library,
authentication and management/API entity reads remain uncached.

| Streamlit median rerun | Baseline ms | Lazy, no new cache ms | Cached ms | Cache vs lazy |
|---|---:|---:|---:|---:|
| Production detail | 1747.35 | 392.07 | 191.07 | -51.3% |
| Person detail | timed out | 490.04 | 213.27 | -56.5% |
| Text detail | not captured | 193.82 | 152.78 | -21.2% |
| Unified search | did not exist | not captured | 128.19 | not comparable |

Final person first navigation: 738.60 ms; text: 187.85 ms; unified search:
419.23 ms. The first production navigation in a newly booted worker was
3397.50 ms, including cold imports/cache serialization: **no cold-start speedup
claimed**. Caches improve repeat reads, not initial imports. Measurements are
agent-API completion, not browser paint.

Final catalog UI medians: productions 192.20 ms (baseline 263.24), people
131.32 ms (591.39), texts 153.75 ms (265.86), home 147.44 ms (143.66).
First navigation to these warmed-worker pages: 755.14, 945.92, 400.26 and
504.26 ms respectively; shared-process import/cache history makes them less
comparable than repeat reads.

Six cache tests cover zero-SQL repeat reads, independent mutable results,
filter/page/sort/query keys, distinct loaders with identical arguments, database
isolation, outer-commit/savepoint/rollback behavior, person sets and staging dates.
Live UI checks cover natural and structured search, visible mapped catalogue
filters, Brcht/Brecht, invalid syntax, selecting the collaboration tab (24 groups)
and opening a lazy production list.

Commit: `738f48b`.

### Final PostgreSQL recheck

Seven samples after warm-up, no concurrent test runner. The final search result
counts confirm the intended 0.4 word-similarity threshold, not the rejected stricter
default. Search rows deliberately change semantics and result counts.

| Workload | Original PG18 ms | Optimized PG18 ms | Final PG19 ms | PG18 warm cache ms |
|---|---:|---:|---:|---:|
| Theatre catalog, count | 24.39 | 26.57 | 18.32 | 0.48 |
| Production catalog | 30.89 | 27.56 | 23.28 | 0.49 |
| People catalog, name | 963.70 | 11.63 | 11.63 | 0.42 |
| People catalog, count | 406.30 | 207.85 | 92.09 | 0.48 |
| Text catalog, name | 64.91 | 53.08 | 24.25 | 0.47 |
| Text catalog, count | 162.57 | 82.42 | 62.08 | 0.46 |
| Production search: Hamlet | 334.23 | 31.85 | 22.73 | 0.51 |
| Hamlet Karlsruhe | 392.04 | 37.23 | 27.54 | 0.55 |
| theatre=Schaubühne & Hamlet | 446.35 | 13.47 | 18.54 | 0.61 |
| Göthe (production) | 373.99 | 40.69 | 32.95 | 0.52 |
| Brecht (person) | 424.27 | 81.47 | 18.29 | 0.49 |
| Production suggestions | 212.47 | 40.54 | 38.00 | 0.39 |
| Pending review queue | 20.64 | 35.08 | 20.47 | uncached |
| Text review queue | 23.06 | 24.39 | 20.30 | uncached |
| Production graph, API depth | 1438.16 | 237.67 | 206.19 | 25.51 |
| Person graph, API depth | 4082.01 | 327.21 | 360.74 | 30.47 |
| Text graph | 22.65 | 40.56 | 38.66 | 0.40 |
| Theatre profile | 70.19 | 98.81 | 78.49 | 22.24 |

Raw cached-loader measurements run outside Streamlit using its memory cache;
the real runtime measurements above independently confirm the UI improvement.
Cold small text graphs remain ~18 ms slower; uncached theatre-profile timings
also vary. Pending/text review queues remain uncached (35.08/24.39 ms in this
run vs 20.64/23.06 baseline); no queue improvement claimed.

### Validation and remaining work

- Focused combined run with live, rollback-only PostgreSQL search tests:
  **213 passed, 2 skipped, 1 pre-existing failure**. The failing season-migration
  fixture creates only three skeletal tables then upgrades from `0018` to head;
  unchanged migration `0021` fails because `productionmembership` is missing.
  That migration predates this work (`c61f964`). No unrelated fixture fix included.
- All repository hooks, including full-project Pyrefly, pass. PostgreSQL
  revision/head `0024`, no Alembic drift.
- Real app responds without errors; user's port 8501 instance remains untouched.
- Remaining audit items are in `TODO.md`: import/history write cost, large
  management pickers, lineage scans, deep offsets, JSON filter plans and map
  payloads. Extra speculative indexes were not added.
- Seven trigram indexes total 18.63 MiB locally. They increase disk/write cost;
  ingestion throughput was not
  benchmarked. Deployment needs extension privileges and an index-build window.
- No production load/concurrency test, browser paint benchmark, semantic/vector
  search or distributed invalidation. External freshness is explicitly bounded
  by the 30-second TTL.

Other approved sessions landed commits and made unrelated working-tree edits
during this task. Those changes were preserved, not included in our five
improvement commits. Earlier per-step timings saw contention; the final repeat
used no concurrent test runner. This remains a shared local environment, not a
controlled production benchmark. The isolated cache-vs-lazy comparison uses the
same final renderer with only the new public caches bypassed.

Own temporary Streamlit benchmark instances stopped after verification.
`PERFORMANCE.md` and the audit follow-up edits in `TODO.md` remain uncommitted.

## Clean PR branch verification

The PR was isolated from `origin/main` at `7c5d970`, excluding six unrelated
Karlsruhe crawling, ORIF and UI commits that had landed on the original branch.
Only the five improvement commits were cherry-picked:

| Improvement | Original commit | Clean PR commit |
|---|---|---|
| Batched detail graphs | `befcf7c` | `f2e13cd` |
| Catalog counts/indexes | `83c6a7f` | `f3b367e` |
| Indexed unified search | `e53fafc` | `cbabbfd` |
| Lazy/bounded profile content | `aef2f03` | `4703754` |
| Public-data caching | `738f48b` | `b345a8a` |

Cherry-pick conflict resolutions retain main's existing person metrics, plain tab
labels and production cards. Person productions now page in groups of 12 without
bringing in the other session's new filters/card redesign. Collaboration groups
are likewise paged and lazy. Existing main reset controls remain intact.
Tests additionally verify production pagination and later-page access.

Clean-branch validation: Python compilation and full-project Pyrefly pass;
all repository hooks pass; **200 targeted tests pass, 2 skip**, including live
rollback-only PostgreSQL search tests. The known unrelated season-migration
fixture failure recorded above was not part of this narrower rerun.

Fresh isolated runtime, home loaded first, then three reruns per page:

| Page | First navigation ms | Median rerun ms |
|---|---:|---:|
| Home | 1742.96 | 124.38 |
| Production detail | 1914.80 | 164.34 |
| Person detail | 622.37 | 204.80 |
| Unified search (`Hamlet Karlsruhe`) | 285.24 | 125.29 |

These are the relevant UI measurements for the isolated PR; earlier UI tables
document the original mixed branch. Backend graph/count/search implementations
are unchanged by the extraction. Original dirty worktree and uncommitted report
remain intact; the clean PR worktree contains no uncommitted changes.

## PostgreSQL 19 upgrade and follow-up

On branch `perf/postgres-19`, restored the existing PostgreSQL 18 dataset to a
separate PostgreSQL 19.0 container, then performed `VACUUM (ANALYZE)`.
The original stored baseline and optimized PG18 results were not rerun. PG19
uses the same benchmarked entity IDs, `en_US.utf8` libc locale, 128 MB Docker
shared memory and PostgreSQL default settings. Counts match: 114,224 productions,
92,988 people, 68,922 texts, 621,557 production credits. `pg_trgm` 1.6 and all
search indexes are present. Restore rebuilds indexes and changes physical layout,
visibility map and statistics; later application commits also differ from the
original baseline. Therefore the three-column table above is an operational
comparison, **not an isolated PostgreSQL-version-only experiment**. No PG19
speedup should be attributed to the version alone.

PG19 timings in the three-column table are medians of 15 warm iterations after
one warm-up, no concurrent test runner. PG18 timings were seven iterations.
Fuzzy result counts match the optimized PG18 benchmark (Hamlet 516, Hamlet
Karlsruhe 1, theatre=Schaubühne & Hamlet 2, Göthe 776, Brecht 532).
Uncached results still vary; structured theatre search and person graph were
slower in this run. Seven-sample PG19 before changes:
people count 123.00 ms, text name 95.69 ms, pending review 46.41 ms.
This first run had higher variance, so controlled comparisons below are preferred.

### New measured improvements

1. **Reuse name-sorted page CTE** (`4aaeb24`): the old query scanned/sorted the
   bounded name page twice. On PG19, 15 alternating samples after two warm-ups
   (comparing complete returned snapshots), text name sort improved **53.45 →
   39.33 ms** (-26.4%). Theatre name 6.90 → 6.50 ms; person name 11.02 →
   11.00 ms. No page shape, count, filter or order change.
2. **Text title/id and ordered review-queue indexes** (`54872f6`, migration
   `0025`): after the CTE, PG19 text name sort **38.28 → 24.81 ms** (-35.2%)
   in separate 15-sample runs. Pending review queue **22.25 → 19.37 ms**
   (-12.9%); plan execution fell approximately 8.21 → 0.07 ms with an index
   scan. Candidate indexes are 4,112 kB and 4,296 kB respectively. They add
   insert/update overhead, which was not benchmarked. A third
   `(status, entity_type, created_at, id)` index used another 4,304 kB but did
   not materially improve end-to-end text queue time (17.45 → 17.43 ms in the
   initial comparison), so it was not retained.
3. **Memory configuration:** 15 alternating PG19 runs comparing `work_mem=4MB`
   to `16MB`, with equal returned results, showed person count **84.64 → 87.09
   ms**, text count **61.67 → 61.61 ms**, text name **23.08 → 23.46 ms**.
   No increase applied. During 15 repeated person/text count workloads sampled
   every ~0.1 seconds, peak observed Docker `/dev/shm` was **2.53 MiB of
   128 MiB**. This is not a concurrency stress test; 128 MB remains configured,
   and high-parallelism deployments should monitor shared memory.

### PostgreSQL 19 Streamlit results

Agent-API completion, one navigation and three reruns on a fresh isolated
worker, same data and IDs. PG18 optimized numbers below are from the prior
clean PR worker; PG19 uses the current branch and fresh restore, so cold imports,
data layout and shared caches limit direct comparisons.

| Page | Original PG18 first / rerun ms | Optimized PG18 first / rerun ms | PG19 first / rerun ms |
|---|---:|---:|---:|
| Home | 1576.59 / 143.66 | 1742.96 / 124.38 | 1417.57 / 136.24 |
| Productions | 675.82 / 263.24 | 755.14 / 192.20 | 508.97 / 201.74 |
| People | 1841.13 / 591.39 | 945.92 / 131.32 | 341.50 / 136.14 |
| Texts | 552.08 / 265.86 | 400.26 / 153.75 | 354.45 / 136.10 |
| Production detail | 2211.70 / 1747.35 | 1914.80 / 164.34 | 1015.98 / 190.15 |
| Person detail | >30000 / unavailable | 622.37 / 204.80 | 554.04 / 196.07 |
| Text detail | not captured | 187.85 / 152.78 | 214.79 / 162.03 |
| Unified search | not available | 285.24 / 125.29 | 302.56 / 123.11 |

Validation: 186 catalog/reconciliation/cache tests pass; 96 PG19 search/catalog/
API tests pass with 2 backend-specific skips; migration `0025` downgrade/upgrade
and Alembic drift checks pass; all repository hooks pass. A live Streamlit app
loaded the benchmark pages. No baseline PG18 run was repeated.

Local Compose database cut over to PostgreSQL 19.0 with the restored dataset,
`0025` at head and `pg_trgm` verified; old PG18 data files remain in place.
Restarted the PG19 container and reverified version, migration, production
count and `pg_trgm` persistence. Temporary benchmark container/volume removed.
UI numbers above were remeasured after this cutover with both new improvements.
The app and crawler Docker containers were already restarting before this task
because their old images could not resolve migration `0024`; they were not
rebuilt or started. Production needs a separate major-version migration:
changing the Docker image cannot migrate existing data, and the deployment script
only recreates application services.
