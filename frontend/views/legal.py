import streamlit as st

from frontend.analytics import render_opt_out
from frontend.version import render_github_link

st.title("Impressum, Datenschutz und Nutzungsbedingungen")


st.header("Impressum")
st.markdown("""
Abendzettel ist ein privates Data-Science-Hobbyprojekt zur Erfassung und
Auswertung von Theaterdaten, ohne Gewinnerzielungsabsicht.

**Angaben gemäß § 5 DDG**

Simon Klug, Durlacher Allee 41, 76131 Karlsruhe, Deutschland

**Kontakt:** [theater@simonklug.de](mailto:theater@simonklug.de)

**Inhaltlich verantwortlich gemäß § 18 Abs. 2 MStV:** Simon Klug (Anschrift wie oben).

### Haftung für Inhalte

Die Inhalte unserer Seiten wurden mit größter Sorgfalt erstellt. Für die Richtigkeit, Vollständigkeit und Aktualität der Inhalte kann ich jedoch keine Gewähr übernehmen. Als Diensteanbieter bin ich gemäß § 7 Abs.1 DDG für eigene Inhalte auf diesen Seiten nach den allgemeinen Gesetzen verantwortlich. Nach §§ 8 bis 10 DDG bin ich als Diensteanbieter jedoch nicht verpflichtet, übermittelte oder gespeicherte fremde Informationen zu überwachen oder nach Umständen zu forschen, die auf eine rechtswidrige Tätigkeit hinweisen. Verpflichtungen zur Entfernung oder Sperrung der Nutzung von Informationen nach den allgemeinen Gesetzen bleiben hiervon unberührt. Eine diesbezügliche Haftung ist jedoch erst ab dem Zeitpunkt der Kenntnis einer konkreten Rechtsverletzung möglich. Bei Bekanntwerden von entsprechenden Rechtsverletzungen werde ich diese Inhalte umgehend entfernen.

### Haftung für Links

Unser Angebot enthält Links zu externen Websites Dritter, auf deren Inhalte ich keinen Einfluss haben. Deshalb kann ich für diese fremden Inhalte auch keine Gewähr übernehmen. Für die Inhalte der verlinkten Seiten ist stets der jeweilige Anbieter oder Betreiber der Seiten verantwortlich. Die verlinkten Seiten wurden zum Zeitpunkt der Verlinkung auf mögliche Rechtsverstöße überprüft. Rechtswidrige Inhalte waren zum Zeitpunkt der Verlinkung nicht erkennbar. Eine permanente inhaltliche Kontrolle der verlinkten Seiten ist jedoch ohne konkrete Anhaltspunkte einer Rechtsverletzung nicht zumutbar. Bei Bekanntwerden von Rechtsverletzungen werden ich derartige Links umgehend entfernen.

### Urheberrecht

Die durch die Seitenbetreiber erstellten Inhalte und Werke auf diesen Seiten unterliegen dem deutschen Urheberrecht. Die Vervielfältigung, Bearbeitung, Verbreitung und jede Art der Verwertung außerhalb der Grenzen des Urheberrechtes bedürfen der schriftlichen Zustimmung des jeweiligen Autors bzw. Erstellers. Downloads und Kopien dieser Seite sind nur für den privaten, nicht kommerziellen Gebrauch gestattet. Soweit die Inhalte auf dieser Seite nicht vom Betreiber erstellt wurden, werden die Urheberrechte Dritter beachtet. Insbesondere werden Inhalte Dritter als solche gekennzeichnet. Sollten Sie trotzdem auf eine Urheberrechtsverletzung aufmerksam werden, bitte ich um einen entsprechenden Hinweis. Bei Bekanntwerden von Rechtsverletzungen werden ich derartige Inhalte umgehend entfernen.
""")
render_github_link()

