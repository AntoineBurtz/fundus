# Fundus

Selbst gehostete Plattform zum **Sammeln, Sichern, Einordnen und Darstellen** von Rechercheinhalten – für Reportagen, Business Research und alles, wo viele Quellen zusammenkommen.

## Was Phase 1 kann

| Bereich | Funktion |
|---|---|
| **Recherchen** | Getrennte Projekte mit Beschreibung, Tags, Status-Filtern |
| **Webseiten** | Original-HTML, Screenshot der ganzen Seite, PDF und gerenderte Fassung (auch JavaScript-Seiten); lesbarer Haupttext + Metadaten (Titel, Autor:in, Medium, Datum) |
| **Beweissicherung** | Jede Sicherung ist eine *Fassung* mit SHA-256 aller Dateien, Manifest und unabhängigem Zeitstempel (RFC 3161). Nachweis-Paket als ZIP mit Prüfanleitung |
| **Änderungsüberwachung** | Seiten alle 6 h / täglich / wöchentlich prüfen; neue Fassung bei Änderung, Vorher-nachher-Vergleich, Hinweis bei Löschung, optional Push-Nachricht |
| **archive.org** | Auf Knopfdruck zusätzlich öffentlich bei der Wayback Machine sichern |
| **Social-Media-Beobachtung** | Instagram- und TikTok-Accounts beobachten: neue Stories (auch Highlights/Beiträge) automatisch sichern, versiegeln und transkribieren |
| **Videos & Podcasts** | Download per yt-dlp (YouTube, Mediatheken, ARD Audiothek, SoundCloud, direkte MP3/MP4 …). Vorhandene Untertitel werden direkt als Transkript übernommen, sonst lokale Transkription mit Whisper – jeweils mit Zeitstempeln |
| **Transkription auf CPU** | Modell pro Quelle wählbar, Fortschritt mit Restzeit, Abbrechen, eigene Warteschlange (Webseiten warten nie hinter einem langen Podcast) |
| **Dateien** | PDF, Word, Text, HTML, Audio, Video, Bilder hochladen |
| **Scans & Handschriften** | Fotos, Scans, PDFs oder IIIF-Manifeste (BHL, Archive) als Seiten importieren. Zeilen werden erkannt (Druck: Tesseract, Handschrift: Kraken); unter jeder Bildzeile steht der maschinenlesbare Text zum Korrigieren. Lesefassung zum Markieren und Zitieren mit Seite + Zeile, Faksimile mit eingezeichneten Zeilen, Bildausschnitte für den Schriftvergleich, Export als TXT und PAGE-XML. Große PDFs: alle Seiten übernehmen, nur ausgewählte erkennen |
| **Übersetzung & KI-Lesen** | Über einen KI-Anbieter (OpenAI-kompatibel: OpenRouter, Ollama, LM Studio …) Zeilen übersetzen – zeilentreu mit Seitenkontext, unter jeder Zeile oder als Fließtext neben dem Original – und schwierige Zeilen vom Bild lesen lassen |
| **Thesen & Indizienkette** | Befunde, Hypothesen und offene Fragen als Kette – von der Herkunft und vom Ergebnis her. Lücken werden sichtbar, konkurrierende Hypothesen stehen nebeneinander, jede mit Belegen dafür/dagegen (Markierungen, Bildausschnitte) und Prüfschritten |
| **Notizen** | Eigene Notizen (Telefonate, Beobachtungen) als vollwertige Quelle |
| **Zeitliche Einordnung** | Drei getrennte Daten: *veröffentlicht*, *gesichert* (automatisch), *betrifft* (Ereignisdatum, auch als Zeitraum). Unvollständige Daten wie „2019“ oder „03.2019“ sind erlaubt |
| **Markieren** | Text auswählen → Farbe wählen. Notiz, Tags und eigenes Datum je Markierung. In Transkripten mit Timecode |
| **Transkript ↔ Player** | Zeitstempel anklicken springt im Player, Transkript läuft beim Abspielen mit |
| **Zeitstrahl** | Pro Recherche, wahlweise nach Ereignis-, Veröffentlichungs- oder Sicherungsdatum; datierte Markierungen erscheinen als eigene Einträge |
| **Suche** | Volltext über Texte, Transkript-Segmente, Markierungen und Notizen; Präfixsuche, „Phrasen“, `-ausschließen`, `OR` |
| **Bewertung** | Status (neu / zu prüfen / verifiziert / verworfen) und Glaubwürdigkeit 1–5 |
| **Export** | Dossier als Markdown mit allen Quellen, Metadaten, Prüfsummen und Zitaten; „Zitat kopieren“ mit Quellenangabe |
| **Schnell erfassen** | Bookmarklet für den Browser, `/add?url=…` für Teilen-Menüs |

