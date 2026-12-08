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

Reading, watching, wishing and rating are separate actions. Visiting a
production can contribute to the viewed state of a related text, but does not
mark that text as read or rate it.

## Identity and privacy

Sign-in uses Streamlit OIDC. A user is identified by the provider's issuer and
subject, never by email. `THEATERDB_DEV_AUTH=1` enables one local admin for
development and is rejected in production. Management navigation is admin-only.

Personal records are stored separately from catalogue facts and are scoped to
their owner. Reviews are private and are not catalogue critiques. Catalogue
merges carry personal visits and lists to the surviving record; wishes combine,
the survivor's existing rating takes precedence, and differing reviews are
joined.

## Limits

- Theatre discovery is based on premiere dates, not confirmed performances.
  The app must not describe a recent premiere as a current or future show.
- Visits store a date but do not identify a performance time or venue.
- Users cannot export or delete their account and personal data through the UI.
- New playlist items are appended; there is no reorder control.
