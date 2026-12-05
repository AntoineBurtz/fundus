"""Seitenauswahl, Mehrfachauswahl von Zeilen, KI (Übersetzen/Lesen) und Thesen."""
import io
import json

import httpx
import pytest
from PIL import Image

from app import ai, repo, scan, theses, worker
from app.db import connection
from tests.test_scan import _mk_project, _source_id, fake_kraken, needs_tesseract, printed_page  # noqa: F401


def _pdf(n=4, size=(300, 400)) -> bytes:
    imgs = [Image.new("RGB", size, "white") for _ in range(n)]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:], resolution=72)
    return buf.getvalue()


def _handwriting_source(client, pid, pages=1):
    files = [("files", (f"s{i}.png", printed_page(["x"], size=(420, 200)), "image/png")) for i in range(pages)]
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "handschrift", "title": "Newman 1841"},
                    files=files, follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    return sid


# ------------------------------------------------------------ Große PDFs: nur ausgewählte Seiten

def test_large_pdf_recognize_only_selected_pages(client, fake_kraken):
    pid = _mk_project(client)
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "handschrift", "ocr_pages": "2"},
                    files=[("files", ("band.pdf", _pdf(4), "application/pdf"))], follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    with connection() as conn:
        pages = scan.pages(conn, sid)
        st = scan.stats(conn, sid)
    assert len(pages) == 4
    assert [p["line_count"] for p in pages] == [0, 2, 0, 0]
    assert st["unrecognized"] == 3

    # Seitenübersicht ist die Startansicht, Vorschaubilder werden erzeugt
    html = client.get(f"/s/{sid}", params={"view": "seiten"}).text
    assert 'data-pane="seiten"' in html and html.count('name="page_ids"') == 4
    assert "noch nicht erkannte (3)" in html
    thumb = client.get(f"/s/{sid}/thumb/{pages[0]['id']}")
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    assert client.get(f"/s/{sid}/thumb/999").status_code == 404

    # Weitere Seiten aus der Übersicht (Häkchen) bzw. per Seitenangabe erkennen
    client.post(f"/s/{sid}/scan/recognize", data={"mode": "handschrift", "page_ids": [pages[3]["id"]],
                                                  "view": "seiten"})
    worker.drain()
    client.post(f"/s/{sid}/scan/recognize", data={"mode": "handschrift", "pages": "1"})
    worker.drain()
    with connection() as conn:
        assert [p["line_count"] for p in scan.pages(conn, sid)] == [2, 2, 0, 2]
    r = client.post(f"/s/{sid}/scan/recognize", data={"mode": "handschrift", "pages": "17"},
                    follow_redirects=False)
    assert "msg=" in r.headers["location"]

    # Seiten entfernen über die Übersicht
    client.post(f"/s/{sid}/scan/pages/action", data={"action": "entfernen", "page_ids": [pages[2]["id"]]})
    with connection() as conn:
        assert len(scan.pages(conn, sid)) == 3


# ------------------------------------------------------------ Mehrere Zeilen auf einmal

def test_bulk_line_actions(client, fake_kraken):
    pid = _mk_project(client)
    sid = _handwriting_source(client, pid, pages=2)
    with connection() as conn:
        ids = [ln["id"] for ln in scan.lines(conn, sid)]
    assert len(ids) == 4
    for i, text in zip(ids, ["Popillia", "japonica", "Habitat", "Japonia"]):
        client.patch(f"/api/scan/lines/{i}", json={"text": text})

    r = client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": ids[:3], "action": "geprüft"}).json()
    assert r == {"ok": True, "count": 3}
    client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": ids[1:3], "action": "unsicher"})
    with connection() as conn:
        st = scan.stats(conn, sid)
    assert st["checked"] == 3 and st["uncertain"] == 2

    # Fremde IDs werden ignoriert, unbekannte Aktion abgelehnt
    other = _handwriting_source(client, pid)
    assert client.post(f"/api/scan/{other}/lines/bulk", json={"ids": ids, "action": "geprüft"}).status_code == 400
    assert client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": ids, "action": "quatsch"}).status_code == 400
    # KI-Aktionen ohne Anbieter → verständlicher Fehler
    r = client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": ids, "action": "übersetzen"})
    assert r.status_code == 400 and "KI-Anbieter" in r.json()["error"]

    client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": [ids[0], ids[2]], "action": "löschen"})
    with connection() as conn:
        s = repo.get_source(conn, sid)
        assert [ln["id"] for ln in scan.lines(conn, sid)] == [ids[1], ids[3]]
    assert s["text"] == "japonica\n\nJaponia"

    html = client.get(f"/s/{sid}").text
    assert 'id="selbar"' in html and 'class="ln-no"' in html