## Starten

### Unraid

Siehe **[docs/UNRAID.md](docs/UNRAID.md)** – Installation über eine Vorlage mit automatischen Updates aus der GitHub Container Registry.

### Docker Compose

```bash
docker compose up -d --build
# → http://<server>:8000
```

Alle Daten (Datenbank, gesicherte Seiten, Mediendateien, Whisper-Modelle) liegen in **einem Ordner** (`/data` im Container). Auf Unraid den Pfad z. B. auf `/mnt/user/appdata/fundus` legen – dann reicht ein Backup dieses Ordners.

Beim ersten Transkribieren lädt Whisper das Modell herunter (Modell `small` ≈ 480 MB).

### Lokal ohne Docker

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
# ffmpeg muss installiert sein
uvicorn app.main:app --reload
pytest
```

## Beweissicherung

Jede Sicherung einer Quelle wird als **Fassung** abgelegt (`files/<quelle>/v1`, `v2`, …):

| Datei | Inhalt |
|---|---|
| `page.html` | Antwort des Servers, unverändert |
| `screenshot.png` | Ganze Seite, wie sie im Browser aussah (Cookie-Hinweis wird automatisch bestätigt) |
| `seite.pdf` | Druckfassung |
| `gerendert.html` | Seite nach dem Ausführen von JavaScript |
| `manifest.json` | Liste aller Dateien mit SHA-256, URL, Abrufzeit, HTTP-Status |
| `manifest.tsr` | Zeitstempel eines unabhängigen Dienstes über die Prüfsumme des Manifests |

**Zeitstempel:** Fundus schickt nur die SHA-256-Prüfsumme des Manifests an einen Zeitstempeldienst nach RFC 3161 (Standard: DigiCert, Rückfall freetsa.org). Der Inhalt der Recherche verlässt den Server nicht. Die Signatur belegt gegenüber Dritten, dass genau diese Dateien spätestens zu diesem Zeitpunkt vorlagen – nicht nur laut eigener Serveruhr. Ist kein Internet erreichbar, bleibt die Sicherung gültig und der Zeitstempel kann später nachgefordert werden.

**Nachweis-Paket:** Pro Fassung als ZIP herunterladbar, mit allen Dateien, Manifest, Zeitstempel und `PRUEFEN.txt` – einer Anleitung, wie Dritte die Echtheit mit `sha256sum` und `openssl ts -verify` selbst prüfen.

**Überwachung:** In der Seitenleiste unter „Sicherung“ einschalten. Fundus vergleicht den Haupttext (Werbung, Navigation usw. werden ignoriert). Bei einer Änderung entsteht eine neue Fassung mit Screenshot und Zeitstempel, die Quelle wird markiert und der Unterschied lässt sich Absatz für Absatz ansehen. Liefert die Seite 404/410, wird das als eigene Fassung festgehalten. Dein Lesetext und deine Markierungen bleiben bei der ursprünglichen Fassung.

**Benachrichtigung:** `FUNDUS_NOTIFY_URL` auf ein [ntfy](https://ntfy.sh)-Topic (z. B. `https://ntfy.sh/mein-geheimes-topic`) oder einen Home-Assistant-Webhook (`http://homeassistant.local:8123/api/webhook/fundus`) setzen. Home Assistant erhält JSON mit `title`, `message`, `url`.

