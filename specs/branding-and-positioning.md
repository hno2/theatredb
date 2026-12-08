# Branding, positioning and UX direction

Status: research notes, 1 December 2026. Not a decision record. Domain
availability is a snapshot from WHOIS (DENIC, Verisign, nic.at); re-check and
search DPMA/EUIPO before buying or announcing anything.

## 1. Recommendation in one paragraph

Brand the product **Abendzettel** (`abendzettel.de`; `.com` and `.at` also
free). Register `theaterdb.de` too and use it for the open data/API and as a
redirect. Position it as *the memory of German-language theatre*: every
production with its full Besetzung, sources and history, open to everyone,
with a personal Theatertagebuch on top and analysis tools for professionals.
The USP is **evidence-backed, linked, long-term production data** — something
no current player offers as a whole.

## 2. Market map (DACH)

| Player | What it is | Strength | Gap we can fill |
| --- | --- | --- | --- |
| **Theapolis** | Jobs + professional network; production DB fed by members and theatres | Large professional reach, careers linked to productions | DB is a side product of profiles; search behind login, Premium €11.95/month or €71.95/year; no public research view, no analysis, no audience side |
| **nachtkritik.de** | Daily reviews the morning after premieres, open archive, Theatertreffen readers' poll | Editorial authority, critical discourse | Text-first; no structured cast/credit data, no cross-production analysis |
| **Die Deutsche Bühne** – Premierensuche, DdB-map | Upcoming premieres with cast; theatre map with Intendanzen | Current season coverage, Bühnenverein-adjacent | Forward-looking only; little history; no linking of works, people, careers |
| **Bühnenverein Werkstatistik** „Wer spielte was?“ | Annual PDF: 6,936 Inszenierungen, 74,679 performances, ~20.85 m visits (2024/25) | Official, complete-ish numbers | PDF, aggregates only, one season at a time; no drill-down, no time series per work/person |
| **Bühnenverein „Smarte Theaterdienste“ / ORIF** | Machine-readable Spielpläne, 140+ participating theatres, NFDI4culture | Standard + data feeds | Infrastructure, not a product; needs a consumer — *we already speak ORIF v2* |
| **Theatertreffen-Datenbank** (Berliner Festspiele) | All invited productions since 1964 | Canon/prestige signal | Only ~10 productions/year |
| **Archives** (AdK Archiv Darstellende Kunst, Theatermuseum München/Düsseldorf, TWS Köln, SAPA CH) | Physical + partly digitised collections | Depth, primary sources | Silos, research-portal UX, not current |
| **Wikidata / GND** | Linked open data, WikiProject Performing arts | Identifiers, interoperability | Sparse production coverage; editing barrier |
| **Stagelog** (Berlin, app + web) | Letterboxd-style diary: visits, separate ratings for Inszenierung/Werk/Spielstätte, friends, Patron subscription | Closest consumer competitor, good product thinking | Small catalogue (~3,000 works, 725 venues); productions and credits thin; no research use |
| **Operabase** (international) | Pro database for opera: 1.39 m performances, casting tool, paid subscriptions | Proof that professionals pay for performance data | Opera/music focus; Schauspiel and Freie Szene weak |
| Theatricalia (UK), IBDB (Broadway), Stagedoor/StageStory (US apps) | Open production DB / diary apps | Show the model works | English-language, not DACH |

Takeaway: data is fragmented across **jobs (Theapolis), criticism
(nachtkritik), the present season (DdB), annual aggregates (Bühnenverein),
the canon (Theatertreffen) and archives**. Nobody joins them into one
navigable, sourced, historical graph. That join is the product.

## 3. USP candidates (ranked)

1. **Production graph with provenance.** Every fact shows its source; conflicts
   are kept, not overwritten; merges are audited. Researchers, journalists and
   dramaturgs can cite it. Nobody else does this publicly. (Already built:
   `SourceRecord`, reconciliation, redirects.)
2. **Text lineage.** Work → translation → adaptation → production. Answers
   „Wer hat welche Übersetzung von *Woyzeck* gespielt?“ — relevant for
   Verlage, Dramaturgie, Übersetzer:innen. Werkstatistik cannot do this.
3. **Time series instead of yearly PDFs.** Most-played works, authors,
   directors per season/region/Sparte; Uraufführung → Nachspiel diffusion;
   gender balance in Regie; Intendanz changes vs. repertoire shift.
4. **Career view for professionals.** A person's complete Inszenierungs- and
   Besetzungsgeschichte across houses, free and public (Theapolis paywalls
   its equivalent). Profile claiming later.
5. **ORIF aggregator.** First public consumer of Smarte-Theaterdienste feeds;
   become the place theatres point their data at. Partnership angle with
   Bühnenverein/NFDI4culture rather than competition.
