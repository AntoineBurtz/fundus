"""Scans und Handschriften: Seiten, Zeilen, Bildausschnitte.

Eine Quelle der Art "scan" besteht aus Seitenbildern. Auf jeder Seite liegen
Zeilen mit Position im Bild (Rechteck, optional Grundlinie und Umriss) und
ihrem maschinenlesbaren Text. Aus den Zeilen wird sources.text gebaut – eine
Zeile pro Textzeile, eine Leerzeile zwischen Seiten. So funktionieren
Markierungen, Zeitstrahl, Dossier und Volltextsuche wie bei jeder anderen
Quelle; jede Textstelle lässt sich über char_offset auf Seite und Zeile im
Bild zurückführen.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

from . import repo

STATUSES = ("maschinell", "geprüft")
MODES = {
    "handschrift": "Handschrift",
    "druck": "Druck (OCR)",
    "ohne": "Ohne Erkennung – Zeilen selbst anlegen",
}
# Tesseract-Sprachen, die im Docker-Image installiert sind
LANGUAGES = {
    "eng": "Englisch",
    "deu": "Deutsch",
    "lat": "Latein",
    "fra": "Französisch",
    "nld": "Niederländisch",
    "ita": "Italienisch",
    "jpn": "Japanisch",
    "frk": "Deutsch (Fraktur)",
}


# ---------------------------------------------------------------- Seiten

def add_page(conn: sqlite3.Connection, source_id: int, path: str, width: int, height: int,
             sha256: str | None = None, origin: str | None = None, label: str = "") -> int:
    n = conn.execute(
        "SELECT COALESCE(MAX(n), 0) + 1 FROM scan_pages WHERE source_id = ?", (source_id,)
    ).fetchone()[0]
    return conn.execute(
        """INSERT INTO scan_pages(source_id, n, label, path, width, height, sha256, origin)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (source_id, n, label, path, width, height, sha256, origin),
    ).lastrowid


def pages(conn: sqlite3.Connection, source_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT p.*, (SELECT COUNT(*) FROM scan_lines l WHERE l.page_id = p.id) AS line_count,
                  (SELECT COUNT(*) FROM scan_lines l WHERE l.page_id = p.id AND l.status = 'geprüft')
                    AS checked_count
           FROM scan_pages p WHERE p.source_id = ? ORDER BY p.n""",
        (source_id,),
    ).fetchall()


def get_page(conn: sqlite3.Connection, page_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM scan_pages WHERE id = ?", (page_id,)).fetchone()


def update_page(conn: sqlite3.Connection, page_id: int, **fields: Any) -> None:
    data = {k: v for k, v in fields.items() if k in {"label", "engine"}}
    if data:
        conn.execute(f"UPDATE scan_pages SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?",
                     (*data.values(), page_id))


def delete_page(conn: sqlite3.Connection, page_id: int) -> None:
    p = get_page(conn, page_id)
    if p is None:
        return
    conn.execute("DELETE FROM scan_pages WHERE id = ?", (page_id,))
    # Nummern lückenlos halten
    for i, r in enumerate(conn.execute(
            "SELECT id FROM scan_pages WHERE source_id = ? ORDER BY n", (p["source_id"],)).fetchall(), 1):
        conn.execute("UPDATE scan_pages SET n = ? WHERE id = ?", (i, r["id"]))
    rebuild_text(conn, p["source_id"])


# ---------------------------------------------------------------- Zeilen

def _box(points: Iterable[Iterable[float]]) -> tuple[int, int, int, int]:
    pts = [(float(x), float(y)) for x, y in points]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, y0 = int(min(xs)), int(min(ys))
    return x0, y0, max(1, int(max(xs)) - x0), max(1, int(max(ys)) - y0)


def _clamp_box(page: sqlite3.Row, x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
    x0 = max(0, min(int(round(x)), page["width"] - 1))
    y0 = max(0, min(int(round(y)), page["height"] - 1))
    x1 = max(x0 + 1, min(int(round(x + w)), page["width"]))
    y1 = max(y0 + 1, min(int(round(y + h)), page["height"]))
    return x0, y0, x1 - x0, y1 - y0


def set_page_lines(conn: sqlite3.Connection, page_id: int, lines: list[dict[str, Any]],
                   engine: str, rebuild: bool = True) -> int:
    """Ersetzt alle Zeilen einer Seite durch neu erkannte.

    Jede Zeile: {"text", "box": (x, y, w, h)} oder {"polygon": [[x, y], …]},
    optional "baseline", "confidence".
    """
    page = get_page(conn, page_id)
    if page is None:
        raise ValueError("Seite nicht gefunden")
    conn.execute("DELETE FROM scan_lines WHERE page_id = ?", (page_id,))
    for i, ln in enumerate(lines):
        if ln.get("box"):
            x, y, w, h = ln["box"]
        else:
            x, y, w, h = _box(ln["polygon"])
        x, y, w, h = _clamp_box(page, x, y, w, h)
        conn.execute(
            """INSERT INTO scan_lines(source_id, page_id, idx, x, y, w, h, baseline, polygon, text,
                                      origin, confidence)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (page["source_id"], page_id, i, x, y, w, h,
             json.dumps(ln["baseline"]) if ln.get("baseline") else None,
             json.dumps(ln["polygon"]) if ln.get("polygon") else None,
             " ".join(str(ln.get("text") or "").split()), engine, ln.get("confidence")),
        )
    update_page(conn, page_id, engine=engine)
    if rebuild:
        rebuild_text(conn, page["source_id"])
    return len(lines)


