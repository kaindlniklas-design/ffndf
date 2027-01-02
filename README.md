# FF Niederndorf – Sponsoring & Spenden, Version 2.3.9

Eigenständige Anwendung auf dem Raspberry Pi, parallel zu Mein Zuhause (vormals LagerPilot).
Die Paketdaten Bronze 125 €, Silber 150 €, Gold 300 € und Leistungen wurden
aus der bestehenden ffndf-App übernommen. Beträge und Werbeleistungen lassen sich im Eintrag anpassen.

## Enthalten

- Jahresübersicht: zugesagte Beträge, tatsächliche Geldeingänge, offene Beträge.
- Sponsoren: kompakte, aufklappbare Liste ohne seitliches Scrollen; Kontaktdaten, Paket, Status, Teilzahlungen (kumuliert), letzte Zahlung, Fälligkeit, Werbeleistungs-Checkliste, Notizen.
- Spenden: Geldspenden (auch Teilzahlungen) und Sachspenden mit getrenntem Schätzwert, anonyme Spenden, Zweck, Zahlung/Gegenstand, Dankstatus.
- Offene Aufgaben: Zahlungszusagen, Leistungen, Spendenzusagen, ausstehender Dank. Unter **Druckdaten & Werbeleistungen** Leistung auswählen und Sponsor direkt als erledigt markieren; abgesagte Sponsorings werden ausgeschlossen. Optional nur zugesagte oder offene Einträge anzeigen.
- Sponsorlogo: manuelles Häkchen (auch für extern vorhandene Dateien), Datei hochladen/ersetzen/entfernen und herunterladen. PNG, JPG, WebP, PDF, SVG, EPS und AI (PDF-/EPS-basiert), bis 10 MiB. Dateiinhalte werden ausschließlich als Download ausgeliefert und in SQLite gespeichert; Sicherungen können entsprechend größer werden. Tatsächlich gespeicherte Dateien werden bei Jahresübernahme wiederverwendet, manuelle Logo-Häkchen ohne Datei nicht.
- Druckbare Rechnungen und Zahlungs-/Empfangsbestätigungen, Jahresübersicht sowie CSV-Export.
- CSV-Export und Jahresübernahme der Sponsor-Stammdaten ohne Zahlungs- oder Rechnungshistorie über das Drei-Punkte-Menü neben dem Statusfilter. Zieljahr vorher unter Fest & Sponsoring speichern; bei der Übernahme werden Preis und Standardleistungen des Zieljahres verwendet.
- Fest & Sponsoring: jährliche Festdaten, Programm, Sponsoring-Fristen, Werbeleistungskatalog, Paketpreise und Paket-Zuordnung pflegen. Vorlagen eines anderen Jahres laden, ohne Festtermine zu übernehmen.
- Vereinbarte Gegenleistungen im Sponsorendialog per Checkbox auswählen, Zusatzleistungen über einen Eingabedialog individuell ergänzen und mit dem Sponsor speichern. Paketwahl lädt Jahresvorlagen; bestehende Vereinbarungen werden durch Speichern der Jahresvorlagen nicht verändert.
- Bei der ersten Aktualisierung wird eine separate Tabelle fest_years angelegt. Bestehende Sponsor- und Spendeneinträge bleiben unverändert.
- Geschützter Login mit Einrichtungscode, maximal zwei Konten wie bisher, Admin-Einstellungen.
- SQLite-Datenbank, tägliche lokale Datensicherung (30 Tage), eigener systemd-Dienst.

## Installation (Raspberry Pi OS / Debian, systemd)

1. Das Installationspaket in einem eigenen Verzeichnis entpacken.
2. Als normaler Benutzer in dieses Verzeichnis wechseln und `bash install.sh` ausführen.
   Das Skript benötigt sudo nur für systemd, nicht für die App-Daten.
   Es setzt systemweit verfügbares Flask und Waitress voraus. Die vorhandene
   LagerPilot-/Mein-Zuhause-Installation wird nicht geändert.