6. **Diary that knows the production.** Stagelog logs *a work at a venue*;
   we can log *this Inszenierung, this cast*, and link to its history,
   reviews and related productions. Data depth is the moat.

Not a USP: jobs, networking, ticketing, reviews. Theapolis and nachtkritik own
those; link out instead.

## 4. Audiences and their jobs

| Audience | Job to be done | Must-have | Monetisation potential |
| --- | --- | --- | --- |
| Dramaturg:innen, Intendanz, KBB | „Was spielen vergleichbare Häuser? Wann lief X zuletzt in der Region?“ | Filters by region/Sparte/season, export | Medium (institutional licence) |
| Verlage / Agenturen | Track who stages their texts/translations, rights planning | Text lineage, alerts | High |
| Regie, Bühne, Kostüm, Ensemble | Verified CV, visibility | Complete, correct credits; correction flow | Low direct, high for reach |
| Researchers, students, journalists | Citeable data, bulk access | Sources, stable URLs, API/CSV, licence | Grants/partnerships |
| Theatergänger:innen | „Was habe ich gesehen, mit wem, wie war's?“ Discover next visit | Fast logging, beautiful year view, wishlist | Low; drives traffic and data |

Primary target for v1: **professionals + researchers**. Fans are the growth
loop, not the business.

## 5. Naming

### Criteria

German-native, understood by professionals *and* audiences, works for both
archive and diary, distinctive enough to trademark, short, available domain,
no umlaut in the domain.

### Candidates

| Name | Domain (.de) | Fit pro | Fit fan | Distinctive | Notes |
| --- | --- | --- | --- | --- | --- |
| **Abendzettel** | free (.com, .at free) | ●●● | ●●● | ●●● | Cast sheet handed out each evening (Kampnagel, Burgtheater, Zürich use the term). It *is* the primary source of who played. Double meaning: record + keepsake. Rare as brand. |
| Theaterdb | free (.at free, `thetheatredb.com` exists in US) | ●●● | ●○○ | ●○○ | Clear but cold; descriptive → weak trademark; „DB“ reads as Deutsche Bahn; collides with US „TheatreDB“. Keep as API/data domain. |
| Theateratlas | free (.com taken) | ●●● | ●●○ | ●●○ | Matches map + analysis; less diary feel; „DdB-map“ is similar territory. Best runner-up. |
| Theaterarchiv | **taken** | ●●● | ●○○ | ●○○ | Also sounds static/institutional. |
| Premierenbuch | free | ●●○ | ●●○ | ●●○ | Excludes Wiederaufnahmen, visits. |
| Spielplanarchiv | free | ●●● | ●○○ | ●○○ | Descriptive, dry. |
| Bühnenchronik | free (`buehnenchronik`) | ●●○ | ●○○ | ●●○ | Umlaut problem, archival tone. |
| Theatertagebuch | free | ●○○ | ●●● | ●○○ | Diary only; too narrow. |
| Theaterzettel, Spielzeit, Repertoire, Besetzung, Vorhang, Fundus | taken | | | | |

### Why Abendzettel

- Speaks the industry's own language; fans recognise the paper they keep.
- Carries the provenance story: the Abendzettel is the evidence.
- Verbs and features name themselves: *„Abendzettel anlegen“*, *„Mein
  Zettelkasten“* (collection), *„Jahreszettel“* (year in review).
- Works in Austria and Switzerland.

Risks: slightly old-fashioned (mitigate with modern visual identity);
professionals may still search for „Theaterdatenbank“ (cover via SEO and
`theaterdb.de` redirect); check DPMA/EUIPO classes 9, 35, 41, 42.

Tagline options: „Wer spielte was, wann, wo.“ · „Das Gedächtnis des
Theaters.“ · „Jede Inszenierung. Jede Besetzung. Belegt.“

## 6. UX principles

1. **Production page is the hero.** It is the shareable unit (like a film page
   on Letterboxd/IMDb): title, house, premiere, Regie, full Besetzung, text
   lineage, related productions, reviews (outbound to nachtkritik etc.), sources,
   „Gesehen“ button. Everything else is navigation into or out of it.
2. **Trust is visible.** Small source badges per fact, „zuletzt bestätigt“,
   coverage indicators („Spielzeit 2024/25: 83 % erfasst“). Never imply
   completeness we do not have (consistent with the
   [personal-library specification](user-library.md)).
3. **Two modes, one catalogue.** *Entdecken/Tagebuch* (fan) and *Recherche*
   (pro: tables, filters, charts, export). Same URLs, toggle density — not two
   products.
4. **Logging in under 10 seconds.** Search → production → „Gesehen am …“ →
   optional stars. Defaults: today, last venue. Rating split like Stagelog
   (Inszenierung vs. Werk) because professionals care about the difference.
5. **Correction is a feature.** „Fehler melden/ergänzen“ on every fact, routed
   into the existing review queue. Professionals fix their own credits → data
   quality + engagement loop.
