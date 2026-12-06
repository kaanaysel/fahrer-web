# Lohnabrechnungsprüfung

Administratoren finden das Modul in der bestehenden Navigation unter **Lohnabrechnungsprüfung**. Der bisherige Lohnabrechnungsimport und die Veröffentlichung im Fahrerportal bleiben getrennt.

## Benutzung

1. Abrechnungsmonat auswählen.
2. PDF-Modus: digitale Shiftbase- und DATEV-Sammel-PDFs hochladen.
3. Cloud-Modus: DATEV-PDF hochladen. Geprüft werden die zur Abrechnung eingetragenen Cloud-Stunden; tatsächlich geleistete Stunden werden zusätzlich angezeigt. Eine optional hochgeladene Shiftbase-PDF liefert bei eindeutiger Zuordnung verifizierte Abwesenheitsstunden.
4. Auffälligkeiten, nicht eindeutige Namen und fehlende Dokumente prüfen. Zuordnungsvorschläge sind keine automatische Identitätsentscheidung.
5. Excel-Prüfbericht oder Abweichungsbericht herunterladen. Kommentare und manuelle Prüfvermerke bleiben von den rechnerischen Ergebnissen getrennt.

## Architektur und Sicherheit

- payroll_audit.py: lokale Textauswertung mit der bestehenden Bibliothek pypdf 5.9.0, exakte Zeit-/Centberechnung und getrennte Kategorien. Keine OCR, KI oder API.
- payroll_audit_web.py: bestehende Flask-Adminrechte, CSRF, No-Cache-Header, eigene Prüfgeschichte und Excel-Export (openpyxl).
- Unter **Mitarbeiterzuordnung** werden Cloud-Fahrer, Shiftbase-ID und anhand der importierten Original-PDF bestätigte DATEV-Namen samt Personalnummer zentral verwaltet. Dauerhafte DATEV-Zuordnungen werden für Portal und neue Prüfungen verwendet. Historische Audit-Zuordnungen bleiben als Fallback erhalten; neue manuelle Prüfkorrekturen gelten nur für den jeweiligen Prüflauf. Alte Krank-/Urlaub-Zuordnungen werden erst bei einer neuen live geprüften zentralen Bestätigung ersetzt. Widersprüche werden nicht automatisch überschrieben.
- Die Prüftabellen und die zentrale DATEV-Identitätstabelle werden mit der vorhandenen SQLite/PostgreSQL-Verbindung angelegt. Bestehende Originalstunden, historische Prüfergebnisse und veröffentlichte PDF-Dateien werden nicht verändert.
- Original-PDFs, Adressen, Bank- und Steuerdaten werden nicht als Prüfdateien gespeichert. Identitätsinformationen, benötigte Stunden-/Abwesenheitsdaten, Hashes und Prüfergebnisse sind vertrauliche Daten in der bestehenden Datenbank. Die Datenbank-Backups müssen entsprechend geschützt sein.
- Niemals echte Mitarbeiter-PDFs oder personenbezogene Regressionstestwerte in dieses öffentliche Repository oder GitHub-Actions-Artefakte hochladen.

## Prüfgrenzen

Die Prüfung kontrolliert Datenübertragung und rechnerische Abweichungen, nicht arbeitsrechtliche Zahlungsansprüche. Festgehälter, pauschaler Aushilfslohn ohne unabhängig bestätigten Stundensatz, nicht erkannte Lohnarten oder Korrekturabrechnungen werden nicht als sicher korrekt eingestuft. Abrechnungen anderer Monate werden zurückgewiesen. Unbekannte Abwesenheitsstunden in Cloud-Daten bleiben unbekannt; die vorhandenen Tagesfelder allein sind keine verlässliche Stundenbasis. Die Abwesenheitstage werden aus der Arbeitszeitquelle gezählt, nicht aus leeren DATEV-Tagesfeldern abgeleitet.

Ein Abgleich über mehrere Korrekturabrechnungen, eigenständige strukturierte Abwesenheitsstunden in der Cloud und explizite DATEV-Tagesfelder benötigen weitere format- bzw. fachbezogene Regeln. Aktuell werden solche nicht eindeutig prüfbaren Sachverhalte nicht automatisch freigegeben.

## Tests

python -m unittest discover -s tests -v

Die automatisierten Tests verwenden ausschließlich synthetische PDF-Dokumente. Die Originaldateien bleiben außerhalb des Repositories. Das Modul muss vor Einsatz mit den tatsächlichen Formaten und der eingesetzten Datenbank geprüft werden.