**archive.org:** Nur auf Knopfdruck. Achtung: Die Sicherung ist öffentlich einsehbar – bei vertraulichen Recherchen ggf. erst nach Veröffentlichung nutzen.

## Stories beobachten (Instagram, TikTok)

Im Projekt unter **Beobachtete Accounts** einen Account eintragen und wählen, was gesichert werden soll: Stories, Highlights (Instagram) und/oder neue Beiträge. Fundus fragt im gewählten Intervall nach (Standard alle 3 Stunden, mit ±20 % Zufall) – Stories sind 24 Stunden sichtbar, so geht nichts verloren.

**Beim Hinzufügen** werden alle aktuell sichtbaren Stories sofort gesichert. Optional lassen sich dabei auch **bisherige Beiträge** laden – alle oder ab einem Datum – sowie alle Highlights. Dasselbe geht jederzeit später über **„Archiv nachladen“** am Account. Fundus blättert dabei nur so weit zurück wie nötig (angeheftete Beiträge werden übersprungen) und setzt nach einem Abbruch dort fort, wo es aufgehört hat. Bei großen Profilen kann das Stunden dauern; ein Startdatum ist schonender für das Recherche-Konto.

Jeder neue Inhalt wird eine eigene Quelle mit Datum, Bildunterschrift, Prüfsumme und Zeitstempel; Videos werden transkribiert. Getaggt wird mit `Story`/`Highlight`/`Beitrag` und `@account`. Doppelte Inhalte werden nie erneut geladen.

**Voraussetzung:** Unter **Einstellungen** die Cookies eines eigenen Recherche-Kontos hochladen (Anleitung dort). Nie das private Konto verwenden – automatisierte Abrufe verstoßen gegen die Nutzungsbedingungen der Plattformen und können zur Sperrung führen. Läuft die Anmeldung ab, zeigt Fundus das an und schickt eine Benachrichtigung.