3. Der App-Dienst ist nur lokal gebunden und verwendet sichere HTTPS-Cookies.
   Für den Zugriff einen privaten, authentifizierten HTTPS-Zugang einrichten,
   ohne bestehende Dienste zu überschreiben.
4. Einen neuen Benutzer mit dem lokal gespeicherten Einrichtungscode anlegen
   (min. 12 Zeichen Passwort). Den Code und die konkrete Serveradresse
   vertraulich behandeln. Keine Zugangsdaten in GitHub speichern.
5. In Einstellungen Organisationsanschrift, Bankverbindung, Rechnungshinweis
   sowie Zahlungsziel kontrollieren und eintragen.

## Rechnungen im Feuerwehr-Briefdesign

Unter Einstellungen → Rechnungsvorlage kann ein Administrator eine private
JSON-Vorlage oder eine speziell vorbereitete, leere A4-PDF-Vorlage importieren
oder die Daten und Bilder manuell ergänzen.
Die PDF enthält nur die festen Bestandteile und hinterlegte private FFNDf-
Vorlageneinstellungen. Eine beliebige ausgefüllte Rechnung ist keine Vorlage.
Bei PDF-Import bleiben die festen Bestandteile unverändert; für Änderungen
die PDF-Vorlage entfernen und gegebenenfalls ersetzen. Bei längeren Rechnungen
wird das flexible Layout mit den importierten Bildern verwendet. Logo und
Unterschrift (JPG/PNG, maximal 300 KB pro Bild) verbleiben in der lokalen
SQLite-Datenbank und werden mitgesichert; keine privaten Vorlagen in GitHub
hochladen. Eine Unterschrift nur mit entsprechender Freigabe aktivieren.
Absender, Bankdaten, Kontakt und Zahlungsbedingungen vor der Verwendung prüfen.
Die Rechnung zeigt IBAN/BIC sowie Verwendungszweck/Fälligkeit in zwei Spalten.
Darunter steht der gespeicherte Steuerhinweis separat und in kleinerer Schrift.

Im Sponsor die optionale Rechnungsanrede sowie bei Bedarf den Adresszusatz eintragen und die Rechnung öffnen.
Der Adresszusatz steht als separate Zeile vor der Straßenadresse und wird bei der Jahresübernahme und beim CSV-Export berücksichtigt.
Werbepaket und Zwischensumme stehen oben bündig; die Spalte Leistungen
listet jede tatsächlich vereinbarte Leistung einzeln auf, etwas eingerückt unter der Überschrift.
Die Vorschau öffnet innerhalb der App mit einem Schließen-X oben rechts.
Mit Poppler wird die gesamte A4-Seite an den verfügbaren Bildschirm angepasst.
Mit +/− vergrößern und verkleinern; „Ganze Seite“ stellt die Einpassung wieder her.
Bei mehreren Seiten stehen Pfeile zur Seitennavigation zur Verfügung.
PDF speichern oder bei fehlendem PDF-Paket die responsive HTML-Druckansicht verwenden.
Unter Einstellungen → Organisation & Rechnungen den Umsatzsteuerhinweis
prüfen und bei Bedarf anpassen. Standardmäßig wird die Rechnungsnummer im
Dokument nicht angezeigt; die Anzeige lässt sich dort wieder einschalten.
Sie bleibt intern erhalten. Ob das Ausblenden und der Umsatzsteuerhinweis im
Einzelfall zulässig sind, muss die Organisation vor Verwendung prüfen.
Vorhandene Rechnungsnummern werden weiterverwendet. Die Ausgabe basiert auf
den aktuell gespeicherten Sponsordaten und der aktuellen Vorlage; ausgestellte
Rechnungen separat archivieren. Die App sendet Rechnungen nicht automatisch.

Für A4-PDF-Download und Ganzseitenvorschau auf dem Pi die Systempakete installieren:

