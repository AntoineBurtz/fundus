"""Scans und Handschriften: Import, Erkennung, Zeilen, Lesefassung, Suche, Ausschnitte."""
import io
import json
import shutil

import pytest
from PIL import Image, ImageDraw, ImageFont

from app import repo, scan, worker
from app.db import connection
from app.ingest import htr
from app.ingest import scan as scan_ingest
from app.util import fts_query, search_normalize

needs_tesseract = pytest.mark.skipif(not htr.tesseract_available(), reason="Tesseract fehlt")


def _font(size):
    for name in ("DejaVuSerif.ttf", "DejaVuSans.ttf", "LiberationSerif-Regular.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def printed_page(lines, size=(1400, 600), fmt="PNG") -> bytes:
    im = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(im)
    f = _font(44)
    for i, text in enumerate(lines):
        d.text((80, 80 + i * 90), text, fill="black", font=f)
    buf = io.BytesIO()
    im.save(buf, fmt)
    return buf.getvalue()


def _mk_project(client):
    r = client.post("/projects", data={"name": "Popillia"}, follow_redirects=False)
    return int(r.headers["location"].rsplit("/", 1)[-1])


def _source_id(r):
    assert r.status_code == 303, r.text
    return int(r.headers["location"].split("/s/")[1].split("?")[0])


FAKE_LINES = [
    {"polygon": [[40, 30], [380, 30], [380, 80], [40, 80]], "baseline": [[40, 72], [380, 72]], "text": ""},
    {"polygon": [[40, 100], [300, 100], [300, 150], [40, 150]], "baseline": [[40, 142], [300, 142]], "text": ""},
]


@pytest.fixture()
def fake_kraken(monkeypatch):
    def pages(images, model=None):
        for p in images:
            yield p, [dict(x) for x in FAKE_LINES]

    monkeypatch.setattr(htr, "kraken_available", lambda: True)
    monkeypatch.setattr(htr, "kraken_pages", pages)


def test_kraken_subprocess_protocol(tmp_path, monkeypatch):
    """Die Kommunikation mit dem Kraken-Prozess – mit einem Ersatzskript statt Kraken."""
    script = tmp_path / "fake_kraken.py"
    script.write_text(
        "import json, sys\n"
        "for p in sys.argv[1:]:\n"
        "    if p.endswith('kaputt.png'):\n"
        "        print(json.dumps({'image': p, 'error': 'OSError: unlesbar'}), flush=True)\n"
        "        continue\n"
        "    print('Lade Modell …')\n"
        "    print(json.dumps({'image': p, 'lines': [\n"
        "        {'polygon': [[300, 10], [400, 10], [400, 40], [300, 40]], 'baseline': None, 'text': 'rechts'},\n"
        "        {'polygon': [[10, 60], [100, 60], [100, 90], [10, 90]], 'baseline': None, 'text': 'links unten'},\n"
        "        {'polygon': [[10, 10], [100, 10], [100, 40], [10, 40]], 'baseline': None, 'text': 'links oben'}]}), flush=True)\n")
    monkeypatch.setattr(htr, "KRAKEN_SCRIPT", script)
    monkeypatch.setattr(htr, "kraken_python", lambda: __import__("sys").executable)
    out = list(htr.kraken_pages([tmp_path / "a.png", tmp_path / "b.png"]))
    assert [p.name for p, _ in out] == ["a.png", "b.png"]
    # Lesereihenfolge: linke Spalte von oben nach unten, dann rechts
    assert [ln["text"] for ln in out[0][1]] == ["links oben", "links unten", "rechts"]
    with pytest.raises(RuntimeError, match="unlesbar"):
        list(htr.kraken_pages([tmp_path / "kaputt.png"]))


# ------------------------------------------------------------ Einheiten

def test_parse_ranges():
    assert scan_ingest.parse_ranges("", 4) == [1, 2, 3, 4]
    assert scan_ingest.parse_ranges("3-5, 9, 4", 10) == [3, 4, 5, 9]
    assert scan_ingest.parse_ranges("8-12", 10) == [8, 9, 10]
    with pytest.raises(ValueError):
        scan_ingest.parse_ranges("drei", 10)


def test_tesseract_tsv_parsing():
    tsv = "\n".join([
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
        "4\t1\t1\t1\t1\t0\t10\t20\t300\t40\t-1\t",
        "5\t1\t1\t1\t1\t1\t10\t20\t120\t40\t96.5\tPopillia",
        "5\t1\t1\t1\t1\t2\t140\t20\t170\t40\t90.5\tjaponica",
        "4\t1\t1\t1\t2\t0\t10\t70\t200\t40\t-1\t",
        "5\t1\t1\t1\t2\t1\t10\t70\t200\t40\t-1\t ",
    ])
    lines = htr.parse_tesseract_tsv(tsv)
    assert len(lines) == 1  # leere Zeile fällt weg
    assert lines[0]["text"] == "Popillia japonica"
    assert lines[0]["box"] == (10, 20, 300, 40)
    assert lines[0]["confidence"] == pytest.approx(0.935)


def test_search_normalization():
    assert search_normalize("Cupreo-ænea, ſutura, ﬁnis") == "Cupreo-aenea, sutura, finis"
    assert '"aenea"*' in fts_query("ænea")


def test_iiif_v2_and_v3():
    v2 = {"@context": "http://iiif.io/api/presentation/2/context.json", "label": "Trans. Ent. Soc. 3",
          "sequences": [{"canvases": [
              {"label": "p. 43", "images": [{"resource": {"@id": "https://x/img/1.jpg",
                                                          "service": {"@id": "https://x/iiif/1"}}}]},
              {"label": "p. 44", "images": [{"resource": {"@id": "https://x/img/2.jpg"}}]}]}]}
    title, pages = scan_ingest.iiif_canvases(v2)
    assert title == "Trans. Ent. Soc. 3"
    assert pages == [{"label": "p. 43", "url": "https://x/iiif/1/full/full/0/default.jpg"},
                     {"label": "p. 44", "url": "https://x/img/2.jpg"}]
    v3 = {"label": {"en": ["Letters to Hope"]}, "items": [
        {"label": {"none": ["fol. 1r"]}, "items": [{"items": [{"body": {
            "id": "https://y/f1.jpg", "service": [{"id": "https://y/iiif/f1", "type": "ImageService3"}]}}]}]}]}
    title, pages = scan_ingest.iiif_canvases(v3)
    assert title == "Letters to Hope"
    assert pages == [{"label": "fol. 1r", "url": "https://y/iiif/f1/full/max/0/default.jpg"}]


def test_crop_style_math():
    c = scan.crop_style(1000, 500, 0, 0, 1000, 100)
    assert c["pos"].startswith("0.0000%") and c["size"] == "100.0000% auto"
    c = scan.crop_style(1000, 500, 500, 400, 500, 100)
    assert c["pos"] == "100.0000% 100.0000%"


# ------------------------------------------------------------ Ablauf

@needs_tesseract
def test_printed_scan_ocr_flow(client):
    pid = _mk_project(client)
    img = printed_page(["Popillia japonica Newman", "Inhabits Japan"])
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "druck", "langs": ["eng"], "title": "Trans 1841"},
                    files=[("files", ("seite.png", img, "image/png"))], follow_redirects=False)
    sid = _source_id(r)
    assert worker.drain() == 3  # import → seal → ocr
    with connection() as conn:
        s = repo.get_source(conn, sid)
        lines = scan.lines(conn, sid)
        versions = conn.execute("SELECT * FROM versions WHERE source_id = ?", (sid,)).fetchall()
    assert s["state"] == "bereit", s["error"]
    assert s["kind"] == "scan" and s["scan_mode"] == "druck"
    assert len(lines) == 2
    assert "japonica" in lines[0]["text"].lower() and "japan" in lines[1]["text"].lower()
    assert lines[0]["origin"].startswith("Tesseract") and lines[0]["confidence"] > 0.5
    assert lines[0]["y"] < lines[1]["y"]
    assert len(versions) == 1 and versions[0]["manifest_sha256"]
    assert "\n" in s["text"]
    page = client.get(f"/s/{sid}")
    assert page.status_code == 200 and "ln-text" in page.text and "/static/scan.js" in page.text


