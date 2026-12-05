"""Thesen: Befunde, Hypothesen und offene Fragen einer Recherche.

Aussagen werden mit „führt zu“ zu einer Kette verbunden (zeitlich oder
ursächlich: Siebold sammelt in Japan → Käfer kommen nach Leiden → … → Hope
besitzt das Tier → Newman beschreibt es). Man kann die Kette von beiden Seiten
aufbauen – von der Herkunft und vom Ergebnis her. Solange die Teile nicht
verbunden sind, zeigt die Darstellung die Lücke; Hypothesen schließen sie,
konkurrierende Hypothesen stehen nebeneinander. Jede Aussage sammelt Belege
dafür und dagegen (Markierungen, Bildausschnitte, Quellen) und Prüfschritte
(„Was würde das bestätigen?“).
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

from .util import normalize_date, now_iso

KINDS = {"befund": "Befund", "hypothese": "Hypothese", "frage": "Offene Frage"}
KIND_HINTS = {
    "befund": "durch Quellen belegt",
    "hypothese": "Annahme, die zu prüfen ist",
    "frage": "Lücke, für die es noch keine Annahme gibt",
}
STATUSES = {
    "belegt": "belegt",
    "gestützt": "gut gestützt",
    "offen": "offen",
    "fraglich": "fraglich",
    "widerlegt": "widerlegt",
}
DEFAULT_STATUS = {"befund": "belegt", "hypothese": "offen", "frage": "offen"}
STANCES = {"dafür": "spricht dafür", "dagegen": "spricht dagegen", "kontext": "Kontext"}


# ---------------------------------------------------------------- Aussagen

def _date(value: str | None) -> str | None:
    """Datum für die Reihenfolge; Zeiträume wie „1830–42“ oder „um 1835“ zählen ab dem ersten Jahr."""
    import re

    if not value or not str(value).strip():
        return None
    try:
        return normalize_date(value)
    except ValueError:
        m = re.search(r"\b(1\d{3}|20\d{2})\b", str(value))
        if m:
            return m.group(1)
        raise ValueError(f"Datum nicht verstanden: {value!r} (z. B. 1838, 05.1838 oder 7.5.1838)")


def _clean(kind: str | None = None, status: str | None = None) -> None:
    if kind is not None and kind not in KINDS:
        raise ValueError("Unbekannte Art")
    if status is not None and status not in STATUSES:
        raise ValueError("Unbekannter Status")


def create(conn: sqlite3.Connection, project_id: int, kind: str, title: str, body: str = "",
           status: str = "", date: str = "", after: list[int] | None = None,
           before: list[int] | None = None) -> int:
    title = " ".join((title or "").split())
    if not title:
        raise ValueError("Bitte die Aussage in einem Satz formulieren")
    status = status or DEFAULT_STATUS.get(kind, "offen")
    _clean(kind, status)
    tid = conn.execute(
        "INSERT INTO theses(project_id, kind, title, body, status, date) VALUES (?, ?, ?, ?, ?, ?)",
        (project_id, kind, title, (body or "").strip(), status, _date(date)),
    ).lastrowid
    for a in after or []:
        link(conn, a, tid)
    for b in before or []:
        link(conn, tid, b)
    return tid


def get(conn: sqlite3.Connection, thesis_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM theses WHERE id = ?", (thesis_id,)).fetchone()


def update(conn: sqlite3.Connection, thesis_id: int, **fields: Any) -> None:
    data: dict[str, Any] = {}
    for k in ("kind", "title", "body", "status", "date"):
        if k not in fields or fields[k] is None:
            continue
        v = fields[k]
        if k == "title":
            v = " ".join(v.split())
            if not v:
                raise ValueError("Die Aussage darf nicht leer sein")
        elif k == "body":
            v = v.strip()
        elif k == "date":
            v = _date(v)
        data[k] = v
    _clean(data.get("kind"), data.get("status"))
    if data:
        data["updated_at"] = now_iso()
        conn.execute(f"UPDATE theses SET {', '.join(f'{k} = ?' for k in data)} WHERE id = ?",
                     (*data.values(), thesis_id))


def delete(conn: sqlite3.Connection, thesis_id: int) -> None:
    conn.execute("DELETE FROM theses WHERE id = ?", (thesis_id,))


def link(conn: sqlite3.Connection, from_id: int, to_id: int, note: str = "") -> None:
    if from_id == to_id:
        raise ValueError("Eine Aussage kann nicht auf sich selbst folgen")
    a, b = get(conn, from_id), get(conn, to_id)
    if a is None or b is None or a["project_id"] != b["project_id"]:
        raise ValueError("Aussage nicht gefunden")
    if _reaches(conn, to_id, from_id):
        raise ValueError("Das ergäbe einen Kreis in der Kette")
    conn.execute("INSERT OR IGNORE INTO thesis_links(from_id, to_id, note) VALUES (?, ?, ?)",
                 (from_id, to_id, note.strip()))


def _reaches(conn: sqlite3.Connection, start: int, goal: int) -> bool:
    seen, todo = set(), [start]
    while todo:
        n = todo.pop()
        if n == goal:
            return True
        if n in seen:
            continue
        seen.add(n)
        todo += [r["to_id"] for r in conn.execute("SELECT to_id FROM thesis_links WHERE from_id = ?", (n,))]
    return False


def unlink(conn: sqlite3.Connection, from_id: int, to_id: int) -> None:
    conn.execute("DELETE FROM thesis_links WHERE from_id = ? AND to_id = ?", (from_id, to_id))


# ---------------------------------------------------------------- Belege und Prüfschritte

def add_evidence(conn: sqlite3.Connection, thesis_id: int, stance: str = "dafür",
                 highlight_id: int | None = None, region_id: int | None = None,
                 source_id: int | None = None, note: str = "") -> int:
    t = get(conn, thesis_id)
    if t is None:
        raise ValueError("Aussage nicht gefunden")
    if stance not in STANCES:
        raise ValueError("Unbekannte Einordnung")
    if not (highlight_id or region_id or source_id or note.strip()):
        raise ValueError("Bitte eine Markierung, einen Ausschnitt, eine Quelle oder eine Notiz angeben")
    # Beleg muss aus derselben Recherche stammen
    for sql, ref in (
        ("SELECT s.project_id FROM highlights h JOIN sources s ON s.id = h.source_id WHERE h.id = ?", highlight_id),
        ("SELECT s.project_id FROM scan_regions r JOIN sources s ON s.id = r.source_id WHERE r.id = ?", region_id),
        ("SELECT project_id FROM sources WHERE id = ?", source_id),
    ):
        if ref:
            row = conn.execute(sql, (ref,)).fetchone()
            if row is None or row[0] != t["project_id"]:
                raise ValueError("Beleg nicht gefunden")
    return conn.execute(
        """INSERT INTO thesis_evidence(thesis_id, stance, highlight_id, region_id, source_id, note)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (thesis_id, stance, highlight_id or None, region_id or None, source_id or None, note.strip()),
    ).lastrowid