Technik: [gallery-dl](https://github.com/mikf/gallery-dl). Instagram funktioniert in der Regel zuverlässig; die TikTok-Unterstützung von gallery-dl ist wechselhaft. Bei Problemen hilft oft ein Update des Images (gallery-dl wird bei jedem Build aktuell installiert).

## Einstellungen (Umgebungsvariablen)

| Variable | Standard | Bedeutung |
|---|---|---|
| `FUNDUS_DATA_DIR` | `./data` | Datenordner |
| `FUNDUS_WHISPER_MODEL` | `small` | `tiny`, `base`, `small`, `medium`, `large-v3` – größer = genauer, langsamer |
| `FUNDUS_WHISPER_LANGUAGE` | *(leer)* | Leer = automatisch, sonst z. B. `de` |
| `FUNDUS_WHISPER_DEVICE` | `auto` | `cpu` oder `cuda` (mit NVIDIA-GPU deutlich schneller) |
| `FUNDUS_WHISPER_THREADS` | `0` | CPU-Threads für Whisper; `0` = halbe Kernzahl, damit der Server nebenher reaktionsfähig bleibt |
| `FUNDUS_SUBTITLES` | `auto` | `auto` = handgemachte Untertitel bevorzugt, automatische (Originalsprache) akzeptiert · `manual` = nur handgemachte · `off` = immer Whisper |
| `FUNDUS_SUBTITLE_LANGS` | `de,en` | Bevorzugte Untertitelsprachen |
| `FUNDUS_KEEP_VIDEO` | `0` | `1` = Video behalten, sonst nur Tonspur |
| `FUNDUS_CAPTURE` | `1` | Screenshot/PDF per Chromium; `0` = aus |
| `FUNDUS_CAPTURE_ACCEPT_COOKIES` | `1` | Cookie-Hinweise vor dem Screenshot automatisch bestätigen |
| `FUNDUS_TSA_URLS` | DigiCert, freetsa.org | Zeitstempeldienste (Komma-getrennt, der Reihe nach); leer = keine Zeitstempel |
| `FUNDUS_NOTIFY_URL` | *(leer)* | ntfy-Topic oder JSON-Webhook für Änderungsmeldungen |
| `FUNDUS_BASE_URL` | *(leer)* | Adresse von Fundus, z. B. `http://unraid:8000`, für Links in Meldungen |
| `FUNDUS_SOCIAL_USER_AGENT` | *(leer)* | User-Agent des Browsers, aus dem die Social-Media-Cookies stammen |
| `FUNDUS_KRAKEN` | `1` | Zeilen in Handschriften mit Kraken finden; `0` = aus (Zeilen von Hand ziehen) |
| `FUNDUS_KRAKEN_MODEL` | *(leer)* | Pfad zu einem Kraken-Erkennungsmodell (z. B. McCATMuS), dann liest Kraken auch den Text der Handschrift-Zeilen |
| `FUNDUS_SCAN_DPI` | `300` | Auflösung beim Umwandeln von PDF-Seiten in Bilder |
| `FUNDUS_SCAN_MAX_PAGES` | `400` | Höchstzahl Seiten pro Import (IIIF-Manifeste enthalten oft ganze Bände) |
| `FUNDUS_USER` / `FUNDUS_PASSWORD` | `fundus` / *(leer)* | Einfacher Zugangsschutz; leer = aus |

## Transkription ohne Grafikkarte

1. **Untertitel zuerst:** Bei YouTube, ARD/ZDF-Mediathek & Co. nimmt Fundus vorhandene Untertitel (WebVTT, SRT, TTML) – das dauert Sekunden. Automatisch *übersetzte* Untertitel werden nie verwendet. Die Herkunft steht bei jeder Quelle („Transkript: Untertitel (de)“ bzw. „Whisper small“).
2. **Whisper als Rückfall:** Gibt es keine Untertitel, transkribiert Whisper auf dem Prozessor. Grobe Richtwerte für 1 Stunde Audio: `tiny`/`base` 5–15 Min., `small` 20–60 Min., `medium` 1–3 Std.
3. **Modell je Quelle:** Beim Hinzufügen unter „Transkription“ oder später über „Neu transkribieren“ wählbar – etwa erst `base` für einen schnellen Überblick, dann `medium` für ein Interview, aus dem zitiert wird.
4. **Eigene Spur:** Transkriptionen laufen nacheinander in einer separaten Warteschlange. Webseiten, Uploads und Downloads werden parallel weiter verarbeitet.

Laufende Transkriptionen zeigen Fortschritt und Restzeit und lassen sich abbrechen. Nach einem Neustart des Containers werden unterbrochene Jobs automatisch neu gestartet.

## Scans und Handschriften

Neue Quelle über **Scan / Handschrift**: Fotos, Scans oder ein PDF hochladen – oder die Adresse eines **IIIF-Manifests** angeben (Biodiversity Heritage Library, Internet Archive, viele Bibliotheken und Museen). Bei PDFs und Manifesten lassen sich Seiten wählen („336-338“). Bei großen Dokumenten am besten alles übernehmen und unter **„Davon gleich erkennen“** nur die Seiten angeben, die du jetzt brauchst – weitere Seiten wählst du später in der **Seitenübersicht** aus. Die Originale werden wie jede Quelle mit Prüfsumme und Zeitstempel gesichert.

| Art | Zeilen | Text |
|---|---|---|
| **Druck** | Tesseract | Tesseract (Sprachen wählbar: Englisch, Deutsch, Latein, Französisch, Niederländisch, Italienisch, Japanisch, Fraktur – bei gemischten Texten mehrere, z. B. Englisch + Latein) |
| **Handschrift** | Kraken (Grundlinie + Umriss) | von Hand darunter tippen, per KI vom Bild lesen lassen – oder mit `FUNDUS_KRAKEN_MODEL` |
| **Ohne Erkennung** | im Faksimile von Hand ziehen | von Hand |

Ansichten je Quelle:

- **Zeilen** – Bildstreifen der Zeile, darunter der Text. `Enter` speichert und springt weiter, `Strg+Enter` markiert die Zeile als *geprüft*. Unsichere Lesungen bekommen ein **?** (und im Text z. B. `[Z?]`). **Mehrere Zeilen auswählen:** Klick auf die Zeilennummer, `Shift`-Klick für einen Bereich, „Seite auswählen“ für alle Zeilen einer Seite. Die Leiste unten markiert sie gemeinsam als geprüft/unsicher, löscht sie, liest sie **neu mit einer anderen Sprache** (z. B. die lateinische Diagnose mit Latein) oder **per KI vom Bild** und übersetzt sie. Mit „Übersetzung zeigen“ steht unter jeder Zeile ihre Übersetzung – zum Korrigieren oder Eintippen von Hand.
- **Lesefassung** – nur der Text mit Seitenwechseln. Markieren wie überall; Zitate und das Dossier tragen „S. 2, Z. 5“ bzw. die eigene Seitenbezeichnung („fol. 12r“). Doppelklick springt zur Bildzeile. Übersetzung auf Wunsch unter jeder Zeile.
- **Übersetzung** – je Seite Original und Übersetzung als Fließtext nebeneinander; Export als TXT mit Übersetzung.
- **Seiten** – Vorschaubilder aller Seiten mit Stand (nicht erkannt / n Zeilen / geprüft). Seiten anhaken („3-5, 9“, „alle noch nicht erkannten“) und gemeinsam erkennen, übersetzen, per KI lesen oder entfernen.
- **Faksimile** – ganze Seiten mit eingezeichneten Zeilen (grün = geprüft, gelb = unsicher). Zeilen von Hand ziehen, **Ausschnitte markieren** (Etikett, Wort, Unterschrift) und unter *Ausschnitte* auf Projektebene in gleicher Höhe nebeneinanderlegen – für den Schriftvergleich.

Die Suche findet jede Zeile einzeln und springt zur Stelle im Bild. Historische Schreibweisen werden dabei vereinheitlicht: `ſ`→`s`, `æ`→`ae`, Ligaturen, Umlaute/Akzente (`Japönia` wird mit „japonia“ gefunden). Export: **TXT** (mit Zeilennummern) und **PAGE-XML** für Transkribus/eScriptorium.

### Übersetzen und Lesen per KI

Unter **Einstellungen → KI-Anbieter** eine OpenAI-kompatible Adresse eintragen – etwa `https://openrouter.ai/api/v1` mit Schlüssel und Modell (z. B. ein günstiges Textmodell zum Übersetzen, ein Bildmodell wie Gemini oder GPT-4o zum Lesen) oder ein lokales Ollama (`http://SERVER:11434/v1`, ohne Schlüssel). Alternativ per `FUNDUS_AI_URL`, `FUNDUS_AI_KEY`, `FUNDUS_AI_MODEL`, `FUNDUS_AI_VISION_MODEL`.

- **Übersetzen** schickt den erkannten Text seitenweise, Zeile für Zeile nummeriert, mit Nachbarzeilen als Zusammenhang. Wissenschaftliche Namen bleiben stehen, getrennte Wörter werden der Zeile zugeordnet, in der sie beginnen. Vorhandene Übersetzungen werden nur auf Wunsch ersetzt; ausgewählte Zeilen immer. Herkunft steht an jeder Zeile („KI (Modell)“ oder „von Hand“).
- **Vom Bild lesen** schickt nur den Bildstreifen einer Zeile und bittet um eine buchstabengetreue Lesung (ſ, Ligaturen, Abkürzungen bleiben). Das Ergebnis ist „nicht geprüft“.
- Gesendet wird nur, was ausdrücklich angestoßen wird. Bei vertraulichen Recherchen ein lokales Modell verwenden. KI-Aufgaben laufen in einer eigenen Warteschlange.

Kraken läuft im Image in einer eigenen Python-Umgebung mit CPU-PyTorch (~1 GB). Wer keine Handschriften braucht, baut mit `--build-arg WITH_KRAKEN=0`. Zeilensuche auf der CPU: grob 10–20 Sekunden pro Seite.

## Thesen und Indizienkette

Tab **Thesen** in jeder Recherche. Drei Arten von Aussagen: **Befund** (belegt), **Hypothese** (zu prüfen), **offene Frage**. Mit „folgt auf“ / „führt zu“ werden sie zu einer Kette verbunden. Die Kette lässt sich **von beiden Seiten** aufbauen – Beispiel *Popillia japonica*:

- von der Herkunft: *Siebold sammelt in Japan (1823–29)* → *Sammlung kommt nach Leiden (de Haan)*
- vom Ergebnis: *Hope besitzt das Exemplar „2guttata / Japonia“* → *Newman beschreibt die Art (1838)*

Solange die Teile nicht verbunden sind, zeigt die Darstellung dazwischen ein **?**. Ein Klick darauf legt eine Hypothese an, die genau diese Lücke schließt. Mehrere Hypothesen für dieselbe Lücke („de Haan schickt Doubletten an Hope“, „Hope kauft über einen Händler“) stehen nebeneinander und werden als *konkurrierend* gekennzeichnet. Jede Aussage sammelt:

- **Belege** dafür, dagegen oder als Kontext – Markierungen (mit „S. x, Z. y“ bei Scans), Bildausschnitte, ganze Quellen oder eine Notiz. Markierungen lassen sich auch direkt in der Quelle verknüpfen; dort sieht man dann, wozu eine Stelle Beleg ist.
- **Prüfschritte** – was die Annahme bestätigen oder widerlegen würde, mit Haken und Ergebnis. So wird aus der Lücke eine Liste konkreter Rechercheaufgaben.

Status je Aussage: belegt, gut gestützt, offen, fraglich, widerlegt. Das Dossier (Markdown) enthält die Thesen mit Belegen und Prüfschritten.

## Aufbau

```
app/
  main.py          Web-Oberfläche + JSON-API (FastAPI)
  repo.py          Datenzugriff, Suche, Zeitstrahl, Jobs
  db.py            SQLite-Schema (inkl. FTS5-Volltextindex)
  worker.py        Hintergrund-Abarbeitung (Abruf, Download, Transkription)
  render.py        Text + Markierungen → HTML
  evidence.py      Fassungen, Manifest, Nachweis-Paket
  tsa.py           RFC-3161-Zeitstempel
  diff.py          Vergleich zweier Fassungen
  social.py        Beobachtete Accounts, Cookies der Recherche-Konten
  scan.py          Scans: Seiten, Zeilen, Ausschnitte, Lesefassung, Übersetzung, PAGE-XML
  theses.py        Thesen: Befunde, Hypothesen, Fragen, Belege, Prüfschritte, Kettendarstellung
  ai.py            KI-Anbieter (OpenAI-kompatibel): Übersetzen, Zeilen vom Bild lesen
  ingest/          web.py · media.py · transcribe.py · files.py · capture.py · watch.py · accounts.py
                   scan.py (Import, Erkennung, Neu lesen, Übersetzen) · htr.py (Tesseract, Kraken) · kraken_run.py
  templates/       Jinja2-Vorlagen
  static/          CSS + JS (kein Build-Schritt)
tests/
docs/ROADMAP.md    Nächste Ausbaustufen
```

Markierungen speichern Zeichenpositionen im extrahierten Text **und** das Zitat selbst. Ändert sich der Text (z. B. durch Neu-Transkription), werden sie automatisch neu verortet; nicht mehr auffindbare Stellen werden gesondert angezeigt statt stillschweigend zu verschwinden.
