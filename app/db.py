"""SQLite-Datenbank: Schema, Verbindungen, Migrationen."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import config

SCHEMA_VERSION = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    archived    INTEGER NOT NULL DEFAULT 0
);

-- Eine Quelle: Webseite, Video, Audio/Podcast, Dokument oder eigene Notiz
CREATE TABLE IF NOT EXISTS sources (
    id            INTEGER PRIMARY KEY,
    project_id    INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL,              -- web | video | audio | document | image | note
    title         TEXT NOT NULL DEFAULT '',
    url           TEXT,
    author        TEXT NOT NULL DEFAULT '',
    site_name     TEXT NOT NULL DEFAULT '',
    description   TEXT NOT NULL DEFAULT '',
    language      TEXT NOT NULL DEFAULT '',
    -- drei Zeitebenen
    published_at  TEXT,                       -- wann veröffentlicht
    captured_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')), -- wann gesichert
    event_date    TEXT,                       -- worauf sich der Inhalt bezieht
    event_date_end TEXT,
    -- Einordnung
    status        TEXT NOT NULL DEFAULT 'neu', -- neu | zu prüfen | verifiziert | verworfen
    credibility   INTEGER,                    -- 1..5
    notes         TEXT NOT NULL DEFAULT '',
    -- Inhalt
    text          TEXT NOT NULL DEFAULT '',   -- lesbarer Text bzw. Transkript
    transcript_origin TEXT,                   -- z. B. "Untertitel (de)" oder "Whisper small"
    content_hash  TEXT,                       -- SHA-256 des Originals
    snapshot_path TEXT,                       -- Original-HTML / Originaldatei
    media_path    TEXT,                       -- abspielbare Audio-/Videodatei
    mime_type     TEXT,
    duration      REAL,
    -- Verarbeitung
    -- Beweissicherung / Überwachung
    watch_hours   INTEGER,                    -- Prüfintervall in Stunden, NULL = aus
    next_check_at TEXT,
    last_check_at TEXT,
    watch_status  TEXT,                       -- unverändert | geändert | nicht erreichbar | gelöscht
    watch_alert   INTEGER NOT NULL DEFAULT 0, -- ungesehene Änderung
    last_change_at TEXT,
    archive_url   TEXT,                       -- Sicherung bei archive.org
    state         TEXT NOT NULL DEFAULT 'bereit', -- wartet | läuft | bereit | fehler
    error         TEXT,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_sources_project ON sources(project_id);

CREATE TABLE IF NOT EXISTS transcript_segments (
    id        INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    idx       INTEGER NOT NULL,
    start     REAL NOT NULL,
    end       REAL NOT NULL,
    speaker   TEXT,
    text      TEXT NOT NULL,
    char_offset INTEGER NOT NULL             -- Position im sources.text
);
CREATE INDEX IF NOT EXISTS ix_segments_source ON transcript_segments(source_id, idx);

-- Markierte Textstellen (Offsets beziehen sich auf sources.text)
CREATE TABLE IF NOT EXISTS highlights (
    id           INTEGER PRIMARY KEY,
    source_id    INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    start_offset INTEGER NOT NULL,
    end_offset   INTEGER NOT NULL,
    quote        TEXT NOT NULL,
    note         TEXT NOT NULL DEFAULT '',
    color        TEXT NOT NULL DEFAULT 'gelb',
    media_time   REAL,                       -- Zeitpunkt im Audio/Video
    event_date   TEXT,                       -- optional: eigenes Datum für den Zeitstrahl
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_highlights_source ON highlights(source_id);

CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS source_tags (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    tag_id    INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (source_id, tag_id)
);
CREATE TABLE IF NOT EXISTS highlight_tags (
    highlight_id INTEGER NOT NULL REFERENCES highlights(id) ON DELETE CASCADE,
    tag_id       INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (highlight_id, tag_id)
);

-- Hintergrundaufgaben (Abruf, Download, Transkription)
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER REFERENCES sources(id) ON DELETE CASCADE,
    type        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued', -- queued | running | done | failed | cancelled
    error       TEXT,
    options     TEXT NOT NULL DEFAULT '{}',   -- JSON, z. B. {"whisper_model": "base"}
    progress    REAL,                         -- 0..1
    eta         REAL,                         -- Restzeit in Sekunden
    note        TEXT,                         -- aktueller Arbeitsschritt
    cancel      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status, id);

-- Volltextindex über Quellen, Transkript-Segmente und Markierungen
CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(
    title, body,
    kind UNINDEXED,        -- source | segment | highlight
    ref_id UNINDEXED,
    source_id UNINDEXED,
    project_id UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 2'
);

-- Jede Sicherung einer Quelle ist eine Fassung (Erstsicherung, Änderung, manuell)
CREATE TABLE IF NOT EXISTS versions (
    id            INTEGER PRIMARY KEY,
    source_id     INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    n             INTEGER NOT NULL,           -- laufende Nummer je Quelle
    reason        TEXT NOT NULL,              -- erstsicherung | änderung | manuell | gelöscht
    fetched_at    TEXT NOT NULL,
    http_status   INTEGER,
    final_url     TEXT,
    title         TEXT,
    text          TEXT,
    text_hash     TEXT,
    note          TEXT,                       -- z. B. Fehler beim Screenshot
    manifest_path TEXT,
    manifest_sha256 TEXT,
    tsa_url       TEXT,                       -- Zeitstempeldienst (RFC 3161)
    tsa_time      TEXT,                       -- vom Dienst bestätigter Zeitpunkt (UTC)
    tsa_token_path TEXT,
    tsa_error     TEXT,
    UNIQUE (source_id, n)
);

-- Gesicherte Dateien mit Prüfsumme
CREATE TABLE IF NOT EXISTS artifacts (
    id         INTEGER PRIMARY KEY,
    source_id  INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    version_id INTEGER REFERENCES versions(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,                 -- html | rendered | screenshot | pdf | media | original
    path       TEXT NOT NULL,                 -- relativ zu FILES_DIR
    sha256     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    mime       TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_artifacts_version ON artifacts(version_id);

-- Beobachtete Social-Media-Accounts (Stories, Highlights, Beiträge)
CREATE TABLE IF NOT EXISTS watched_accounts (
    id            INTEGER PRIMARY KEY,
    project_id    INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    platform      TEXT NOT NULL,              -- instagram | tiktok
    handle        TEXT NOT NULL,
    stories       INTEGER NOT NULL DEFAULT 1,
    highlights    INTEGER NOT NULL DEFAULT 0,
    posts         INTEGER NOT NULL DEFAULT 0,
    transcribe    INTEGER NOT NULL DEFAULT 1,
    interval_hours REAL NOT NULL DEFAULT 3,
    active        INTEGER NOT NULL DEFAULT 1,
    next_check_at TEXT,
    last_check_at TEXT,
    last_status   TEXT,
    last_error    TEXT,
    item_count    INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (project_id, platform, handle)
);

-- Scans und Handschriften: Seiten, erkannte Zeilen, markierte Bildausschnitte
CREATE TABLE IF NOT EXISTS scan_pages (
    id         INTEGER PRIMARY KEY,
    source_id  INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    n          INTEGER NOT NULL,              -- Reihenfolge, ab 1
    label      TEXT NOT NULL DEFAULT '',      -- z. B. "S. 337" oder "fol. 12r"
    path       TEXT NOT NULL,                 -- Anzeigebild, relativ zu FILES_DIR
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    sha256     TEXT,
    origin     TEXT,                          -- Datei, PDF-Seite oder IIIF-Adresse
    engine     TEXT,                          -- womit die Zeilen zuletzt erkannt wurden
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_scan_pages_source ON scan_pages(source_id, n);

CREATE TABLE IF NOT EXISTS scan_lines (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    page_id     INTEGER NOT NULL REFERENCES scan_pages(id) ON DELETE CASCADE,
    idx         INTEGER NOT NULL,             -- Reihenfolge auf der Seite
    x INTEGER NOT NULL, y INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL,
    baseline    TEXT,                         -- JSON [[x,y], …]
    polygon     TEXT,                         -- JSON [[x,y], …] Umriss der Zeile
    text        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'maschinell', -- maschinell | geprüft
    uncertain   INTEGER NOT NULL DEFAULT 0,   -- Lesung unsicher
    origin      TEXT,                         -- z. B. "Tesseract (eng)" oder "von Hand"
    confidence  REAL,                         -- 0..1, falls die Erkennung eine liefert
    translation TEXT,
    char_offset INTEGER                       -- Position im sources.text (NULL = leer)
);
CREATE INDEX IF NOT EXISTS ix_scan_lines_page ON scan_lines(page_id, idx);
CREATE INDEX IF NOT EXISTS ix_scan_lines_source ON scan_lines(source_id, char_offset);

CREATE TABLE IF NOT EXISTS scan_regions (
    id         INTEGER PRIMARY KEY,
    source_id  INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    page_id    INTEGER NOT NULL REFERENCES scan_pages(id) ON DELETE CASCADE,
    x INTEGER NOT NULL, y INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_scan_regions_source ON scan_regions(source_id);

-- Thesen: Befunde, Hypothesen und offene Fragen einer Recherche, zu Ketten verbunden
CREATE TABLE IF NOT EXISTS theses (
    id         INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL DEFAULT 'hypothese', -- befund | hypothese | frage
    title      TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'offen',     -- belegt | gestützt | offen | fraglich | widerlegt
    date       TEXT,                              -- worauf sich die Aussage zeitlich bezieht
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_theses_project ON theses(project_id);

-- „A führt zu B“ (zeitlich oder ursächlich) – daraus entsteht die Kette
CREATE TABLE IF NOT EXISTS thesis_links (
    id       INTEGER PRIMARY KEY,
    from_id  INTEGER NOT NULL REFERENCES theses(id) ON DELETE CASCADE,
    to_id    INTEGER NOT NULL REFERENCES theses(id) ON DELETE CASCADE,
    note     TEXT NOT NULL DEFAULT '',
    UNIQUE (from_id, to_id)
);

-- Belege: Markierung, Bildausschnitt oder ganze Quelle – dafür oder dagegen
CREATE TABLE IF NOT EXISTS thesis_evidence (
    id           INTEGER PRIMARY KEY,
    thesis_id    INTEGER NOT NULL REFERENCES theses(id) ON DELETE CASCADE,
    stance       TEXT NOT NULL DEFAULT 'dafür',   -- dafür | dagegen | kontext
    highlight_id INTEGER REFERENCES highlights(id) ON DELETE CASCADE,
    region_id    INTEGER REFERENCES scan_regions(id) ON DELETE CASCADE,
    source_id    INTEGER REFERENCES sources(id) ON DELETE CASCADE,
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE INDEX IF NOT EXISTS ix_thesis_evidence ON thesis_evidence(thesis_id);

-- Prüfschritte: Was würde die Hypothese bestätigen oder widerlegen?
CREATE TABLE IF NOT EXISTS thesis_checks (
    id        INTEGER PRIMARY KEY,
    thesis_id INTEGER NOT NULL REFERENCES theses(id) ON DELETE CASCADE,
    text      TEXT NOT NULL,
    done      INTEGER NOT NULL DEFAULT 0,
    result    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


# Spalten, die nach Version 1 hinzugekommen sind (für bestehende Datenbanken)
MIGRATIONS = [
    ("sources", "transcript_origin", "TEXT"),
    ("jobs", "options", "TEXT NOT NULL DEFAULT '{}'"),
    ("jobs", "progress", "REAL"),
    ("jobs", "eta", "REAL"),
    ("jobs", "note", "TEXT"),
    ("jobs", "cancel", "INTEGER NOT NULL DEFAULT 0"),
    ("sources", "watch_hours", "INTEGER"),
    ("sources", "next_check_at", "TEXT"),
    ("sources", "last_check_at", "TEXT"),
    ("sources", "watch_status", "TEXT"),
    ("sources", "watch_alert", "INTEGER NOT NULL DEFAULT 0"),
    ("sources", "last_change_at", "TEXT"),
    ("sources", "archive_url", "TEXT"),
    ("sources", "external_id", "TEXT"),          # z. B. instagram:3412…:1
    ("sources", "account_id", "INTEGER"),
    ("sources", "scan_mode", "TEXT"),            # handschrift | druck | ohne
    ("scan_lines", "translation_origin", "TEXT"), # z. B. "KI (gpt-4o-mini)" oder "von Hand"
]

# Indizes auf nachträglich hinzugefügten Spalten
POST_MIGRATION_SQL = [
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_sources_external ON sources(project_id, external_id) "
    "WHERE external_id IS NOT NULL",
]


def migrate(conn: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    for sql in POST_MIGRATION_SQL:
        conn.execute(sql)


def init() -> None:
    with connection() as conn:
        conn.executescript(SCHEMA)
        migrate(conn)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))