def update_evidence(conn: sqlite3.Connection, evidence_id: int, stance: str | None = None,
                    note: str | None = None) -> None:
    if stance is not None:
        if stance not in STANCES:
            raise ValueError("Unbekannte Einordnung")
        conn.execute("UPDATE thesis_evidence SET stance = ? WHERE id = ?", (stance, evidence_id))
    if note is not None:
        conn.execute("UPDATE thesis_evidence SET note = ? WHERE id = ?", (note.strip(), evidence_id))


def delete_evidence(conn: sqlite3.Connection, evidence_id: int) -> None:
    conn.execute("DELETE FROM thesis_evidence WHERE id = ?", (evidence_id,))


def add_check(conn: sqlite3.Connection, thesis_id: int, text: str) -> int:
    text = " ".join((text or "").split())
    if not text:
        raise ValueError("Prüfschritt fehlt")
    if get(conn, thesis_id) is None:
        raise ValueError("Aussage nicht gefunden")
    return conn.execute("INSERT INTO thesis_checks(thesis_id, text) VALUES (?, ?)", (thesis_id, text)).lastrowid


def update_check(conn: sqlite3.Connection, check_id: int, done: bool | None = None,
                 result: str | None = None, text: str | None = None) -> None:
    if done is not None:
        conn.execute("UPDATE thesis_checks SET done = ? WHERE id = ?", (1 if done else 0, check_id))
    if result is not None:
        conn.execute("UPDATE thesis_checks SET result = ? WHERE id = ?", (result.strip(), check_id))
    if text is not None and text.strip():
        conn.execute("UPDATE thesis_checks SET text = ? WHERE id = ?", (" ".join(text.split()), check_id))