```bash
sudo apt-get install -y python3-reportlab python3-pypdf fonts-crosextra-carlito poppler-utils
```

Ohne ReportLab oder Poppler steht die HTML-Druckansicht bereit. Carlito ähnelt der metrischen
Schrift der Vorlage; ohne sie wird Helvetica verwendet.

## Daten und Betrieb

- App: ~/ffndf-pi/
- Datenbank: ~/ffndf-pi/data/ffndf.sqlite3
- Konfiguration: ~/ffndf-pi/.env (privat)
- Backup: ~/ffndf-pi/backups/
- Dienst: ffndf.service
- Prüfen: `systemctl status ffndf.service`
- Protokoll: `sudo journalctl -u ffndf.service -n 50 --no-pager`
- Manuelle Sicherung: `sudo systemctl start ffndf-backup.service`

Das Installationsskript erstellt bei vorhandener App-Datenbank eine Sicherung,
bevor es die Programmdateien ersetzt. Zur Wiederherstellung Dienst stoppen,
Sicherung prüfen und kopieren; bestehende Datenbank vorher separat aufbewahren.
Eine SD-Karte kann ausfallen: regelmäßig die Sicherungen zusätzlich verschlüsselt
auf ein externes Medium übertragen.

## Hinweise zum Stand

Neue lokale Datenbank ist zunächst leer. Früher gespeicherte Sponsorendaten aus
Floot/Render wurden nicht automatisch übernommen. Keine echten Spenderdaten in
die separate Browser-Testversion eingeben.
Dies ist ein Verwaltungswerkzeug mit kumulierten Teilzahlungen, keine
revisionssichere Buchhaltung und keine Bankanbindung. Es gibt keine automatische
Spendenmeldung, keine automatische E-Mail oder steuerrechtliche Spendenbestätigung.
Druckdokumente und der Rechnungshinweis müssen vor produktivem Einsatz
entsprechend der Organisation geprüft werden. Keine Sponsorendaten öffentlich
freigeben; Zugriff nach Bedarf mit dem Berechtigungskonzept der Feuerwehr abstimmen.
Der Jahresfilter basiert auf dem zugeordneten Bezugsjahr, nicht auf einer
separaten chronologischen Buchungsliste.

Lokaler SQLite-Logiktest: `python3 test_sqlite.py` (verwendet ein temporäres
Verzeichnis und simuliert Flask-Transport). Vor produktiver Nutzung den echten
Dienst und den Browserzugriff testen.

## GitHub-Updates

Der Raspberry-Pi-Zweig ist `main` im Repository `kaindlniklas-design/ffndf`.
Unter Einstellungen → System & Updates wird der dort veröffentlichte Versionsstand
geprüft, die Versionshistorie angezeigt und der Installationsbefehl bereitgestellt.
Es werden keine Sponsor- oder Spenderdaten an GitHub gesendet.

Erste Installation aus GitHub und spätere Updates (idempotenter Befehl für Termius):

```bash
repo="$HOME/ffndf-main-repo"; if [ -d "$repo/.git" ]; then git -C "$repo" pull --ff-only origin main; else git clone --single-branch --branch main https://github.com/kaindlniklas-design/ffndf.git "$repo"; fi && bash "$repo/install.sh"
```

Der Setup-Code und die SQLite-Datenbank liegen ausschließlich lokal. Die App
installiert Updates nicht selbst mit Root-Rechten; der Administrator bestätigt
den Installationsbefehl in Termius. Der bestehende Dienst ffndf wird dabei neu
gestartet, Mein Zuhause bleibt unberührt.


## 2.3.8 – E-Mail und Updates direkt in der App