@needs_tesseract
def test_reread_selected_lines_with_other_language(client):
    pid = _mk_project(client)
    img = printed_page(["Cupreo aenea antennae piceae", "Inhabits Japan"])
    r = client.post(f"/p/{pid}/sources/scan", data={"mode": "druck", "langs": ["eng"]},
                    files=[("files", ("s.png", img, "image/png"))], follow_redirects=False)
    sid = _source_id(r)
    worker.drain()
    with connection() as conn:
        first = scan.lines(conn, sid)[0]
    client.patch(f"/api/scan/lines/{first['id']}", json={"text": "falsch gelesen", "status": "geprüft"})
    r = client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": [first["id"]], "action": "neu-lesen",
                                                          "langs": ["eng", "lat"]}).json()
    assert r["job"] == "scan_reread"
    worker.drain()
    with connection() as conn:
        ln = scan.get_line(conn, first["id"])
        s = repo.get_source(conn, sid)
    assert "aenea" in ln["text"] and ln["status"] == "maschinell"
    assert ln["origin"].startswith("Tesseract (eng") and "neu gelesen" in ln["origin"]
    assert s["text"].startswith(ln["text"])


def test_line_crop_and_join():
    assert scan.join_lines(["Cupreo-", "aenea; antennae", "piceae"]) == "Cupreoaenea; antennae piceae"
    assert scan.join_lines(["Popillia", "Japonica"]) == "Popillia Japonica"


# ------------------------------------------------------------ KI-Anbieter