def delete_check(conn: sqlite3.Connection, check_id: int) -> None:
    conn.execute("DELETE FROM thesis_checks WHERE id = ?", (check_id,))


def project_of(conn: sqlite3.Connection, table: str, row_id: int) -> int | None:
    """Projekt eines Belegs / Prüfschritts (für Rücksprung-Links)."""
    if table not in ("thesis_evidence", "thesis_checks"):
        raise ValueError(table)
    row = conn.execute(f"SELECT t.project_id, t.id FROM {table} x JOIN theses t ON t.id = x.thesis_id "
                       f"WHERE x.id = ?", (row_id,)).fetchone()
    return (row["project_id"], row["id"]) if row else None


# ---------------------------------------------------------------- Lesen

def load(conn: sqlite3.Connection, project_id: int) -> dict[str, Any]:
    """Alle Aussagen einer Recherche mit Verknüpfungen, Belegen und Prüfschritten."""
    from . import scan

    items = {r["id"]: dict(r) for r in conn.execute(
        "SELECT * FROM theses WHERE project_id = ? ORDER BY COALESCE(date, '9999'), id", (project_id,))}
    for t in items.values():
        t.update(before=[], after=[], evidence=[], checks=[], alternatives=[])
    links = [dict(r) for r in conn.execute(
        """SELECT l.* FROM thesis_links l JOIN theses t ON t.id = l.from_id WHERE t.project_id = ?""",
        (project_id,))]
    for ln in links:
        if ln["from_id"] in items and ln["to_id"] in items:
            items[ln["from_id"]]["after"].append(ln["to_id"])
            items[ln["to_id"]]["before"].append(ln["from_id"])
    if items:
        marks = ",".join("?" * len(items))
        for e in conn.execute(
            f"""SELECT e.*, h.quote, h.color, h.start_offset, h.source_id AS h_source,
                       r.label AS r_label, r.page_id AS r_page, r.x, r.y, r.w, r.h,
                       p.path AS r_path, p.width AS page_w, p.height AS page_h, r.source_id AS r_source,
                       COALESCE(hs.title, rs.title, s.title) AS source_title,
                       COALESCE(hs.kind, rs.kind, s.kind) AS source_kind,
                       COALESCE(h.source_id, r.source_id, e.source_id) AS any_source
                FROM thesis_evidence e
                LEFT JOIN highlights h ON h.id = e.highlight_id
                LEFT JOIN sources hs ON hs.id = h.source_id
                LEFT JOIN scan_regions r ON r.id = e.region_id
                LEFT JOIN scan_pages p ON p.id = r.page_id
                LEFT JOIN sources rs ON rs.id = r.source_id
                LEFT JOIN sources s ON s.id = e.source_id
                WHERE e.thesis_id IN ({marks}) ORDER BY e.stance, e.id""", list(items)):
            e = dict(e)
            if e["highlight_id"] and e["source_kind"] == "scan":
                e["cite"] = scan.cite(scan.locate(conn, e["h_source"], e["start_offset"]))
            items[e["thesis_id"]]["evidence"].append(e)
        for c in conn.execute(f"SELECT * FROM thesis_checks WHERE thesis_id IN ({marks}) ORDER BY done, id",
                              list(items)):
            items[c["thesis_id"]]["checks"].append(dict(c))
    for t in items.values():
        t["pro"] = sum(e["stance"] == "dafür" for e in t["evidence"])
        t["contra"] = sum(e["stance"] == "dagegen" for e in t["evidence"])
        t["open_checks"] = sum(not c["done"] for c in t["checks"])
    # Konkurrierende Hypothesen: gleiche Vorgänger oder Nachfolger
    hyps = [t for t in items.values() if t["kind"] in ("hypothese", "frage")]
    for t in hyps:
        for o in hyps:
            if o is t:
                continue
            shared_before = set(t["before"]) & set(o["before"])
            shared_after = set(t["after"]) & set(o["after"])
            if (shared_before and shared_after) or (shared_before and not t["after"] and not o["after"]) \
                    or (shared_after and not t["before"] and not o["before"]):
                t["alternatives"].append(o["id"])
    return {"items": items, "links": links}