st.header("Datenschutzerklärung")
st.markdown("""
**Verantwortlicher:** siehe Impressum.

**Nutzungsanalyse:** Zur Auswertung und Verbesserung des Angebots verwenden wir
das selbst auf unserem Server betriebene [Umami](https://github.com/umami-software/umami). Es erfasst Seitenaufrufe, Zeitpunkt,
Browser, Betriebssystem, Gerätetyp, Bildschirmgröße, Sprache und ungefähren
Standort. Die IP-Adresse wird zur Verarbeitung und zur Bildung einer täglich
wechselnden pseudonymen Sitzungskennung verwendet, aber nicht in Umami gespeichert.
URL-Parameter, URL-Fragmente und Herkunftsseiten werden nicht als Analysedaten erfasst.
Es werden keine Analyse-Cookies gesetzt und keine Kontokennungen verknüpft.
Rechtsgrundlage ist Art. 6 Abs. 1 lit. f DSGVO; unser berechtigtes Interesse ist
die bedarfsgerechte Verbesserung des Angebots. Die Analysedaten bleiben bis zur
manuellen Löschung gespeichert; Sicherungen können länger bestehen.
Sie können der Analyse unten für diesen Browser widersprechen. Die Einstellung
wird im lokalen Browserspeicher abgelegt und muss nach dessen Löschung erneut
gesetzt werden. Ein aktiviertes „Do Not Track“ wird ebenfalls berücksichtigt.

""")
render_opt_out()
st.markdown("""
**Aufruf und Betrieb:** Beim Aufruf werden technisch erforderliche Verbindungsdaten,
insbesondere die IP-Adresse, verarbeitet. Die Website wird auf einem virtuellen Server (vServer) von [Netcup](https://www.netcup.com/de) in Nürnberg, Deutschland, betrieben.

**Cookies und ähnliche Technologien:** Für die Anmeldung können technisch
erforderliche Informationen im Browser gespeichert werden. Hierzu können insbesondere Informationen zum Authentifizierungsstatus und zu Anwendungseinstellungen gehören. Diese Technologien dienen ausschließlich dem Betrieb der Website.

**Anmeldung und persönliche Sammlung:** Die Anmeldung erfolgt über Google mittels
OpenID Connect (OIDC). Dabei werden die Google-Kennung, E-Mail-Adresse und
gegebenenfalls der Anzeigename verarbeitet. Persönliche Merklisten,
Theaterbesuche, Bewertungen, Rezensionen und Listen werden dem Nutzerkonto
zugeordnet. Rezensionen und Listen bleiben privat. Sterne fließen ab vier
Bewertungen aktiver Konten in einen anonymen öffentlichen Durchschnitt ein.
Nur nach Aktivierung der Freundesfreigabe sehen bestätigte Freunde einzelne
Besuche, Bewertungen und Wünsche. Ein gewählter öffentlicher Nutzername macht
Anzeigename, optionales Profilbild, Kurzbeschreibung und erreichte Erfolge über
einen teilbaren Profillink sichtbar; das Entfernen des Nutzernamens deaktiviert
diesen Link. Hochgeladene Profilbilder werden auf unserem Server gespeichert.
Ein gewähltes Google-Profilbild lädt der Browser ohne Herkunftsseite direkt
von Google, das dabei die IP-Adresse erhält.

Für die Rückkehr zur gewählten Aktion nach der Anmeldung wird das Ziel für
höchstens eine Stunde im Sitzungsspeicher desselben Browser-Tabs gespeichert
und nach der Rückkehr entfernt. Dabei werden keine Rezensionen oder Anmeldedaten
gespeichert.

Die Speicherung erfolgt auf einem eigenen Server in Deutschland. Rechtsgrundlage
ist Art. 6 Abs. 1 lit. b DSGVO. Weitere Informationen zur Datenverarbeitung durch
Google: [Google-Datenschutzerklärung](https://policies.google.com/privacy?hl=de).
Unter [„Profil → Einstellungen“](/profil) können Sie persönliche Daten privat als
JSON exportieren sowie Ihr Konto und Ihre persönliche Sammlung dauerhaft löschen.
Das Konto beim externen Anmeldeanbieter bleibt bestehen.

**Karten:** Für die Darstellung interaktiver Karten verwenden wir den Maptoolkit Community Tile Server (Maptoolkit, Toursprung GmbH, Österreich). Dabei werden technische Verbindungsdaten verarbeitet. IP-Adressen werden gekürzt und technische Protokolldaten maximal 15 Tage gespeichert. Die Verarbeitung dient der Bereitstellung und Sicherheit der Kartenfunktion und erfolgt auf Grundlage von Art. 6 Abs. 1 lit. f DSGVO. Weitere Informationen: [Datenschutzhinweise von Maptoolkit](https://www.maptoolkit.org/privacy/).

### Personenverzeichnis

Das öffentlich zugängliche Verzeichnis dokumentiert Personen aus der Theaterlandschaft und deren berufliche Tätigkeiten, Werke und Kooperationen.

**Datenkategorien:** Namen, berufliche Tätigkeiten und Werdegänge, Ausbildungen, Mitwirkungen an Theaterproduktionen und Inszenierungen, berufliche Kooperationen sowie öffentlich zugängliche biografische Informationen und Texte.

**Quellen:** Öffentlich zugängliche Quellen, insbesondere Wikipedia, Theater-, Verlags- und Agenturwebsites sowie Programmhefte und andere Veröffentlichungen. Die Quellen werden, soweit verfügbar, bei den jeweiligen Einträgen angegeben.

**Zweck und Rechtsgrundlage:** Aufbau und Bereitstellung eines recherchierbaren Verzeichnisses zur Dokumentation der Theaterlandschaft, ihrer Akteure, Produktionen und beruflichen Netzwerke. Die Verarbeitung erfolgt auf Grundlage des berechtigten Interesses gemäß Art. 6 Abs. 1 lit. f DSGVO.

**Empfänger:** Die Informationen sind öffentlich für alle Websitebesucher zugänglich. Technische Dienstleister (z. B. Hosting-Anbieter) können im Rahmen des Websitebetriebs Zugriff auf Daten erhalten.

**Speicherdauer:** Die Daten werden gespeichert, solange sie für den Zweck des Verzeichnisses erforderlich sind. Unrichtige oder nicht mehr erforderliche Angaben werden berichtigt oder gelöscht.

**Betroffenenrechte:** Betroffene Personen können im Rahmen der gesetzlichen Voraussetzungen Auskunft, Berichtigung, Löschung, Einschränkung der Verarbeitung und Widerspruch verlangen. Anfragen können an die im Impressum angegebenen Kontaktdaten gerichtet werden.



**Ihre Rechte:** Sie können nach Maßgabe der DSGVO Auskunft, Berichtigung,
Löschung, Einschränkung der Verarbeitung und Datenübertragbarkeit verlangen
sowie einer Verarbeitung widersprechen. Eine Einwilligung kann für die Zukunft
widerrufen werden. Sie können sich bei einer Datenschutzaufsichtsbehörde
beschweren. Für Anfragen nutzen Sie den Kontakt im Impressum.
""")

st.header("Nutzungsbedingungen")
st.markdown("""
Abendzettel stellt Informationen zu Theater und Texten bereit. Angaben können
unvollständig oder veraltet sein; insbesondere sind Premieren keine bestätigten
Veranstaltungstermine. Bitte prüfen Sie Termine und Rechte bei den jeweiligen
Theatern und Rechteinhabern.

Urheber- und sonstige Rechte an Texten und Daten Dritter bleiben unberührt.
Die Anzeige begründet keine pauschale Lizenz zur Weiterverwendung.
Bitte nutzen Sie den Dienst nicht rechtswidrig oder zur Störung des Betriebs.
Für persönliche Einträge sind Sie verantwortlich; tragen Sie keine Inhalte ein,
deren Speicherung Rechte Dritter verletzt.

Es gelten die gesetzlichen Haftungsregeln.
""")