- Im Sponsor Kontakt und Ansprache (Du/Sie) auswählen; persönliche Rechnungsanrede bleibt optional.
- Rechnung öffnen → E-Mail. Empfänger, Betreff und Nachricht prüfen/ändern, PDF-Anhang wird automatisch erzeugt. Ohne SMTP-Einrichtung kein Versand. Der Mailserver muss die Absenderadresse erlauben. Bei unbestätigtem Versand vor erneuter Sendung das Postfach prüfen.
- Als Admin unter Einstellungen → E-Mail-Versand: SMTP-Host, Port (587 STARTTLS oder 465 SSL/TLS), Benutzername, Passwort/App-Passwort, Absender und optional Signatur speichern. Kein Klartexttransport; Passwort bleibt in der lokalen SQLite-Datenbank und deren privaten Sicherungen, nie in GitHub oder API-Antworten. Nicht in ungeschützte Sicherungen exportieren.
- Einmalig install.sh aus main über Termius ausführen. Das legt zusätzlich die eigenen root-geschützten FFNDf-Update-Dienste an. Keine Änderung der anderen Raspberry-Pi-Dienste.
- Anschließend im Adminbereich System & Updates → Updates suchen → Update installieren. Nur offizielle neuere Versionen aus main; kompatible Programmdateien werden vorab geprüft, die SQLite-Datenbank und vorige Programmdateien gesichert. Währenddessen ist die App vorübergehend schreibgeschützt. Bei fehlgeschlagener Gesundheitsprüfung wird die vorherige Version wiederhergestellt.
- System-/Abhängigkeitsänderungen (und Änderungen am root-geschützten Update-Worker) erfordern weiterhin den manuellen Installer. Bei Stromausfall oder einem fehlgeschlagenen Rückrollvorgang die privaten Sicherungen nicht löschen; im Zweifel Dienststatus und Journal über Termius prüfen.


## 2.3.9 – Unterstützungsmanagement
- Die Versionshistorie ist eingeklappt; immer nur eine Version geöffnet.
- Neue Sponsoren ohne Paket starten mit „Noch nicht angefragt“. Paketauswahl bestätigt die Zusage; bei kopierten Vorjahrespaketen über „Dieses Paket als zugesagt bestätigen“ bestätigen. Der Status kann bewusst manuell geändert werden.
- Rechnung erstellen (Bestätigung), Mailserver-annahme, Zahlungseingang und Werbeleistungen aktualisieren den Ablauf. „Bezahlt“ verlangt vollständigen Zahlungseingang; „Abgeschlossen“ zusätzlich alle vereinbarten Leistungen. Teilzahlungen bleiben Teilzahlungen. Beim Rückgängigmachen der Zahlung/Leistung wird der Status neu abgeleitet.
- Versanddatum wird nur bei erfolgreicher SMTP-Annahme bzw. manuell bestätigtem Versand vermerkt. Alte interne Rechnungsnummern belegen nur die Erstellung, nicht den Versand. Frühere Nachfassen-Einträge bleiben als getrennte Markierung erhalten.
- Statusbalken sind Filter; überfällige Beträge werden in der Liste und Aufgaben sichtbar. Bestätigte Sponsorings werden über alle fortgeschrittenen Statusstufen summiert.

## 2.4.0 – Jahresübersicht und Sponsoring-Abwicklung