def add_line(conn: sqlite3.Connection, page_id: int, x: float, y: float, w: float, h: float,
             text: str = "") -> int:
    """Zeile von Hand anlegen; wird nach ihrer Höhe auf der Seite einsortiert."""
    page = get_page(conn, page_id)
    if page is None:
        raise ValueError("Seite nicht gefunden")
    if w < 4 or h < 4:
        raise ValueError("Der Bereich ist zu klein")
    x, y, w, h = _clamp_box(page, x, y, w, h)
    lid = conn.execute(
        """INSERT INTO scan_lines(source_id, page_id, idx, x, y, w, h, text, origin)
           VALUES (?, ?, 0, ?, ?, ?, ?, ?, 'von Hand')""",
        (page["source_id"], page_id, x, y, w, h, " ".join(text.split())),
    ).lastrowid
    _resort(conn, page_id)
    rebuild_text(conn, page["source_id"])
    return lid


def _resort(conn: sqlite3.Connection, page_id: int) -> None:
    """Zeilen nach Lage ordnen: oben → unten, bei gleicher Höhe links → rechts."""
    rows = conn.execute("SELECT id, x, y, h FROM scan_lines WHERE page_id = ?", (page_id,)).fetchall()
    for i, r in enumerate(sorted(rows, key=lambda r: (r["y"] + r["h"] / 2, r["x"]))):
        conn.execute("UPDATE scan_lines SET idx = ? WHERE id = ?", (i, r["id"]))