def for_highlights(conn: sqlite3.Connection, highlight_ids: list[int]) -> dict[int, list[dict]]:
    """Zu welchen Aussagen ist eine Markierung Beleg? (für die Seitenleiste einer Quelle)"""
    if not highlight_ids:
        return {}
    out: dict[int, list[dict]] = defaultdict(list)
    for r in conn.execute(
        f"""SELECT e.highlight_id, e.stance, t.id, t.title, t.kind, t.project_id FROM thesis_evidence e
            JOIN theses t ON t.id = e.thesis_id
            WHERE e.highlight_id IN ({','.join('?' * len(highlight_ids))})""", highlight_ids):
        out[r["highlight_id"]].append(dict(r))
    return out


def choices(conn: sqlite3.Connection, project_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT id, kind, title FROM theses WHERE project_id = ? ORDER BY COALESCE(date, '9999'), id",
                        (project_id,)).fetchall()


# ---------------------------------------------------------------- Darstellung als Kette

NODE_W, NODE_H, COL_GAP, ROW_GAP, BAND_GAP, MAX_COLS = 210, 92, 64, 16, 44, 9


def layout(items: dict[int, dict]) -> dict[str, Any]:
    """Kettendarstellung: Teile (zusammenhängende Gruppen) von links nach rechts.

    In jedem Teil stehen Aussagen in Spalten nach ihrer Stellung in der Kette
    (längster Weg vom Anfang). Getrennte Teile = Lücken, sie bekommen ein „?“.
    """
    if not items:
        return {"nodes": [], "edges": [], "gaps": [], "width": 0, "height": 0, "parts": 0, "questions": []}
    # Teile finden (ungerichtet zusammenhängend)
    comp: dict[int, int] = {}
    parts: list[list[int]] = []
    for start in items:
        if start in comp:
            continue
        stack, members = [start], []
        comp[start] = len(parts)
        while stack:
            n = stack.pop()
            members.append(n)
            for m in items[n]["before"] + items[n]["after"]:
                if m not in comp:
                    comp[m] = len(parts)
                    stack.append(m)
        parts.append(members)

    def sort_key(part):
        dates = [items[n]["date"] for n in part if items[n]["date"]]
        return (min(dates) if dates else "9999", min(part))

    # Einzelne offene Fragen ohne Verknüpfung gehören (noch) nicht in die Kette
    loose_questions = [p[0] for p in parts if len(p) == 1 and items[p[0]]["kind"] == "frage"]
    parts = sorted((p for p in parts if p[0] not in loose_questions), key=sort_key)

    placed: dict[int, dict] = {}
    gaps = []
    x0 = y0 = 0
    row_h = 0
    width = 0
    prev_part_end = None
    prev_part: list[int] | None = None
    for part in parts:
        layer = _layers(part, items)
        ncols = max(layer.values()) + 1
        cols: dict[int, list[int]] = defaultdict(list)
        for n in sorted(part, key=lambda n: (items[n]["date"] or "9999", n)):
            cols[layer[n]].append(n)
        # Reihenfolge in der Spalte nach Lage der Vorgänger (weniger Kreuzungen)
        for c in range(1, ncols):
            def bary(n):
                ys = [placed_y[p] for p in items[n]["before"] if p in placed_y]
                return sum(ys) / len(ys) if ys else 1e9
            placed_y = {n: i for cc in range(c) for i, n in enumerate(cols[cc])}
            cols[c].sort(key=bary)
        rows = max(len(v) for v in cols.values())
        part_w = ncols * NODE_W + (ncols - 1) * COL_GAP
        part_h = rows * NODE_H + (rows - 1) * ROW_GAP
        if x0 and (x0 + part_w) > MAX_COLS * (NODE_W + COL_GAP):  # neue Zeile
            x0, y0 = 2 * COL_GAP, y0 + row_h + BAND_GAP  # links Platz für das „?“
            row_h = 0
            prev_part_end = None
        for c, members in cols.items():
            off = (part_h - (len(members) * NODE_H + (len(members) - 1) * ROW_GAP)) / 2
            for i, n in enumerate(members):
                placed[n] = {"id": n, "x": x0 + c * (NODE_W + COL_GAP),
                             "y": y0 + off + i * (NODE_H + ROW_GAP), "part": comp[n]}
        if prev_part is not None:
            # Lücke zwischen dem Ende des vorigen Teils und dem Anfang dieses Teils
            ends = [n for n in prev_part if not items[n]["after"]]
            starts = [n for n in part if not items[n]["before"]]
            gaps.append({"x": x0 - 2 * COL_GAP, "y": y0, "h": max(part_h, NODE_H), "w": 2 * COL_GAP,
                         "after": max(ends, key=lambda n: placed[n]["x"]) if ends else None,
                         "before": min(starts, key=lambda n: placed[n]["x"]) if starts else None,
                         "newline": prev_part_end is None})
        prev_part_end = x0 + part_w
        prev_part = part
        x0 += part_w + COL_GAP * 2
        row_h = max(row_h, part_h)
        width = max(width, prev_part_end)
    height = y0 + row_h
    edges = []
    for n, t in items.items():
        for m in t["after"]:
            a, b = placed[n], placed[m]
            x1, y1 = a["x"] + NODE_W, a["y"] + NODE_H / 2
            x2, y2 = b["x"], b["y"] + NODE_H / 2
            dx = max(24, (x2 - x1) / 2)
            edges.append({"from": n, "to": m, "d": f"M{x1:.0f},{y1:.0f} C{x1 + dx:.0f},{y1:.0f} "
                                                   f"{x2 - dx:.0f},{y2:.0f} {x2:.0f},{y2:.0f}",
                          "hypo": items[n]["kind"] != "befund" or items[m]["kind"] != "befund",
                          "weak": items[n]["status"] == "widerlegt" or items[m]["status"] == "widerlegt"})
    nodes = [{**placed[n], **{k: items[n][k] for k in ("kind", "title", "status", "date", "pro", "contra",
                                                         "open_checks")}} for n in placed]
    return {"nodes": nodes, "edges": edges, "gaps": gaps, "width": width, "height": height,
            "parts": len(parts), "w": NODE_W, "h": NODE_H, "questions": loose_questions}