def test_handwriting_lines_edit_search_cite(client, fake_kraken):
    pid = _mk_project(client)
    img = printed_page(["x"], size=(420, 200), fmt="JPEG")
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "handschrift", "title": "Etiketten Type Col. 612"},
                    files=[("files", ("etiketten.jpg", img, "image/jpeg"))], follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    with connection() as conn:
        lines = scan.lines(conn, sid)
        s = repo.get_source(conn, sid)
    assert s["state"] == "bereit", s["error"]
    assert len(lines) == 2 and all(ln["text"] == "" for ln in lines)
    assert json.loads(lines[0]["baseline"])[0] == [40, 72]
    assert lines[0]["origin"] == "Kraken (Zeilen)"

    # Zeilen abtippen (ſ und æ wie im Original)
    a, b = lines[0]["id"], lines[1]["id"]
    res = client.patch(f"/api/scan/lines/{a}", json={"text": "2guttata  [Z?]"}).json()
    assert res["text"] == "2guttata [Z?]" and res["origin"] == "Kraken (Zeilen), korrigiert"
    client.patch(f"/api/scan/lines/{b}", json={"text": "Japonia cupreo-ænea", "uncertain": True,
                                                "status": "geprüft"})
    with connection() as conn:
        s = repo.get_source(conn, sid)
        st = scan.stats(conn, sid)
    assert s["text"] == "2guttata [Z?]\nJaponia cupreo-ænea"
    assert st == {"lines": 2, "checked": 1, "uncertain": 1, "empty": 0, "translated": 0, "pages": 1,
                  "unrecognized": 0}

    # Suche: findet die Zeile auch mit „ae“ und führt zur Stelle im Bild
    for q in ("aenea", "ænea", "Japonia"):
        html = client.get("/search", params={"q": q}).text
        assert f"/s/{sid}?line={b}" in html, q
        assert "S. 1, Z. 2" in html

    # Markierung in der Lesefassung trägt Seite + Zeile, auch im Dossier
    start = s["text"].index("Japonia")
    hid = client.post("/api/highlights", json={"source_id": sid, "start": start, "end": start + 7,
                                                "note": "Fundort"}).json()["id"]
    page = client.get(f"/s/{sid}", params={"view": "lesen"}).text
    assert "S. 1, Z. 2" in page and f'id="hl-{hid}"' in page
    md = client.get(f"/p/{pid}/export.md").text
    assert "> Japonia [S. 1, Z. 2]" in md

    # Seitenbezeichnung ändern → Zitat übernimmt sie
    with connection() as conn:
        pg = scan.pages(conn, sid)[0]
    client.post(f"/s/{sid}/scan/page/{pg['id']}", data={"label": "Type Col. 612"})
    assert "> Japonia [Type Col. 612, Z. 2]" in client.get(f"/p/{pid}/export.md").text

    # Exporte
    txt = client.get(f"/s/{sid}/transkription.txt").text
    assert "--- Type Col. 612 ---" in txt and "2  Japonia cupreo-ænea [?]" in txt
    xml = client.get(f"/s/{sid}/page.xml").text
    assert "<Unicode>Japonia cupreo-ænea</Unicode>" in xml and "<Baseline points=\"40,72 380,72\"/>" in xml

    # Zeile löschen → Text und Markierung passen sich an
    client.delete(f"/api/scan/lines/{a}")
    with connection() as conn:
        s = repo.get_source(conn, sid)
    assert s["text"] == "Japonia cupreo-ænea"
    assert "Japonia [Type Col. 612, Z. 1]" in client.get(f"/p/{pid}/export.md").text