- Unter Fest & Sponsoring Festdaten, Rückmeldefrist, Leistungen mit Beschreibungen und optionalen Bildern sowie Paketpreise und -namen pflegen. Die Gold-, Silber- und Bronze-Schlüssel bleiben intern stabil. Hauptsponsor-Zuschlag ist pro Jahr einstellbar. Speichern, PDF-Vorschau erzeugen, prüfen und freigeben. Die Freigabe sperrt die Daten; nur Admins können bewusst eine neue Revision beginnen. Alte freigegebene PDFs bleiben archiviert, neue Anfragen sind bis zur erneuten Freigabe gesperrt.
- Beim Sponsor die Sponsoringanfrage mit freigegebenem PDF öffnen und vor dem Versand prüfen. Signatur aus den SMTP-Einstellungen (bei fehlender Signatur aus den lokal gespeicherten Organisationsdaten). Erfolgreiche SMTP-Annahme aktualisiert den Status und dokumentiert die Version.
- Naturalvergütung getrennt vom tatsächlichen Geldbetrag erfassen; Gold-Paket wird vorausgewählt. Pro Jahr maximal ein Hauptsponsor, mit gesonderter Rechnungsposition und Werbeleistungen. Beim Wechsel vorhandener Sponsoringdaten tatsächliche Zahlungseingänge kontrollieren.
- Status Bezahlt kann direkt den vollständigen offenen Geldbetrag erfassen. Bei Barzahlung wird eine Aufgabe für die Zahlungsbestätigung angelegt. Zahlungsbestätigung vor Versand prüfen und versenden oder manuell als erledigt markieren.
- SEPA-QR auf Rechnungen für den offenen Geldbetrag; tatsächliche Kontodaten und Scan in der Bank-App prüfen. Bei vollständig beglichenen Rechnungen kein Zahlungs-QR.
- Unter Einstellungen Rechnungen des ausgewählten Jahres als ZIP exportieren. Archivierte PDFs bleiben unverändert; ältere Rechnungen ohne gespeichertes PDF werden aus aktuellen Daten rekonstruiert und gesondert gekennzeichnet. Die ZIP-Datei selbst auf dem Feuerwehr-NAS speichern.
- App-Logo wird aus der lokal gespeicherten Rechnungsvorlage geladen und führt zur Übersicht.
- Datenbankmigration ergänzt neue Felder und Tabellen; vorhandene Sponsoren, Zahlungen und Dokumente bleiben erhalten.

## 2.5.0 – Finanzmanagement

Einsatzverrechnung: Tarifkatalog 2026, Entwurf, Prüfung, Freigabe, unveränderliches PDF, E-Mail und Zahlungserfassung. Vor der ersten Freigabe muss ein Administrator in Einstellungen die örtliche Anwendbarkeit der Tarifordnung ausdrücklich bestätigen. Die Kostenpflicht und Rechtsgrundlage sind je Einsatz zu dokumentieren; die App entscheidet dies nicht automatisch. Neue Tarife als Version anlegen. Entwürfe können geändert werden; freigegebene Rechnungen nicht. Jahresauswertung und PDF-ZIP stehen zur Verfügung.

Sponsoringübersicht: automatische Darstellung im Stil der Originalvorlage oder fertiges PDF privat hochladen. Das gespeicherte PDF wird nach Kontrolle freigegeben; alle Jahresdaten sind dann gesperrt. Die genauen Jahresdetails der Werbeleistungen bitte in Fest & Sponsoring pflegen.

## 2.5.1 – Bankverbindungen und gemeinsame Dokumentgestaltung

- Unter **Einstellungen → Organisation & Rechnungen** ist Sparkasse weiterhin das Konto für Sponsoring/Spenden. Raiffeisen erhält eigene IBAN-, BIC-, Bank- und Kontoinhaberfelder. Bankdaten bleiben lokal in SQLite; das öffentliche Repository enthält keine zusätzlichen Kontonummern aus persönlichen Vorlagen.
- Einsatzentwürfe zeigen keine Sparkassen-Bankdaten. Die Freigabe verlangt die separate, prüfziffergültige Raiffeisen-IBAN und BIC; QR und Zahlungsblock verwenden dieses Konto. Bereits freigegebene PDFs bleiben unverändert.
- Einsatzrechnungen und Zahlungs-/Spendenbestätigungen verwenden dieselben gespeicherten Logo-/Unterschriftbilder und Briefkopfangaben wie Sponsoringrechnungen. Empfangsbestätigungen werden nur für tatsächlich erfasste Eingänge erstellt und enthalten keinen Zahlungs-QR.
- ‚Raiffeisen für übrigen Zahlungsverkehr‘ ist die Konto-Vorgabe; eine eigenständige Ausgabenbuchhaltung ist nicht enthalten.

## 2.5.2 – Mobile Darstellung und Eingabeprüfung