def _layers(part: list[int], items: dict[int, dict]) -> dict[int, int]:
    """Spalte = längster Weg von einem Anfang (Kahn; Kreise werden abgefangen)."""
    members = set(part)
    indeg = {n: len([p for p in items[n]["before"] if p in members]) for n in part}
    layer = {n: 0 for n in part}
    queue = [n for n in part if indeg[n] == 0]
    seen = set()
    while queue:
        n = queue.pop(0)
        seen.add(n)
        for m in items[n]["after"]:
            if m not in members:
                continue
            layer[m] = max(layer[m], layer[n] + 1)
            indeg[m] -= 1
            if indeg[m] == 0:
                queue.append(m)
    return layer


# ---------------------------------------------------------------- Dossier

def markdown(conn: sqlite3.Connection, project_id: int) -> list[str]:
    data = load(conn, project_id)
    items = data["items"]
    if not items:
        return []
    out = ["## Thesen und Indizienkette", ""]
    for t in items.values():
        head = f"### {KINDS[t['kind']]}: {t['title']}"
        out.append(head)
        meta = [f"Status: {STATUSES[t['status']]}"]
        if t["date"]:
            meta.append(f"betrifft {t['date']}")
        if t["before"]:
            meta.append("folgt auf: " + "; ".join(items[b]["title"] for b in t["before"]))
        if t["after"]:
            meta.append("führt zu: " + "; ".join(items[a]["title"] for a in t["after"]))
        if t["alternatives"]:
            meta.append("Alternativen: " + "; ".join(items[a]["title"] for a in t["alternatives"]))
        out.append("*" + " · ".join(meta) + "*")
        if t["body"]:
            out += ["", t["body"]]
        for e in t["evidence"]:
            what = e["quote"] or e["r_label"] or e["source_title"] or ""
            where = f" ({e['source_title']}{', ' + e['cite'] if e.get('cite') else ''})" if e["quote"] or e["r_label"] else ""
            line = f"- **{STANCES[e['stance']]}:** {what}{where}"
            if e["note"]:
                line += f" — {e['note']}"
            out.append(line)
        for c in t["checks"]:
            out.append(f"- [{'x' if c['done'] else ' '}] Prüfen: {c['text']}" + (f" → {c['result']}" if c["result"] else ""))
        out.append("")
    return out
