# Theatre data quality

Organization assessments are explicit editorial evidence, not scores inferred
from imports or record counts. Missing assessments mean unknown.

## Independent assessments

- **General information:** an editor records that core theatre details were
  checked.
- **Production history:** an editor confirms an inclusive season range in which
  the production list is complete. This says nothing about cast or field
  completeness.
- **Season check:** an editor records that the available programme for one
  season was checked as of a date. Later announcements may still appear.
- **Update flag:** records known work on general information, productions or
  both. Clearing the flag does not verify data.

These assessments do not imply one another. Imports, ordinary edits and a
season check do not set or clear another assessment. There is no automatic
expiry or inferred verification.

## Seasons and evidence

Seasons use their four-digit start year: `2026` means `2026/27`. The current
season is an explicit application setting in `backend/config.py`; it is not
calculated from today's date. Rollover changes the setting, not stored checks.
Historical and current seasons can be assessed; future seasons cannot.

Each assessment requires nonblank evidence and is attributed to the editor and
time. The public interface shows neither internal reviewers nor evidence.
Assessment changes use the existing audited write path.

## Public filter

**Nur geprüfte Theater** includes organizations with verified general
information and no active general-information update flag. Production-only
flags, history coverage and season checks do not change eligibility. The
directory, map and direct theatre views use the same rule; administrators can
turn the filter off.

## Merges

Organization merges must not silently broaden verified history or choose
between conflicting assessments. Identical assessments can be retained;
different populated assessments and same-season checks need an explicit
decision. Distinct season checks remain distinct. Update flags are never
cleared as a side effect of merging.

Every applied merge stores an exact, guarded undo snapshot. A later catalog,
relationship, source or private-library change blocks Undo instead of
silently reconstructing stale state. Quick text decisions require the same
complete non-empty author identities and no conflicting fields; AI reranking
is advisory and cannot override hard conflicts.
