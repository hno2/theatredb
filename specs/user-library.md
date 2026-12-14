# Personal library

Signed-in users can keep private catalogue-linked reading and theatre records.
Anonymous users can browse but cannot save personal data.

## Current functionality

- **Merkliste:** save a text or production to see later. A text wish includes
  its known translations and adaptations when finding related productions.
- **Tagebuch:** record readings of texts and visits to texts or productions.
  Dates are optional and retain year/month/day precision. A visit can have its
  own venue label, independent of later production changes. Edit/delete controls
  address a single visit; same-day duplicates warn but remain separate. The last
  addition can be undone without losing its rating or review.
- **Ratings and reviews:** save one-to-five-star ratings and a private review
  for a text version or production. Active accounts' ratings contribute to an
  anonymous public average only at four or more ratings. Fractional stars and
  the count appear as **Ø** and **#** in detail metadata. Cards show the average
  stars with its numeric average and count available on hover; screen readers
  retain both values. Stars use the same muted text colour. Collection cards
  distinguish **Du** from the average.
  Production details show the owner's rating only in its edit control and name
  accepted, active friends' ratings only when those friends enabled sharing.
  The overall average includes non-friends and non-sharing accounts anonymously.
  Reviewing or rating a production also marks it as watched, with an unknown
  visit date unless a watch already exists. Editing an opinion never duplicates
  an existing watch; clearing it does not undo watching. This also applies to
  existing production opinions during migration. Text opinions remain separate
  from reading/watching.
  Clearing a rating preserves the review and removes the production from
  **Bewertet**, but keeps it in **Angeschaut**.
- **Listen:** create and rename private-by-default named lists containing texts and
  productions. Membership is indicated in the picker; keyboard-accessible
  up/down icons in list-detail card footers persist item order. The adjacent
  remove icon only removes list membership, not diary entries or ratings.
  Owners can publish each custom list on their profile or make it private again.
  **Angeschaut** and **Bewertet** are created automatically when a production is
  watched, reviewed or rated. Their contents follow current watched visits and
  ratings; they cannot be renamed, deleted, reordered, manually populated or
  hidden. Deleting the last watch removes a production from **Angeschaut**.
  Both are public when the owner has a public username. Only titles and catalogue
  links are published, never review text, individual stars or visit details.
  Migration preserves same-named custom lists privately under an “eigene Liste”
  suffix rather than publishing their manually chosen contents.
- **Meine Sammlung:** browse wishes, diary entries, ratings and lists.
- **Sidebar username → Einstellungen** (or **Einstellungen** when signed out):
  language, catalogue focus and verified-theatre
  preferences are available to all visitors and persist across page changes
  within a session. Signed-in users can permanently delete their account and
  private collection after explicit confirmation.

Reading and wishing remain separate from production opinions. Visiting a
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

When signing in from a collection action, the browser keeps a same-tab return
intent for up to one hour. Return destinations are restricted to catalogue
records, the collection, or a public profile. Returning never saves anything
automatically. Browser storage must be available; closing the tab discards the
intent.

Settings offer an explicit private JSON download (`abendzettel.personal-data`,
version 1). It contains chosen profile fields, entries (wishes, stars, reviews
and target IDs), visits (including precision and venue), lists and ordered items,
friendships, follows, organised outings and the owner's invitations. Empty
lists are included. Uploaded profile images are included as PNG data URLs.
Provider identity keys, passwords, emails, catalogue
snapshots and other users' private data are not included. Do not share this file.
Automatic list membership is derived from the exported entries and visits;
`list_items` stores manually managed memberships only.

Account deletion removes the uploaded profile image, live account, wishes, visits, ratings, reviews,
lists and list items in one transaction. Other users and catalogue records
are unchanged. Session drafts are cleared, OIDC users are logged out, and
existing sessions stop using a deleted account on their next rerun. A later
sign-in can create a new empty account. External provider accounts, backups
and catalogue audit/provenance records are not deleted by this action;
their retention remains an operational policy requirement.

## Friends

Friend sharing is opt-in and lives in `backend/social.py`. `User.username`
stays the OIDC key; the public `handle` (`@name`) is separate and editable.
Choosing a handle publishes the display name, optional picture,
short description and earned achievements at `/nutzer?name=<handle>`. Removing
the handle disables that link; changing it changes the link. The profile has
a friend-request button and shows the automatic watched/rated lists plus custom
lists the owner explicitly published. List items expose catalogue titles and links,
not diary details, reviews or wish flags. Publishing lists is independent of friend
sharing; removing the username disables access to all public lists too.
Users can upload a JPEG, PNG or WebP (up to 5 MB), select their Google picture
when available, or remove their picture. Uploads are resized and stored locally.
Google pictures load directly in the browser without a referrer; Google receives
the visitor's IP address. Existing manually entered image URLs are removed by
migration 0035 and cannot be restored by downgrading.
Friendships are mutual and need an exact handle, so there is no people search.
Friends see visits, individual stars and wishes only after the owner turns on
sharing. Reviews are always private; public profile achievements are independent
of friend sharing.

- The feed is computed on demand from sharing friends' diaries (last 90 days,
  finite list), not stored. A current rating appears with the latest visible
  visit, or as a standalone rating activity if there is no visible visit.
  Clearing it removes it from the feed. Legacy ratings without a known rating
  timestamp do not invent standalone activity. There are no likes or streaks.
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

## Planning and diary navigation

Text wishes show all known work-family productions, with source-backed
`performance_dates` separate from premiere hints. Cancelled schedule events do
not populate that field. Users can save a specific staging or log a past visit;
future visits are rejected. Unknown performance dates are not inferred.

Diary filters and failed review drafts survive tab changes. Long diaries use
20-visit pages; hover/focus and map rows follow the visible page and filters.
Readings, unspecified productions and theatres without coordinates are unmapped.
Theatre coordinates need not identify the venue actually visited, even if a
venue label is recorded.