class FakeAI:
    """Ersetzt httpx.post: antwortet wie /chat/completions."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        content = self.reply(json) if callable(self.reply) else self.reply
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]},
                              request=httpx.Request("POST", url))


def _configure(client):
    client.post("/einstellungen/ki", data={"base_url": "https://openrouter.ai/api/v1/", "api_key": "sk-test",
                                           "model": "openai/gpt-4o-mini", "vision_model": "",
                                           "target_lang": "Deutsch"})


def test_ai_settings_and_json_parsing(client, monkeypatch):
    with connection() as conn:
        assert not ai.configured(ai.settings(conn))
    _configure(client)
    with connection() as conn:
        s = ai.settings(conn)
    assert s["base_url"] == "https://openrouter.ai/api/v1" and s["vision_model"] == "openai/gpt-4o-mini"
    # Leeres Schlüsselfeld behält den gespeicherten Schlüssel
    client.post("/einstellungen/ki", data={"base_url": s["base_url"], "api_key": "", "model": "x/y"})
    with connection() as conn:
        s = ai.settings(conn)
    assert s["api_key"] == "sk-test" and s["model"] == "x/y"
    page = client.get("/einstellungen").text
    assert "sk-test" not in page and "gespeichert" in page
    assert "msg=" in client.post("/einstellungen/ki", data={"base_url": "ftp://x"}, follow_redirects=False).headers["location"]

    assert ai.extract_json('```json\n{"1": "a"}\n```') == {"1": "a"}
    assert ai.extract_json('Hier: {"1": "a", "2": "b"} fertig') == {"1": "a", "2": "b"}
    with pytest.raises(ai.AIError):
        ai.extract_json("keine Ahnung")

    fake = FakeAI('{"1": "Bewohnt die Japanischen Inseln."}')
    monkeypatch.setattr(httpx, "post", fake)
    r = client.post("/einstellungen/ki", data={"base_url": s["base_url"], "model": "x/y", "test": "1"},
                    follow_redirects=False)
    assert "Verbindung+klappt" in r.headers["location"] or "Verbindung%20klappt" in r.headers["location"]
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer sk-test"
    assert fake.calls[0]["url"] == "https://openrouter.ai/api/v1/chat/completions"


def test_translate_lines_job_and_views(client, fake_kraken, monkeypatch):
    pid = _mk_project(client)
    sid = _handwriting_source(client, pid)
    with connection() as conn:
        a, b = [ln["id"] for ln in scan.lines(conn, sid)]
    client.patch(f"/api/scan/lines/{a}", json={"text": "Cupreo-aenea; antennae piceae,"})
    client.patch(f"/api/scan/lines/{b}", json={"text": "Inhabits Japan."})
    _configure(client)

    def reply(body):
        prompt = body["messages"][1]["content"]
        assert "Newman 1841" in prompt and "1\tCupreo-aenea" in prompt and "Deutsch" in prompt
        return json.dumps({"1": "Kupfrig-erzfarben; Fühler pechbraun,", "2": "Bewohnt Japan."})

    fake = FakeAI(reply)
    monkeypatch.setattr(httpx, "post", fake)
    r = client.post(f"/s/{sid}/scan/translate", data={}, follow_redirects=False)
    assert "view=uebersetzung" in r.headers["location"]
    worker.drain()
    with connection() as conn:
        la, lb = scan.get_line(conn, a), scan.get_line(conn, b)
        s = repo.get_source(conn, sid)
    assert s["state"] == "bereit", s["error"]
    assert la["translation"] == "Kupfrig-erzfarben; Fühler pechbraun,"
    assert lb["translation_origin"] == "KI (x/y)" or lb["translation_origin"].startswith("KI (")
    assert len(fake.calls) == 1

    html = client.get(f"/s/{sid}", params={"view": "uebersetzung"}).text
    assert "Bewohnt Japan." in html and 'class="tr-text"' in html
    txt = client.get(f"/s/{sid}/transkription.txt", params={"uebersetzung": 1}).text
    assert "→ Bewohnt Japan." in txt

    # Ohne „ersetzen“ werden vorhandene Übersetzungen nicht noch einmal angefragt
    client.post(f"/s/{sid}/scan/translate", data={})
    worker.drain()
    assert len(fake.calls) == 1
    # Ausgewählte Zeilen werden immer neu übersetzt; Hand-Korrektur wird als solche vermerkt
    client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": [b], "action": "übersetzen"})
    fake.reply = lambda body: '{"1": "Lebt in Japan."}'
    worker.drain()
    with connection() as conn:
        assert scan.get_line(conn, b)["translation"] == "Lebt in Japan."
    res = client.patch(f"/api/scan/lines/{b}", json={"translation": "Heimat: Japan."}).json()
    assert res["translation_origin"] == "von Hand"
    client.post(f"/api/scan/{sid}/lines/bulk", json={"ids": [a, b], "action": "übersetzung-löschen"})
    with connection() as conn:
        assert scan.stats(conn, sid)["translated"] == 0


def test_ki_reads_line_images(client, fake_kraken, monkeypatch):
    pid = _mk_project(client)
    sid = _handwriting_source(client, pid)
    _configure(client)
    with connection() as conn:
        a, b = [ln["id"] for ln in scan.lines(conn, sid)]
    client.patch(f"/api/scan/lines/{b}", json={"text": "von Hand", "status": "geprüft"})
    fake = FakeAI("„2guttata Ƶ“")
    monkeypatch.setattr(httpx, "post", fake)
    with connection() as conn:
        pg = scan.pages(conn, sid)[0]["id"]
    client.post(f"/s/{sid}/scan/pages/action", data={"action": "ki-lesen", "page_ids": [pg], "only_empty": "1"})
    worker.drain()
    with connection() as conn:
        la, lb = scan.get_line(conn, a), scan.get_line(conn, b)
        s = repo.get_source(conn, sid)
    assert s["state"] == "bereit", s["error"]
    assert la["text"] == "2guttata Ƶ" and la["origin"] == "KI (openai/gpt-4o-mini)"
    assert lb["text"] == "von Hand"  # geprüft → unangetastet
    content = fake.calls[0]["json"]["messages"][0]["content"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_ai_errors_are_reported(client, fake_kraken, monkeypatch):
    pid = _mk_project(client)
    sid = _handwriting_source(client, pid)
    with connection() as conn:
        a = scan.lines(conn, sid)[0]["id"]
    client.patch(f"/api/scan/lines/{a}", json={"text": "Habitat"})
    _configure(client)
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(
        401, json={"error": {"message": "No auth credentials found"}}, request=httpx.Request("POST", url)))
    client.post(f"/s/{sid}/scan/translate", data={})
    worker.drain()
    with connection() as conn:
        s = repo.get_source(conn, sid)
    assert s["state"] == "fehler" and "401" in s["error"] and "credentials" in s["error"]


# ------------------------------------------------------------ Thesen

def test_theses_chain_gap_evidence_and_checks(client, fake_kraken):
    pid = _mk_project(client)
    # Von der Herkunft her …
    r = client.post(f"/p/{pid}/thesen", data={"kind": "befund", "title": "Siebold sammelt Käfer in Japan",
                                              "date": "1823–29"}, follow_redirects=False)
    assert r.status_code == 303
    with connection() as conn:
        siebold = conn.execute("SELECT id FROM theses").fetchone()["id"]
    client.post(f"/p/{pid}/thesen", data={"kind": "befund", "title": "Die Sammlung kommt nach Leiden",
                                          "date": "1830", "after": str(siebold)})
    # … und vom Ergebnis her
    client.post(f"/p/{pid}/thesen", data={"kind": "befund", "title": "Newman beschreibt P. japonica",
                                          "date": "1838"})
    with connection() as conn:
        ids = {r["title"]: r["id"] for r in conn.execute("SELECT id, title FROM theses")}
    leiden, newman = ids["Die Sammlung kommt nach Leiden"], ids["Newman beschreibt P. japonica"]
    client.post(f"/p/{pid}/thesen", data={"kind": "befund", "title": "Hope besitzt das Typusexemplar",
                                          "date": "1837", "before": str(newman)})
    with connection() as conn:
        hope = conn.execute("SELECT id FROM theses WHERE title LIKE 'Hope%'").fetchone()["id"]
        data = theses.load(conn, pid)
    chain = theses.layout(data["items"])
    assert chain["parts"] == 2 and len(chain["gaps"]) == 1
    gap = chain["gaps"][0]
    assert (gap["after"], gap["before"]) == (leiden, hope)
    xs = {n["id"]: n["x"] for n in chain["nodes"]}
    assert xs[siebold] < xs[leiden] < xs[hope] < xs[newman]  # Herkunft links, Ergebnis rechts

    page = client.get(f"/p/{pid}/thesen").text
    assert "2 getrennte Teile" in page and f"nach={leiden}&amp;vor={hope}" in page
    page = client.get(f"/p/{pid}/thesen", params={"neu": "hypothese", "nach": leiden, "vor": hope}).text
    assert f'<option value="{leiden}" selected>' in page

    # Zwei konkurrierende Hypothesen schließen die Lücke
    for title in ("De Haan schickt Doubletten an Hope", "Hope kauft über einen Händler"):
        client.post(f"/p/{pid}/thesen", data={"kind": "hypothese", "title": title,
                                              "after": str(leiden), "before": str(hope)})
    with connection() as conn:
        data = theses.load(conn, pid)
    haan = next(t for t in data["items"].values() if t["title"].startswith("De Haan"))
    assert len(haan["alternatives"]) == 1
    chain = theses.layout(data["items"])
    assert chain["parts"] == 1 and not chain["gaps"]
    hx = [n for n in chain["nodes"] if n["kind"] == "hypothese"]
    assert hx[0]["x"] == hx[1]["x"] and hx[0]["y"] != hx[1]["y"]  # nebeneinander in derselben Spalte

    # Kreise werden verhindert
    r = client.post(f"/thesen/{newman}/link", data={"after": str(siebold)}, follow_redirects=False)
    assert "Kreis" in httpx.URL(r.headers["location"]).params.get("msg", "") or "Kreis" in r.headers["location"]

    # Beleg: Markierung aus einem Scan (mit Seite/Zeile), Gegenbeleg als Notiz
    sid = _handwriting_source(client, pid)
    with connection() as conn:
        a = scan.lines(conn, sid)[0]["id"]
    client.patch(f"/api/scan/lines/{a}", json={"text": "all of them in the rich cabinet of Mr. Hope"})
    hid = client.post("/api/highlights", json={"source_id": sid, "start": 0, "end": 43}).json()["id"]
    assert client.post(f"/api/thesen/{hope}/belege", json={"highlight_id": hid}).status_code == 200
    client.post(f"/thesen/{haan['id']}/belege", data={"stance": "dagegen", "ref": "",
                                                      "note": "Keine Popillia in den bekannten Listen"})
    client.post(f"/thesen/{haan['id']}/pruefen", data={"text": "De Haans Versandlisten in Oxford durchsehen"})
    with connection() as conn:
        data = theses.load(conn, pid)
        cid = data["items"][haan["id"]]["checks"][0]["id"]
    client.post(f"/thesen/pruefen/{cid}", data={"toggle": "1", "done": "1"})
    client.post(f"/thesen/pruefen/{cid}", data={"result": "Liste von 1836 erwähnt Melolonthidae"})
    with connection() as conn:
        data = theses.load(conn, pid)
    h = data["items"][haan["id"]]
    assert h["contra"] == 1 and h["open_checks"] == 0 and h["checks"][0]["result"].startswith("Liste")
    ev = data["items"][hope]["evidence"][0]
    assert ev["quote"].startswith("all of them") and ev["cite"] == "S. 1, Z. 1"

    # Beleg aus einer anderen Recherche wird abgelehnt
    other = _mk_project(client)
    with connection() as conn:
        foreign = theses.create(conn, other, "frage", "Fremd")
    assert client.post(f"/api/thesen/{foreign}/belege", json={"highlight_id": hid}).status_code == 400

    # Quelle zeigt, wozu die Markierung Beleg ist; Dossier enthält die Thesen
    src = client.get(f"/s/{sid}").text
    assert "Hope besitzt das Typusexemplar" in src and "th-chip st-dafür" in src
    md = client.get(f"/p/{pid}/export.md").text
    assert "## Thesen und Indizienkette" in md and "### Hypothese: De Haan schickt Doubletten an Hope" in md
    assert "- [x] Prüfen: De Haans Versandlisten" in md and "spricht dagegen" in md

    # Status ändern, Verbindung lösen, löschen
    client.post(f"/thesen/{haan['id']}/edit", data={"status": "widerlegt"})
    client.post(f"/thesen/{haan['id']}/link", data={"before": str(leiden), "remove": "1"})
    with connection() as conn:
        t = theses.load(conn, pid)["items"][haan["id"]]
    assert t["status"] == "widerlegt" and t["before"] == []
    client.post(f"/thesen/{haan['id']}/delete")
    with connection() as conn:
        assert theses.get(conn, haan["id"]) is None
        assert conn.execute("SELECT COUNT(*) FROM thesis_checks").fetchone()[0] == 0