6. **Stable, readable URLs** (`/inszenierung/woyzeck-thalia-2025`) and
   schema.org/ORIF JSON-LD on every page → SEO, citations, Wikidata links.
7. **Charts answer questions, not show off.** Each chart starts from a
   question: „Wie oft wurde X seit 2000 inszeniert?“, „Welche Häuser spielen
   Uraufführungen?“. Shareable as image with source line.
8. **German first, gender-inclusive copy** (`:` style already common in the
   scene), English second for international researchers.
9. **Accessibility and mobile.** Diary use happens in the foyer on a phone.
   Streamlit limits this; plan a lightweight public frontend (or static pages
   from the API) once the data model settles. Keep Streamlit for Verwaltung
   and research dashboards.

## 7. Visual identity direction

Implemented in `.streamlit/config.toml`:

- A printed cast sheet: near-white paper `#fcfcfa` (not beige), black ink
  `#161615`, one spot colour, green-room green `#1d5c4a` (the *Grünes
  Zimmer* backstage). Red/beige is avoided because Stagelog uses it.
- Archivo (heavy grotesk, poster-like) for headings and the wordmark;
  IBM Plex Sans for body and tables; IBM Plex Mono for code. Fonts are
  self-hosted in `frontend/static/fonts` (OFL); loading Google Fonts
  remotely is a GDPR risk in Germany (LG München, 3 O 17493/20).
- 2px corners, hairline borders, underlined links, no bordered metric
  cards, no uppercase eyebrow captions, no emoji: rules and type carry the
  structure.
- Wordmark: `frontend/static/abendzettel-wordmark.svg`, Archivo 800
  converted to outlines so it renders without the font.
- Data views stay neutral and dense; personality lives in the diary and
  share cards.

## 8. Growth loops

- **Professional loop:** public credit pages rank on Google for names →
  person finds incomplete CV → corrects/claims → better data → more ranking.
- **Fan loop:** year-in-review share card („Mein Theaterjahr 2026: 23
  Abende, 9 Häuser, Lieblingsregie …“) → new users.
- **Institutional loop:** theatres publish ORIF → appear complete → link to
  their Abendzettel page → more theatres publish.
- **Editorial loop:** short data stories per season (most-played,
  Uraufführungen, gender stats) pitched to nachtkritik / DdB / theater heute.

## 9. Business model options (later)

- Free public browsing and diary (non-negotiable for reach and data).
- Paid **Recherche/Pro**: saved queries, alerts („neue Inszenierung meiner
  Übersetzung“), bulk export, comparison dashboards — for Verlage, Agenturen,
  Häuser. Operabase proves willingness to pay.
- Institutional/research licences and grants (NFDI4culture, Kulturstiftung
  des Bundes, Digital-Förderprogramme).
- Optional fan supporter tier (Stagelog-style), low priority.

## 10. Risks and open questions

- **Data rights.** Theapolis exports, Premierensuche and theatre websites
  are protected databases (§§ 87a ff. UrhG). Check terms and get permission
  before a public launch; prefer ORIF feeds, Wikidata/GND (CC0) and theatre
  partnerships as long-term sources.
- **Personal data.** Credits of living people are personal data (GDPR):
  need a legal basis (legitimate interest for public credits), correction
  and objection flow, no private data.
- **Competition from Stagelog** on the fan side: do not out-app them;
  out-data them and consider an integration/API partnership.
- **Brand check** still to do: DPMA/EUIPO search, `.ch` availability (WHOIS
  restricted), social handles.

## Sources

- Theapolis membership and FAQ: <https://www2.theapolis.de/en/membership>,
  <https://www2.theapolis.de/en/help>
- nachtkritik.de: <https://www.nachtkritik.de>
- Die Deutsche Bühne Premierensuche: <https://premierensuche.die-deutsche-buehne.de/>;
  DdB-map: <https://www.die-deutsche-buehne.de/ddb-map/>
- Bühnenverein Werkstatistik: <https://www.buehnenverein.de/de/werkstatistik>
- Smarte Theaterdienste / ORIF: <https://www.buehnenverein.de/en/datenraum-kultur>
- Theatertreffen database: <https://archive.berlinerfestspiele.de/en/theatertreffen>
- AdK Archiv Darstellende Kunst: <https://adk.de/archiv-der-kuenste/abteilungen-fachbereiche/archiv-darstellende-kunst>
- Wikidata WikiProject Performing arts: <https://www.wikidata.org/wiki/Wikidata:WikiProject_Performing_arts>
- Stagelog: <https://stagelog.app/about>
- Operabase Pro: <https://www.operabase.com/pro-tools/en>
- Theatricalia: <https://theatricalia.com/>
- TheatreDB (US): <https://www.thetheatredb.com/>
- Kampnagel Abendzettel (term usage): <https://kampnagel.de/artikel/abendzettel>
