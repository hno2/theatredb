# Personal library

Signed-in users can keep private catalogue-linked reading and theatre records.
Anonymous users can browse but cannot save personal data.

## Current functionality

- **Merkliste:** save a text or production to see later. A text wish includes
  its known translations and adaptations when finding related productions.
- **Tagebuch:** record readings of texts and visits to texts or productions.
  Dates are optional; unknown dates stay unknown.
- **Ratings and reviews:** save one-to-five-star ratings and a private review
  for a text version or production.
- **Listen:** create private named lists containing texts and productions.
- **Meine Sammlung:** browse wishes, diary entries, ratings and lists.
- **Sidebar username → Einstellungen** (or **Einstellungen** when signed out):
  language, catalogue focus and verified-theatre
  preferences are available to all visitors and persist across page changes
  within a session. Signed-in users can permanently delete their account and
  private collection after explicit confirmation.

Reading, watching, wishing and rating are separate actions. Visiting a
production can contribute to the viewed state of a related text, but does not
mark that text as read or rate it.

## Identity and privacy

Sign-in uses Streamlit OIDC. A user is identified by the provider's issuer and
subject, never by email. Explicit `THEATERDB_ENV=development` enables one
shared development admin; production and unset environments do not.
Management navigation is admin-only.

Personal records are stored separately from catalogue facts and are scoped to
their owner. Reviews are private and are not catalogue critiques. Catalogue
merges carry personal visits and lists to the surviving record; wishes combine,
the survivor's existing rating takes precedence, and differing reviews are
joined.

Account deletion removes the live account, wishes, visits, ratings, reviews,
lists and list items in one transaction. Other users and catalogue records
are unchanged. Session drafts are cleared, OIDC users are logged out, and
existing sessions stop using a deleted account on their next rerun. A later
sign-in can create a new empty account. External provider accounts, backups
and catalogue audit/provenance records are not deleted by this action;
their retention remains an operational policy requirement.

## Friends

Social features are opt-in and live in `backend/social.py`. `User.username`
stays the OIDC key; the public `handle` (`@name`) is separate and editable.
Friendships are mutual and need an exact handle, so there is no people search.
Friends see visits, stars, wishes and achievements only after the owner turns
on sharing. Reviews are always private.

- The feed is computed on demand from sharing friends' diaries (last 90 days,
  finite list), not stored. It has no likes, counts or streaks.
- "Demnächst" combines wishes and followed theatres with
  `Production.performance_dates` in the next 60 days and names sharing friends
  who wish for the same production.
- Outings invite friends only. Only sharing friends' wishes are preselected
  (matched by user ID). Removing a friend withdraws open invitations between
  both users.
- Admins define achievements in Verwaltung → Erfolge (metric: Sparten tags,
  visits, theatres or cities, plus a threshold). Progress is derived from
  watched visits. There are no leaderboards.

Account deletion also removes friendships, follows, organised outings and
invitations. Catalogue merges move follows and outings, but undoing a merge
does not move them back.

## Limits

- Theatre discovery is based on premiere dates, not confirmed performances.
  The app must not describe a recent premiere as a current or future show.
- Visits store a date but do not identify a performance time or venue.
- Users cannot export their account and personal data through the UI.
- New playlist items are appended; there is no reorder control.