def get_line(conn: sqlite3.Connection, line_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM scan_lines WHERE id = ?", (line_id,)).fetchone()


def update_line(conn: sqlite3.Connection, line_id: int, **fields: Any) -> sqlite3.Row:
    ln = get_line(conn, line_id)
    if ln is None:
        raise ValueError("Zeile nicht gefunden")
    data: dict[str, Any] = {}
    if "text" in fields and fields["text"] is not None:
        data["text"] = " ".join(str(fields["text"]).split())
    if "status" in fields and fields["status"] is not None:
        if fields["status"] not in STATUSES:
            raise ValueError("Unbekannter Status")
        data["status"] = fields["status"]
    if "uncertain" in fields and fields["uncertain"] is not None:
        data["uncertain"] = 1 if fields["uncertain"] else 0
    if "translation" in fields and fields["translation"] is not None:
        data["translation"] = " ".join(str(fields["translation"]).split()) or None
        if data["translation"] != ln["translation"]:
            data["translation_origin"] = fields.get("translation_origin") or (
                "von Hand" if data["translation"] else None)
    if not data:
        return ln
    if "text" in data and data["text"] != ln["text"] and ln["origin"] != "von Hand" \
            and not (ln["origin"] or "").endswith("korrigiert"):
        data["origin"] = f"{ln['origin'] or 'Erkennung'}, korrigiert"
    conn.execute(f"UPDATE scan_lines SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?",
                 (*data.values(), line_id))
    if "text" in data and data["text"] != ln["text"]:
        rebuild_text(conn, ln["source_id"])
    return get_line(conn, line_id)


def set_reading(conn: sqlite3.Connection, line_id: int, text: str, origin: str,
                confidence: float | None = None) -> None:
    """Neue maschinelle Lesung einer Zeile speichern (Text danach neu aufbauen!)."""
    conn.execute(
        """UPDATE scan_lines SET text = ?, origin = ?, confidence = ?, status = 'maschinell'
           WHERE id = ?""",
        (" ".join((text or "").split()), origin, confidence, line_id))


def set_translation(conn: sqlite3.Connection, line_id: int, translation: str | None, origin: str) -> None:
    conn.execute("UPDATE scan_lines SET translation = ?, translation_origin = ? WHERE id = ?",
                 ((" ".join(translation.split()) or None) if translation else None,
                  origin if translation else None, line_id))


BULK_ACTIONS = {
    "geprüft": ("status", "geprüft"),
    "maschinell": ("status", "maschinell"),
    "unsicher": ("uncertain", 1),
    "sicher": ("uncertain", 0),
}


def bulk(conn: sqlite3.Connection, source_id: int, line_ids: list[int], action: str) -> int:
    """Mehrere Zeilen auf einmal ändern: Status, unsicher, löschen, Übersetzung leeren."""
    ids = [r["id"] for r in conn.execute(
        f"SELECT id FROM scan_lines WHERE source_id = ? AND id IN ({','.join('?' * len(line_ids))})",
        (source_id, *line_ids))] if line_ids else []
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    if action in BULK_ACTIONS:
        col, val = BULK_ACTIONS[action]
        conn.execute(f"UPDATE scan_lines SET {col} = ? WHERE id IN ({marks})", (val, *ids))
    elif action == "übersetzung-löschen":
        conn.execute(f"UPDATE scan_lines SET translation = NULL, translation_origin = NULL "
                     f"WHERE id IN ({marks})", ids)
    elif action == "löschen":
        pages = {r["page_id"] for r in conn.execute(
            f"SELECT page_id FROM scan_lines WHERE id IN ({marks})", ids)}
        conn.execute(f"DELETE FROM scan_lines WHERE id IN ({marks})", ids)
        for pid in pages:
            _resort(conn, pid)
        rebuild_text(conn, source_id)
    else:
        raise ValueError("Unbekannte Aktion")
    return len(ids)


def select_lines(conn: sqlite3.Connection, source_id: int, line_ids: list[int] | None = None,
                 page_ids: list[int] | None = None) -> list[sqlite3.Row]:
    """Zeilen in Lesereihenfolge – alle, nach Zeilen-IDs oder nach Seiten."""
    rows = lines(conn, source_id)
    if line_ids:
        want = set(line_ids)
        rows = [r for r in rows if r["id"] in want]
    elif page_ids:
        want = set(page_ids)
        rows = [r for r in rows if r["page_id"] in want]
    return rows


def page_ids_for(conn: sqlite3.Connection, source_id: int, spec: str) -> list[int]:
    """„3-5, 9“ (Seitennummern in Fundus) → Seiten-IDs."""
    from .ingest.scan import parse_ranges

    all_pages = pages(conn, source_id)
    wanted = set(parse_ranges(spec, len(all_pages)))
    return [p["id"] for p in all_pages if p["n"] in wanted]


def delete_line(conn: sqlite3.Connection, line_id: int) -> None:
    ln = get_line(conn, line_id)
    if ln is None:
        return
    conn.execute("DELETE FROM scan_lines WHERE id = ?", (line_id,))
    _resort(conn, ln["page_id"])
    rebuild_text(conn, ln["source_id"])


def lines(conn: sqlite3.Connection, source_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT l.*, p.n AS page_n FROM scan_lines l JOIN scan_pages p ON p.id = l.page_id
           WHERE l.source_id = ? ORDER BY p.n, l.idx""",
        (source_id,),
    ).fetchall()


def lines_by_page(conn: sqlite3.Connection, source_id: int) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for ln in lines(conn, source_id):
        d = dict(ln)
        d["no"] = len(out.setdefault(ln["page_id"], [])) + 1
        out[ln["page_id"]].append(d)
    return out


def rebuild_text(conn: sqlite3.Connection, source_id: int) -> None:
    """sources.text aus den Zeilen neu aufbauen und Offsets merken."""
    parts: list[str] = []
    pos = 0
    last_page = None
    for ln in lines(conn, source_id):
        text = ln["text"]
        if not text:
            conn.execute("UPDATE scan_lines SET char_offset = NULL WHERE id = ?", (ln["id"],))
            continue
        if last_page is not None and ln["page_id"] != last_page:
            parts.append("")           # Leerzeile = Seitenwechsel
            pos += 1
        last_page = ln["page_id"]
        conn.execute("UPDATE scan_lines SET char_offset = ? WHERE id = ?", (pos, ln["id"]))
        parts.append(text)
        pos += len(text) + 1
    repo.update_source(conn, source_id, text="\n".join(parts))


def locate(conn: sqlite3.Connection, source_id: int, offset: int) -> dict | None:
    """Textposition → Seite und Zeile (für Zitate: „S. 2, Z. 5“)."""
    ln = conn.execute(
        """SELECT l.id, l.page_id, l.idx, p.n AS page_n, p.label AS page_label
           FROM scan_lines l JOIN scan_pages p ON p.id = l.page_id
           WHERE l.source_id = ? AND l.char_offset IS NOT NULL AND l.char_offset <= ?
           ORDER BY l.char_offset DESC LIMIT 1""",
        (source_id, offset),
    ).fetchone()
    if ln is None:
        return None
    no = conn.execute(
        "SELECT COUNT(*) FROM scan_lines WHERE page_id = ? AND idx <= ?", (ln["page_id"], ln["idx"])
    ).fetchone()[0]
    return {"line_id": ln["id"], "page_n": ln["page_n"], "page_label": ln["page_label"], "line_no": no}


def cite(loc: dict | None) -> str:
    if not loc:
        return ""
    page = loc["page_label"] or f"S. {loc['page_n']}"
    return f"{page}, Z. {loc['line_no']}"


def stats(conn: sqlite3.Connection, source_id: int) -> dict:
    r = conn.execute(
        """SELECT COUNT(*) AS lines,
                  SUM(status = 'geprüft') AS checked,
                  SUM(uncertain) AS uncertain,
                  SUM(text = '') AS empty,
                  SUM(translation IS NOT NULL AND translation != '') AS translated
           FROM scan_lines WHERE source_id = ?""",
        (source_id,),
    ).fetchone()
    out = {k: (r[k] or 0) for k in ("lines", "checked", "uncertain", "empty", "translated")}
    p = conn.execute(
        """SELECT COUNT(*) AS pages, SUM(engine IS NULL AND NOT EXISTS (
               SELECT 1 FROM scan_lines l WHERE l.page_id = p.id)) AS unrecognized
           FROM scan_pages p WHERE source_id = ?""", (source_id,)).fetchone()
    out["pages"], out["unrecognized"] = p["pages"] or 0, p["unrecognized"] or 0
    return out


# ---------------------------------------------------------------- Ausschnitte

def add_region(conn: sqlite3.Connection, page_id: int, x: float, y: float, w: float, h: float,
               label: str = "", note: str = "") -> int:
    page = get_page(conn, page_id)
    if page is None:
        raise ValueError("Seite nicht gefunden")
    if w < 4 or h < 4:
        raise ValueError("Der Bereich ist zu klein")
    x, y, w, h = _clamp_box(page, x, y, w, h)
    return conn.execute(
        """INSERT INTO scan_regions(source_id, page_id, x, y, w, h, label, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (page["source_id"], page_id, x, y, w, h, label.strip(), note.strip()),
    ).lastrowid


def update_region(conn: sqlite3.Connection, region_id: int, **fields: Any) -> None:
    data = {k: (v or "").strip() for k, v in fields.items() if k in {"label", "note"} and v is not None}
    if data:
        conn.execute(f"UPDATE scan_regions SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?",
                     (*data.values(), region_id))


def delete_region(conn: sqlite3.Connection, region_id: int) -> None:
    conn.execute("DELETE FROM scan_regions WHERE id = ?", (region_id,))


def regions(conn: sqlite3.Connection, source_id: int | None = None, project_id: int | None = None,
            ids: list[int] | None = None) -> list[sqlite3.Row]:
    where, args = [], []
    if source_id is not None:
        where.append("r.source_id = ?")
        args.append(source_id)
    if project_id is not None:
        where.append("s.project_id = ?")
        args.append(project_id)
    if ids is not None:
        if not ids:
            return []
        where.append(f"r.id IN ({','.join('?' * len(ids))})")
        args += ids
    return conn.execute(
        f"""SELECT r.*, p.path, p.width AS page_w, p.height AS page_h, p.n AS page_n,
                   p.label AS page_label, s.title AS source_title, s.project_id
            FROM scan_regions r JOIN scan_pages p ON p.id = r.page_id
            JOIN sources s ON s.id = r.source_id
            WHERE {' AND '.join(where) or '1'}
            ORDER BY s.title COLLATE NOCASE, p.n, r.y""",
        args,
    ).fetchall()


# ---------------------------------------------------------------- Darstellung

def crop_style(page_w: int, page_h: int, x: int, y: int, w: int, h: int, pad: float = 0.0) -> dict:
    """CSS-Werte, um einen Bildausschnitt als Hintergrund zu zeigen – ohne Bild zu beschneiden.

    background-position in Prozent: p = x / (Bildbreite − Ausschnittbreite).
    """
    if pad:
        dx, dy = int(h * pad), int(h * pad)
        x, y = max(0, x - dx), max(0, y - dy)
        w, h = min(page_w - x, w + 2 * dx), min(page_h - y, h + 2 * dy)
    px = 0 if page_w <= w else x / (page_w - w) * 100
    py = 0 if page_h <= h else y / (page_h - h) * 100
    return {
        "ratio": f"{w} / {h}",
        "size": f"{page_w / w * 100:.4f}% auto",
        "pos": f"{px:.4f}% {py:.4f}%",
        "w": w, "h": h,
    }


def page_xml(conn: sqlite3.Connection, source_id: int) -> str:
    """Export als PAGE-XML (eine Datei, alle Seiten) – lesbar für Transkribus/eScriptorium."""
    from xml.sax.saxutils import quoteattr, escape

    by_page = lines_by_page(conn, source_id)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<PcGts xmlns="http://schema.primaresearch.org/PAGE/gts/pagecontent/2019-07-15">',
           "  <Metadata><Creator>Fundus</Creator></Metadata>"]
    for p in pages(conn, source_id):
        out.append(f'  <Page imageFilename={quoteattr(p["path"].rsplit("/", 1)[-1])} '
                   f'imageWidth="{p["width"]}" imageHeight="{p["height"]}">')
        out.append(f'    <TextRegion id="r{p["id"]}">')
        for ln in by_page.get(p["id"], []):
            poly = json.loads(ln["polygon"]) if ln["polygon"] else [
                [ln["x"], ln["y"]], [ln["x"] + ln["w"], ln["y"]],
                [ln["x"] + ln["w"], ln["y"] + ln["h"]], [ln["x"], ln["y"] + ln["h"]]]
            pts = " ".join(f"{int(a)},{int(b)}" for a, b in poly)
            out.append(f'      <TextLine id="l{ln["id"]}"><Coords points="{pts}"/>')
            if ln["baseline"]:
                bl = " ".join(f"{int(a)},{int(b)}" for a, b in json.loads(ln["baseline"]))
                out.append(f'        <Baseline points="{bl}"/>')
            out.append(f"        <TextEquiv><Unicode>{escape(ln['text'])}</Unicode></TextEquiv>")
            out.append("      </TextLine>")
        out.append("    </TextRegion>")
        out.append("  </Page>")
    out.append("</PcGts>")
    return "\n".join(out) + "\n"


def plain_text(conn: sqlite3.Connection, source_id: int, numbered: bool = True,
               translation: bool = False) -> str:
    out: list[str] = []
    by_page = lines_by_page(conn, source_id)
    for p in pages(conn, source_id):
        lns = by_page.get(p["id"], [])
        if not lns:
            continue
        out.append(f"--- {p['label'] or 'Seite ' + str(p['n'])} ---")
        for ln in lns:
            mark = " [?]" if ln["uncertain"] else ""
            out.append((f"{ln['no']:>3}  " if numbered else "") + ln["text"] + mark)
            if translation and ln["translation"]:
                out.append(("     " if numbered else "") + "→ " + ln["translation"])
        out.append("")
    return "\n".join(out)


def join_lines(texts: list[str]) -> str:
    """Zeilen zu Fließtext verbinden; Trennstriche am Zeilenende werden aufgelöst."""
    out = ""
    for t in texts:
        t = t.strip()
        if not t:
            continue
        if out.endswith("-") and len(out) > 1 and out[-2].isalpha() and t[:1].islower():
            out = out[:-1] + t
        else:
            out = f"{out} {t}" if out else t
    return out


def translation_pages(conn: sqlite3.Connection, source_id: int) -> list[dict]:
    """Übersetzung als Fließtext je Seite (für die Lesefassung „Übersetzung“)."""
    by_page = lines_by_page(conn, source_id)
    out = []
    for p in pages(conn, source_id):
        lns = by_page.get(p["id"], [])
        done = [ln for ln in lns if ln["translation"]]
        if not done:
            continue
        out.append({"page": p, "text": join_lines([ln["translation"] for ln in lns if ln["translation"]]),
                    "original": join_lines([ln["text"] for ln in lns]),
                    "missing": len([ln for ln in lns if ln["text"] and not ln["translation"]]),
                    "origins": sorted({ln["translation_origin"] for ln in done if ln["translation_origin"]})})
    return out