def test_manual_lines_regions_and_compare(client):
    pid = _mk_project(client)
    img = printed_page(["x"], size=(600, 300))
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "ohne", "title": "Brief"},
                    files=[("files", ("a.png", img, "image/png")), ("files", ("b.png", img, "image/png"))],
                    follow_redirects=False)
    sid = _source_id(r)
    assert worker.drain() == 2  # import + seal, keine Erkennung
    with connection() as conn:
        pages = scan.pages(conn, sid)
    assert [p["n"] for p in pages] == [1, 2]
    p1, p2 = pages[0]["id"], pages[1]["id"]

    # Zeilen von Hand ziehen – unten zuerst, wird nach Lage einsortiert
    low = client.post("/api/scan/lines", json={"page_id": p1, "x": 10, "y": 200, "w": 300, "h": 40}).json()["id"]
    top = client.post("/api/scan/lines", json={"page_id": p1, "x": 10, "y": 20, "w": 300, "h": 40,
                                               "text": "Erste Zeile"}).json()["id"]
    client.post("/api/scan/lines", json={"page_id": p2, "x": 10, "y": 20, "w": 9000, "h": 40, "text": "Seite zwei"})
    assert client.post("/api/scan/lines", json={"page_id": p1, "x": 1, "y": 1, "w": 2, "h": 2}).status_code == 400
    client.patch(f"/api/scan/lines/{low}", json={"text": "Zweite Zeile"})
    with connection() as conn:
        s = repo.get_source(conn, sid)
        ls = scan.lines(conn, sid)
    assert [ln["id"] for ln in ls][:2] == [top, low]
    assert ls[2]["w"] == 600 - 10  # auf die Bildbreite begrenzt
    assert s["text"] == "Erste Zeile\nZweite Zeile\n\nSeite zwei"
    page = client.get(f"/s/{sid}", params={"view": "lesen"}).text
    assert page.count('class="pg-head"') == 2

    # Ausschnitte für den Schriftvergleich
    r1 = client.post("/api/scan/regions", json={"page_id": p1, "x": 5, "y": 5, "w": 100, "h": 50,
                                                "label": "Etikett 2"}).json()["id"]
    r2 = client.post("/api/scan/regions", json={"page_id": p2, "x": 5, "y": 5, "w": 80, "h": 30}).json()["id"]
    client.patch(f"/api/scan/regions/{r2}", json={"label": "Brief de Haan", "note": "gleiche Hand?"})
    cmp_page = client.get(f"/p/{pid}/vergleich", params=[("r", r2), ("r", r1)]).text
    assert cmp_page.index("Brief de Haan") < cmp_page.index("Etikett 2") and "gleiche Hand?" in cmp_page
    assert client.get(f"/p/{pid}/vergleich").status_code == 200

    # Seite entfernen → Nummern rücken nach, Text ohne Seite 2
    client.post(f"/s/{sid}/scan/page/{p1}", data={"delete": "1"})
    with connection() as conn:
        pages = scan.pages(conn, sid)
        s = repo.get_source(conn, sid)
        regs = scan.regions(conn, source_id=sid)
    assert [(p["id"], p["n"]) for p in pages] == [(p2, 1)]
    assert s["text"] == "Seite zwei" and [x["id"] for x in regs] == [r2]


