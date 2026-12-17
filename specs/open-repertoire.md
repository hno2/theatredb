# Open Repertoire (ORIF v2)

TheatreDB exports and imports the
[Open Repertoire Interchange Format](https://buehnenverein.github.io/open-repertoire/)
v2 from the Deutscher Bühnenverein. The mapping lives in `backend/orif.py`.

## Renamed fields

Database columns and staged JSON keys now use the ORIF / schema.org names.
Migration `0012` renames the columns and rewrites stored review payloads and
crawl definitions. Staged uploads still accept the old keys. A record that sets
an old key and its new key to different values is rejected.

| Model                  | Old           | New (ORIF)                                |
| ---------------------- | ------------- | ----------------------------------------- |
| Organization           | `street`      | `street_address` (`streetAddress`)        |
| Organization           | `zip_code`    | `postal_code` (`postalCode`)              |
| Organization           | `city`        | `address_locality` (`addressLocality`)    |
| Organization           | `country`     | `address_country` (`addressCountry`)      |
| Organization           | `lat` / `lon` | `latitude` / `longitude`                  |
| Production             | `age_rating`  | `suggested_min_age` (`suggestedMinAge`)   |
| ProductionMembership   | `role`        | `role_name` (`roleName`)                  |
| ProductionMembership   | `character`   | `character_name` (`characterName`)        |

`TextContribution.role` and `OrganizationMembership.role` keep their names
because ORIF has no matching field for them.

## Export

`GET /api/organizations/{id}/orif` and `GET /api/productions/{id}/orif` return
one document. `GET /api/people/{id}/orif` returns an array with one document per
theatre. Responses use the `application/ld+json` media type. The same documents
can be downloaded from **Technische Angaben** on theatre, production, and person
pages.

- Organization: `identifier`, `name`, and `address`. `address` is included only
  when both postal code and locality are known, because ORIF requires both.
- Production:
  - `@type` is `Play` for play texts and `CreativeWork` otherwise.
  - `identifier` is the UUID.
  - Linked texts become `isBasedOn`. Opera and musical texts become a
    `MusicComposition` with composers and lyricists; text authors are exported
    as lyricists. Other texts become a `Play` or `CreativeWork` with authors and
    translators.
  - `inLanguage` comes from the text languages, without `mul`.
  - `genre` comes from the text genre (play→`sprechtheater`, opera→`oper`,
    musical→`musical`) and from tags that match the ORIF genre list
    (`Schauspiel` maps to `sprechtheater`).
  - `productionType` comes from the premiere tags UA, DEA/DSE, ÖEA/SEA, and EA.
  - `Junges Staatstheater` maps to `audience.audienceType: "Kinder und Jugendliche"`;
    that audience type imports back to the same tag.
- Credits:
  - Performers (including singers, instrumental musicians and dancers) and credits with a character
    become event `performer` entries.
  - All other memberships become `creator` roles with the German role label.
- Event:
  - Each timed performance becomes an event; a matching timed premiere is
    exported once with `eventType: ["Premiere"]`. A linked venue supplies the
    event location and its own address; imported unlinked venue names are
    exported without an inferred address. An organization's business address
    is not treated as an event location.
  - A `Gastspiel` tag adds `GuestPerformance` to every event's `eventType`.
  - Only active dates are stored, so all exported events are scheduled;
    cancelled and rescheduled source events stay crawl evidence (staged
    `schedule.events` uses ORIF names: `identifier`, `start_date`,
    `event_status`, `previous_start_date`) and are not exported.
  - ORIF requires a date-time, so performances and premieres with only a date
    are stored but omitted rather than assigned a fictitious time.
  - Stored dates and times are local wall time; timed events are exported with
    the Europe/Berlin offset.

## Import

Theatre uploads (UI and `staged_to_db`) also accept an ORIF document. It is
converted to staged records before validation:

- Event URLs are used as production source links. A production without an event
  URL rejects the whole file.
- Event identifiers and event-specific metadata are not retained; export uses
  identifiers derived from the production and local performance time.
- An active `Premiere` event provides `premiere` and `duration`; cancelled or
  postponed premieres do not set a premiere date.
- Every event's `startDate` is added to `performance_dates`, except events with
  `eventStatus` `EventCancelled` or `EventPostponed`. Offsets are
  converted to Europe/Berlin local time; repeat imports add dates without
  removing existing ones.
- Performers from all events and creators become memberships. Organization
  agents are skipped.
- `isBasedOn` or `workPerformed` works become `text` (single) or `texts`
  (multiple). A single work retains all production language codes, including
  three-letter codes. Multiple works receive only an unambiguous single
  production language; a multilingual programme does not identify each work's language.
- `genre` and `productionType` become tags; a `GuestPerformance` event adds the
  `Gastspiel` tag.

## Not mapped

- ORIF fields with no TheatreDB equivalent are never filled:
  - event `offers`, `subEvent`, `superEvent`, and `previousStartDate`;
    `eventStatus` is read on import to exclude inactive dates
  - images, videos, `logo`
  - accessibility fields, `contentWarning`, `funder`, `sponsor`, `creditText`
  - `dateModified`
- TheatreDB data that ORIF cannot hold is dropped from exports:
  - date-only performances and premieres; month or year premieres
  - critics, sources, `url_plays`, region, venues, founding dates, and quality
    metadata
  - people's biographies and dates
  - text lineage
  - text-specific duration, instrumentation, catalogue numbers, and work,
    publication, rights, scenery and additional notes
- Productions without a theatre cannot be exported.
- Without a timed event, character names are lost and actors are listed as
  creators.