- Mengenprüfung für Einsatzpositionen korrigiert (ganze Mengen, Dezimalmengen bei Verbrauchsmaterial).
- Dreizeilige mobile Navigation, zentrierte Buttontexte ohne Umbruch, Dialoge ohne horizontales Verschieben.
- Zahlungs-QR mit ursprünglichem Geldbetrag auch bei bezahlten Rechnungen; archivierte PDFs bleiben unverändert.

## 2.5.3 – Einsatzrechnungsvorschau und kompakte Erfassung

- A4-Vorschau für gespeicherte kostenpflichtige Entwürfe und freigegebene Einsatzrechnungen.
- Einklappbare Tarifpositionen, Entwurfskachel mit Betrag und Anzahl, umrandete Navigation.
- Updateprüfung mit Cache-Buster.

## 2.6.0 – Sponsoring-Zeitplan

- Jahresplanung in Fest & Sponsoring; Terminlisten, Zahlungsstichtag und Aufgaben.
- Versandlisten zum Prüfen und manuellen Sammelversand, Dank mit Rechnung und Logo.
- Zahlungsausnahmen, frühzeitige Abrechnung, Logo-Bestätigung; neue Kontakte per Du.


### Jahresvergleich und historisches Sponsoringarchiv (ab 2.7.0)

Unter **Auswertung → Jahresvergleich** stehen die tatsächlichen Geldeingänge nach Bezugsjahr in einem gestapelten Balkendiagramm. Zeitraum wählen und Jahresdetails aufklappen. Offene Forderungen und Naturalvergütungen werden getrennt ausgewiesen. Die Daten stammen unmittelbar aus der lokalen Datenbank; es gibt keine vorgegebenen historischen Finanzwerte.

Unter **Fest & Sponsoring** sind für 2023, 2024 und 2025 die damaligen Angebote mit Preisen, Leistungen und Festdatum hinterlegt. Bestehende gespeicherte Jahresvorlagen werden nicht überschrieben. Historische Original-PDFs bleiben im lokalen, authentifizierungspflichtigen Archiv und werden nicht für den automatischen E-Mail-Versand freigegeben. Private Daten und Originaldateien gehören nicht in dieses öffentliche Repository.

**Ab 2.7.1:** Jahresvergleich ab 2016, standardmäßig alle Jahre, wahlweise nur Sponsoring und Spenden. 2020 und 2021 sind als „Kein Fest – Corona“ gekennzeichnet; tatsächliche andere Einnahmen bleiben sichtbar. Fehlende Daten (z. B. 2018 vor einem späteren Import) sind keine Null-Einnahmen. Die historischen Importskripte enthalten private Daten und werden nicht im Repository veröffentlicht.

### Mitgliederverwaltung (ab 2.7.2)

Als Administrator in **Einstellungen → Mitglieder** eigene Konten für Kommandant, Kassier und Mitglieder hinzufügen. Jedes Konto verwendet eine eigene E-Mail-Adresse und ein Passwort (mindestens 12 Zeichen). Ab 2.7.3 haben Kommandant und Kassier ausschließlich Leserechte für Jahresvergleiche (Sponsoring und Geldspenden) sowie bestätigte Sponsoren mit Paket und Zahlungsbeträgen. Rechnungen, Dokumente, Kontaktdaten und sämtliche Änderungsfunktionen sind serverseitig gesperrt; nur das eigene Passwort kann geändert werden. Normale Mitglieder behalten ihre bisherigen Arbeitsrechte. Vorhandene Konten bleiben unverändert und können einer Funktion zugeordnet werden. Konten können deaktiviert, reaktiviert und Passwörter zurückgesetzt werden; betroffene Sitzungen werden beendet. Die öffentliche Registrierung mit Einrichtungscode dient nur der Ersteinrichtung. Zugangsdaten sicher persönlich weitergeben; Mitglieder können unter Einstellungen ihr Passwort selbst ändern.
