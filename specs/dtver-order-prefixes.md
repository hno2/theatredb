# DTVer order-number prefixes and assumed partner publishers

Status: analysis only. The importer does **not** derive a publisher from these
prefixes. Every DTVer observation belongs to the `Deutscher Theaterverlag`
source (see [ingestion README](../backend/ingestion/README.md#deutscher-theaterverlag-dtver-downloader)).

DTVer states that, besides its own titles, it represents “mehrere namhafte
Theaterverlage” in amateur theatre ([about us](https://www.dtver.de/de/pagecontent/aboutus)).
It does not publish a list of these publishers or what the prefixes mean. The
assignments below are therefore inferences from evidence.

## Storage

The full order number (`Titelnummer`, e.g. `RO 330`) is kept verbatim. It is
stored in `SourceRecord.payload.source_metadata.details.Titelnummer` for linked
texts. For pending ones it is stored in
`ReconciliationCase.context.publisher_observations[].source_metadata.details`.
It is not an identity; the numeric URL suffix is the identity.

Imported 2026-12-01 and verified against the snapshot: all 2,824 order numbers
are persisted (2,201 `SourceRecord`s + 621 pending review cases) and match
verbatim. Re-import is idempotent.
No partner publisher is stored as a `Source`; the only other publisher source
in the database is `Rowohlt`.

## Prefix table

Snapshot: `data/staged/dtver/catalogue.json`, downloaded 2026-11-30, 2,824 plays.
Prefixes are matched case-insensitively. Raw variants: `Ro` (17) is counted
under `RO`; `f 1650` and `*F 1678` under `F`; `Z001` has no space.

“DB title match” counts DTVer plays whose normalized title equals a text linked
to that DB publisher source. These are title-only matches, not confirmed
identities.

| Prefix | Plays | Typical content | Evidence | Assumed publisher | Confidence |
| --- | ---: | --- | --- | --- | --- |
| `RO` | 194 | Ayckbourn, Saunders, von Düffel, Havel, Sibylle Berg | 168 Rowohlt DB title matches, e.g. *Helges Leben* `RO 330` = Rowohlt text | Rowohlt Theater Verlag | high |
| `U` | 63 | Austrian folk plays (Lellis, Stürmer) | 44 rights notes: “Rechte nur für Deutschland … alle weiteren Rechte beim Eva Bieler Verlag in Wien” | Eva Bieler Verlag, Wien | high |
| `W` | 99 | Camoletti, Barylli, Wolfgang Bauer, Biltgen | 31 rights notes: “Aufführungsrechte für Österreich … bei Thomas Sessler Verlag, Wien” | Thomas Sessler Verlag, Wien | medium (note covers Austrian rights only) |
| `N` | 7 | Feydeau, Labiche, Jelinek, Harald Mueller | 7/7 Rowohlt DB title matches | Rowohlt (second series?) | low |
| `KW` | 5 | Arrabal, Böll, Wanderscheck | 4/5 Rowohlt DB title matches | Rowohlt; “KW” = Kiepenheuer & Witsch is only a guess from the initials | low |
| `BL` | 32 | Curt Goetz (30) | none on page | Curt Goetz estate/rights holder, unnamed | unknown |
| `SUS` | 11 | Niavarani, Frankl (Austrian) | none on page | Austrian partner, unnamed | unknown |
| `SGV` | 8 | Monika Hirschle (Swabian/Bavarian) | none on page | dialect partner, unnamed | unknown |
| `R` | 5 | Neil Simon | none on page | partner, unnamed | unknown |
| `Z` | 2 | Carl Djerassi | none on page | partner, unnamed | unknown |
| `F` | 791 | Schimmelpfennig, Falk Richter, Neil Simon, Woody Allen | mixed; 32 Rowohlt title matches | DTVer main series plus licensed foreign/contemporary works; publisher per title | not determinable from prefix |
| `E` | 904 | full-length comedies and folk plays (Pfaus, Gombold) | per-title notes name Elgg, Mahnke, Breuninger, VVB, Kaiser | DTVer own adult amateur series | medium |
| `B` | 292 | one-act plays, current topics | per-title notes name Elgg, Mahnke | DTVer own | medium |
| `TJS` | 200 | children/youth/school plays | none | DTVer own school/youth series | medium |
| `KS` | 71 | sketches | none | DTVer own | medium |
| `SP` | 66 | religious/Christmas plays | none | DTVer own | medium |
| `SR` | 51 | fairy tales, Christmas | none | DTVer own | medium |
| `JH` | 7 | Rudolf Otto Wiemer | none | DTVer own | low |
| `SW` | 7 | sketches | none | DTVer own | low |
| `LL` | 6 | reading plays | none | DTVer own | low |
| `AR` | 2 | current topics | none | DTVer own | low |
| `VF` | 1 | radio play guide | none | DTVer own | low |

## Regional and dialect rights named per title

These publishers appear in individual rights notes, not as prefixes. They hold
territorial or dialect-version rights, not the work itself.

| Publisher | Plays | Rights |
| --- | ---: | --- |
| Theaterverlag Elgg, Belp | 29 (E, B, TJS) | Switzerland and Liechtenstein |
| Karl Mahnke Verlag, Berlin | 20 (E, B) | Low German (Plattdeutsch) versions |
| Breuninger Verlag, Aarau | 7 (E, B) | Swiss German versions |
| Kaiser Verlag, Wien | 4 (E) | Austria |
| Vertriebsstelle und Verlag (VVB), Norderstedt | 4 (E) | all rights from a stated date |

## Rules

- Do not turn an assumed publisher into a `Source`, `EntitySource` or a text
  field. Only the original publisher's own import (e.g. Rowohlt) provides
  publisher provenance.
- Treat a `RO` order number as a hint when reviewing Rowohlt matches, never
  as automatic identity.
- Territorial notes (Elgg, Kaiser, Sessler for Austria) describe licensing,
  not authorship or text lineage.