def test_pdf_and_iiif_import(client, monkeypatch, tmp_path):
    pid = _mk_project(client)
    # PDF mit drei Seiten, nur Seite 2–3 übernehmen
    imgs = [Image.new("RGB", (300, 400), c) for c in ("white", "lightgrey", "beige")]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:], resolution=72)
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "ohne", "pages": "2-3"},
                    files=[("files", ("band.pdf", buf.getvalue(), "application/pdf"))], follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    with connection() as conn:
        pages = scan.pages(conn, sid)
        s = repo.get_source(conn, sid)
    assert s["state"] == "bereit", s["error"]
    assert len(pages) == 2 and pages[0]["origin"] == "band.pdf, Seite 2"
    assert pages[0]["width"] == pytest.approx(300 * 300 / 72, abs=2)  # 300 dpi

    # IIIF-Manifest (Netz wird durch lokale Dateien ersetzt)
    manifest = {"label": "Magazine of Natural History 1838", "sequences": [{"canvases": [
        {"label": f"p. {336 + i}", "images": [{"resource": {"@id": f"https://iiif.example/{i}.jpg"}}]}
        for i in range(3)]}]}
    page_img = printed_page(["P. Japonica"], size=(500, 200), fmt="JPEG")

    def fake_download(url, dest_dir, name):
        dest_dir.mkdir(parents=True, exist_ok=True)
        if url.endswith("manifest.json"):
            p = dest_dir / f"{name}.json"
            p.write_text(json.dumps(manifest))
        else:
            p = dest_dir / f"{name}.jpg"
            p.write_bytes(page_img)
        return p

    monkeypatch.setattr(scan_ingest, "_download", fake_download)
    r = client.post(f"/p/{pid}/sources/scan", data={"url": "https://iiif.example/item/manifest.json",
                                                    "pages": "2", "mode": "ohne"}, follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    with connection() as conn:
        s = repo.get_source(conn, sid)
        pages = scan.pages(conn, sid)
        arts = conn.execute("SELECT path FROM artifacts WHERE source_id = ?", (sid,)).fetchall()
    assert s["state"] == "bereit", s["error"]
    assert s["title"] == "Magazine of Natural History 1838"
    assert [(p["label"], p["origin"]) for p in pages] == [("p. 337", "https://iiif.example/1.jpg")]
    assert len(arts) == 2  # Manifest + Bild als Original gesichert

    # Seiten zu bestehender Quelle hinzufügen
    r = client.post(f"/s/{sid}/scan/pages", files=[("files", ("nachtrag.png", printed_page(["x"]), "image/png"))],
                    follow_redirects=False)
    assert r.status_code == 303
    worker.drain()
    with connection() as conn:
        assert [p["n"] for p in scan.pages(conn, sid)] == [1, 2]
        assert conn.execute("SELECT COUNT(*) FROM versions WHERE source_id = ?", (sid,)).fetchone()[0] == 2


def test_rejects_unsupported_upload(client):
    pid = _mk_project(client)
    r = client.post(f"/p/{pid}/sources/scan", files=[("files", ("notiz.txt", b"hallo", "text/plain"))],
                    follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    with connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0


def test_recognize_keeps_checked_pages(client, fake_kraken):
    pid = _mk_project(client)
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "handschrift"},
                    files=[("files", ("a.png", printed_page(["x"], size=(400, 200)), "image/png"))],
                    follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    with connection() as conn:
        first = scan.lines(conn, sid)[0]["id"]
    client.patch(f"/api/scan/lines/{first}", json={"text": "Japonica", "status": "geprüft"})
    client.post(f"/s/{sid}/scan/recognize", data={"mode": "handschrift"})
    worker.drain()
    with connection() as conn:
        assert scan.get_line(conn, first)["text"] == "Japonica"  # nicht überschrieben
    client.post(f"/s/{sid}/scan/recognize", data={"mode": "handschrift", "force": "1"})
    worker.drain()
    with connection() as conn:
        ls = scan.lines(conn, sid)
        assert len(ls) == 2 and all(ln["text"] == "" for ln in ls)
