import streamlit as st

from frontend.version import render_github_link

st.title("Impressum und Nutzungsbedingungen")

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

Unser Angebot enthält Links zu externen Websites Dritter, auf deren Inhalte ich keinen Einfluss habe. Deshalb kann ich für diese fremden Inhalte keine Gewähr übernehmen. Für die Inhalte der verlinkten Seiten ist stets der jeweilige Anbieter oder Betreiber verantwortlich. Die verlinkten Seiten wurden zum Zeitpunkt der Verlinkung auf mögliche Rechtsverstöße überprüft. Rechtswidrige Inhalte waren zum Zeitpunkt der Verlinkung nicht erkennbar. Eine permanente inhaltliche Kontrolle der verlinkten Seiten ist jedoch ohne konkrete Anhaltspunkte einer Rechtsverletzung nicht zumutbar. Bei Bekanntwerden von Rechtsverletzungen werde ich derartige Links umgehend entfernen.

### Urheberrecht

Die durch die Seitenbetreiber erstellten Inhalte und Werke auf diesen Seiten unterliegen dem deutschen Urheberrecht. Die Vervielfältigung, Bearbeitung, Verbreitung und jede Art der Verwertung außerhalb der Grenzen des Urheberrechtes bedürfen der schriftlichen Zustimmung des jeweiligen Autors bzw. Erstellers. Downloads und Kopien dieser Seite sind nur für den privaten, nicht kommerziellen Gebrauch gestattet. Soweit die Inhalte dieser Seite nicht vom Betreiber erstellt wurden, werden die Urheberrechte Dritter beachtet. Insbesondere werden Inhalte Dritter als solche gekennzeichnet. Sollten Sie trotzdem auf eine Urheberrechtsverletzung aufmerksam werden, bitte ich um einen entsprechenden Hinweis. Bei Bekanntwerden von Rechtsverletzungen werde ich diese Inhalte umgehend entfernen.
""")
render_github_link()

st.header("Datenschutzerklärung")
st.markdown(
    "Die vollständige Datenschutzerklärung ist [öffentlich und ohne Anmeldung verfügbar](/datenschutz)."
)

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
