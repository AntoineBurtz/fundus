"""Scans und Handschriften importieren und erkennen.

Jobs:
- scan_import: Bilder, PDFs oder IIIF-Manifeste in Seitenbilder umwandeln und
  die Originale wie jede andere Quelle mit Prüfsumme sichern.
- scan_ocr: Zeilen finden und lesen (Druck: Tesseract, Handschrift: Kraken).
  Läuft in der langsamen Spur, weil es auf der CPU dauern kann.
"""
from __future__ import annotations

import json
import mimetypes
import re
import shutil
from pathlib import Path
from typing import Any

import httpx

from .. import config, evidence, repo, scan
from ..db import connection
from ..jobs import JobContext
from ..util import sha256_file
from . import htr

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".gif", ".jp2"}
BROWSER_OK = {"JPEG", "PNG", "WEBP"}


# ---------------------------------------------------------------- Hilfen

def parse_ranges(spec: str, total: int) -> list[int]:
    """„1-3, 7“ → [1, 2, 3, 7] (1-basiert, auf 1..total begrenzt). Leer = alle."""
    spec = (spec or "").strip()
    if not spec:
        return list(range(1, total + 1))
    out: list[int] = []
    for part in re.split(r"[,;\s]+", spec):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out += list(range(min(a, b), max(a, b) + 1))
        elif part.isdigit():
            out.append(int(part))
        else:
            raise ValueError(f"Seitenangabe nicht verstanden: {part!r} (Beispiel: 3-5, 9)")
    seen = set()
    return [n for n in out if 1 <= n <= total and not (n in seen or seen.add(n))]


def _pages_dir(source_id: int) -> Path:
    d = repo.source_dir(source_id) / "seiten"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _rel(path: Path) -> str:
    return str(path.resolve().relative_to(config.FILES_DIR.resolve()))


def _next_name(source_id: int, suffix: str) -> Path:
    d = _pages_dir(source_id)
    n = len(list(d.iterdir())) + 1
    while (d / f"{n:04d}{suffix}").exists():
        n += 1
    return d / f"{n:04d}{suffix}"


def _image_page(source_id: int, src: Path) -> tuple[Path, int, int]:
    """Bild für die Anzeige vorbereiten: Drehung aus EXIF anwenden, Format browsertauglich."""
    from PIL import Image, ImageOps

    with Image.open(src) as im:
        fmt = im.format
        rotated = ImageOps.exif_transpose(im)
        changed = rotated is not im
        if fmt in BROWSER_OK and not changed and im.mode in ("RGB", "L", "RGBA", "P", "LA"):
            dest = _next_name(source_id, src.suffix.lower() or ".jpg")
            shutil.copyfile(src, dest)
            return dest, im.width, im.height
        img = rotated
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        dest = _next_name(source_id, ".jpg")
        img.save(dest, "JPEG", quality=92)
        return dest, img.width, img.height


def _pdf_pages(source_id: int, pdf: Path, pages_spec: str, job: JobContext) -> list[tuple[Path, int, int, str, int]]:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf))
    try:
        wanted = parse_ranges(pages_spec, len(doc))[: config.SCAN_MAX_PAGES]
        out = []
        for i, n in enumerate(wanted):
            job.progress(i / max(1, len(wanted)), f"PDF-Seite {n} wird umgewandelt")
            page = doc[n - 1]
            img = page.render(scale=config.SCAN_DPI / 72).to_pil()
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            dest = _next_name(source_id, ".jpg")
            img.save(dest, "JPEG", quality=90)
            out.append((dest, img.width, img.height, f"{pdf.name}, Seite {n}", n))
        return out
    finally:
        doc.close()


def _download(url: str, dest_dir: Path, name: str) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", url, follow_redirects=True, timeout=120,
                      headers={"User-Agent": config.USER_AGENT}) as r:
        r.raise_for_status()
        ctype = r.headers.get("content-type", "").split(";")[0].strip()
        ext = Path(httpx.URL(url).path).suffix.lower()
        if ext not in IMAGE_EXT | {".pdf", ".json"}:
            ext = mimetypes.guess_extension(ctype) or ".bin"
            ext = {".jpe": ".jpg"}.get(ext, ext)
        dest = dest_dir / f"{name}{ext}"
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    return dest


# ---------------------------------------------------------------- IIIF

def iiif_canvases(manifest: dict) -> tuple[str, list[dict]]:
    """Titel und Seiten (Bezeichnung + Bildadresse) aus einem IIIF-Manifest (v2 oder v3)."""
    def text(v: Any) -> str:
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return text(v[0]) if v else ""
        if isinstance(v, dict):
            if "@value" in v:
                return str(v["@value"])
            for key in ("de", "en", "none", *v.keys()):
                if key in v:
                    return text(v[key])
        return ""

    def image_url(service: Any, body: dict | None, v3: bool) -> str:
        if isinstance(service, list):
            service = service[0] if service else None
        if isinstance(service, dict):
            base = (service.get("id") or service.get("@id") or "").rstrip("/")
            if base:
                return f"{base}/full/{'max' if v3 else 'full'}/0/default.jpg"
        if body:
            return body.get("id") or body.get("@id") or ""
        return ""

    title = text(manifest.get("label"))
    out: list[dict] = []
    if "sequences" in manifest:  # Version 2
        for seq in manifest.get("sequences") or []:
            for c in seq.get("canvases") or []:
                imgs = c.get("images") or []
                res = imgs[0].get("resource", {}) if imgs else {}
                url = image_url(res.get("service"), res, False)
                if url:
                    out.append({"label": text(c.get("label")), "url": url})
            break
    else:  # Version 3
        for c in manifest.get("items") or []:
            url = ""
            for page in c.get("items") or []:
                for anno in page.get("items") or []:
                    body = anno.get("body") or {}
                    if isinstance(body, list):
                        body = body[0] if body else {}
                    url = image_url(body.get("service"), body, True)
                    if url:
                        break
                if url:
                    break
            if url:
                out.append({"label": text(c.get("label")), "url": url})
    return title, out


# ---------------------------------------------------------------- Jobs

def import_scan(source_id: int, job: JobContext):
    """Seiten anlegen aus hochgeladenen Dateien, einer Bild-/PDF-Adresse oder einem IIIF-Manifest."""
    opts = job.options
    with connection() as conn:
        src = repo.get_source(conn, source_id)
    originals: list[Path] = []
    # Pfad, B, H, Herkunft, Bezeichnung, Seitennummer im Dokument (PDF/IIIF) bzw. Position
    new_pages: list[tuple[Path, int, int, str, str, int]] = []
    folder = repo.source_dir(source_id)

    if opts.get("iiif"):
        job.progress(None, "IIIF-Manifest wird geladen")
        mf_path = _download(opts["iiif"], folder / "original", "manifest")
        manifest = json.loads(mf_path.read_text(encoding="utf-8"))
        title, canvases = iiif_canvases(manifest)
        if not canvases:
            raise ValueError("Im IIIF-Manifest wurden keine Seitenbilder gefunden")
        wanted = parse_ranges(opts.get("pages", ""), len(canvases))
        if len(wanted) > config.SCAN_MAX_PAGES:
            raise ValueError(f"{len(wanted)} Seiten – bitte einen Bereich angeben "
                             f"(höchstens {config.SCAN_MAX_PAGES} auf einmal)")
        originals.append(mf_path)
        if title and not src["title"]:
            with connection() as conn:
                repo.update_source(conn, source_id, title=title)
        for i, n in enumerate(wanted):
            job.progress(i / len(wanted), f"Seite {i + 1} von {len(wanted)} wird geladen")
            c = canvases[n - 1]
            f = _download(c["url"], folder / "original", f"bild-{n:04d}")
            originals.append(f)
            p, w, h = _image_page(source_id, f)
            new_pages.append((p, w, h, c["url"], c["label"], n))
    else:
        files = [config.FILES_DIR / rel for rel in opts.get("files", [])]
        if opts.get("url"):
            job.progress(None, "Datei wird geladen")
            files.append(_download(opts["url"], folder / "original", "download"))
            if not src["url"]:
                with connection() as conn:
                    repo.update_source(conn, source_id, url=opts["url"])
        for f in files:
            originals.append(f)
            if f.suffix.lower() == ".pdf":
                for p, w, h, origin, n in _pdf_pages(source_id, f, opts.get("pages", ""), job):
                    new_pages.append((p, w, h, origin, "", n))
            else:
                p, w, h = _image_page(source_id, f)
                new_pages.append((p, w, h, f.name, "", len(new_pages) + 1))

    if not new_pages:
        raise ValueError("Keine Seiten gefunden")
    with connection() as conn:
        page_ids = [scan.add_page(conn, source_id, _rel(p), w, h, sha256_file(p), origin, label)
                    for p, w, h, origin, label, _ in new_pages]
        reason = "erstsicherung" if not evidence.list_versions(conn, source_id) else "manuell"
        vid, _, _ = evidence.create_version(conn, source_id, reason, title=src["title"],
                                            note=f"{len(new_pages)} Seite(n) importiert")
        for f in originals:
            evidence.add_artifact(conn, source_id, vid, "original", f, mimetypes.guess_type(f.name)[0])
        if not src["content_hash"] and originals:
            repo.update_source(conn, source_id, content_hash=sha256_file(originals[0]))
    follow: list = [("seal", {"version_id": vid})]
    mode = opts.get("mode") or src["scan_mode"] or "handschrift"
    # Große PDFs: alle Seiten übernehmen, aber erst einmal nur ausgewählte erkennen
    if opts.get("ocr_pages"):
        wanted = set(parse_ranges(opts["ocr_pages"], max(n for *_, n in new_pages)))
        page_ids = [pid for pid, (*_, n) in zip(page_ids, new_pages) if n in wanted]
    if mode != "ohne" and page_ids:
        follow.append(("scan_ocr", {"mode": mode, "langs": opts.get("langs") or [],
                                    "page_ids": page_ids}))
    return follow


def recognize(source_id: int, job: JobContext):
    """Zeilen erkennen. Seiten mit bereits geprüften Zeilen bleiben unangetastet (außer force)."""
    from contextlib import closing

    opts = job.options
    mode = opts.get("mode") or "handschrift"
    langs = [lang for lang in opts.get("langs") or [] if lang in scan.LANGUAGES] or ["eng"]
    with connection() as conn:
        all_pages = scan.pages(conn, source_id)
    wanted = set(opts.get("page_ids") or [p["id"] for p in all_pages])
    todo = [p for p in all_pages if p["id"] in wanted and (opts.get("force") or not p["checked_count"])]
    skipped = len([p for p in all_pages if p["id"] in wanted]) - len(todo)
    total = len(todo)

    def save(page, lines, engine):
        with connection() as conn:
            scan.set_page_lines(conn, page["id"], lines, engine, rebuild=False)

    if mode == "druck":
        have = htr.tesseract_languages()
        engine = htr.tesseract_engine_name([x for x in langs if x in have] or langs)
        for i, p in enumerate(todo):
            job.progress(i / total, f"Seite {p['n']} wird gelesen ({i + 1} von {total})")
            save(p, htr.tesseract_lines(config.FILES_DIR / p["path"], langs), engine)
    elif mode == "handschrift" and todo:
        model = htr.kraken_model()
        engine = htr.kraken_engine_name(model)
        by_path = {str(config.FILES_DIR / p["path"]): p for p in todo}
        job.progress(0, f"Kraken startet – Zeilen auf {total} Seite(n) suchen", force=True)
        with closing(htr.kraken_pages([config.FILES_DIR / p["path"] for p in todo], model)) as results:
            for i, (path, lines) in enumerate(results, 1):
                save(by_path[str(path)], lines, engine)
                job.progress(i / total, f"Zeilen gesucht: {i} von {total} Seiten")
    with connection() as conn:
        scan.rebuild_text(conn, source_id)
        origin = {"druck": "Tesseract", "handschrift": "Kraken"}.get(mode, mode)
        fields = {"transcript_origin": origin, "scan_mode": mode}
        if mode == "druck":
            fields["language"] = ",".join(langs)
        repo.update_source(conn, source_id, **fields)
    if skipped:
        job.progress(1, f"{skipped} Seite(n) mit geprüften Zeilen übersprungen", force=True)
    return None


# ---------------------------------------------------------------- Zeilen nachbearbeiten

def _target_lines(conn, source_id: int, opts: dict) -> list:
    return scan.select_lines(conn, source_id, opts.get("line_ids") or None, opts.get("page_ids") or None)


def reread_lines(source_id: int, job: JobContext):
    """Ausgewählte Zeilen einzeln neu lesen – Tesseract mit gewählten Sprachen (z. B. Latein)."""
    opts = job.options
    langs = [lang for lang in opts.get("langs") or [] if lang in scan.LANGUAGES] or ["eng"]
    with connection() as conn:
        todo = [ln for ln in _target_lines(conn, source_id, opts)
                if opts.get("include_checked") or ln["status"] != "geprüft"]
        pages = {p["id"]: p for p in scan.pages(conn, source_id)}
    have = htr.tesseract_languages()
    engine = f"{htr.tesseract_engine_name([x for x in langs if x in have] or langs)}, Zeile neu gelesen"
    for i, ln in enumerate(todo):
        job.progress(i / max(1, len(todo)), f"Zeile {i + 1} von {len(todo)} wird gelesen")
        img = htr.line_image(config.FILES_DIR / pages[ln["page_id"]]["path"],
                             (ln["x"], ln["y"], ln["w"], ln["h"]), pad=0.12, min_height=64)
        text, conf = htr.tesseract_line(img, langs)
        with connection() as conn:
            scan.set_reading(conn, ln["id"], text, engine, conf)
    with connection() as conn:
        scan.rebuild_text(conn, source_id)
    return None


def ki_read_lines(source_id: int, job: JobContext):
    """Zeilen von einem Bild-Sprachmodell lesen lassen (Handschrift, schwierige Drucke)."""
    import io

    from .. import ai

    opts = job.options
    s = ai.settings()
    with connection() as conn:
        src = repo.get_source(conn, source_id)
        todo = [ln for ln in _target_lines(conn, source_id, opts)
                if opts.get("include_checked") or ln["status"] != "geprüft"]
        if opts.get("only_empty"):
            todo = [ln for ln in todo if not ln["text"]]
        pages = {p["id"]: p for p in scan.pages(conn, source_id)}
    langs = ", ".join(scan.LANGUAGES.get(x, x) for x in (src["language"] or "").split(",") if x)
    origin = f"KI ({s['vision_model']})"
    failed = 0
    for i, ln in enumerate(todo):
        job.progress(i / max(1, len(todo)), f"KI liest Zeile {i + 1} von {len(todo)}")
        img = htr.line_image(config.FILES_DIR / pages[ln["page_id"]]["path"],
                             (ln["x"], ln["y"], ln["w"], ln["h"]), pad=0.2, max_width=1600)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        try:
            text = ai.read_line(buf.getvalue(), "image/png", langs, ln["text"], s=s)
        except ai.AIError:
            failed += 1
            if failed >= 3 and failed > i // 2:
                raise
            continue
        with connection() as conn:
            scan.set_reading(conn, ln["id"], text, origin)
    with connection() as conn:
        scan.rebuild_text(conn, source_id)
    if failed:
        raise RuntimeError(f"{failed} von {len(todo)} Zeilen konnte die KI nicht lesen – erneut versuchen")
    return None


def ki_translate(source_id: int, job: JobContext):
    """Zeilen übersetzen – seitenweise, mit den Nachbarzeilen als Zusammenhang."""
    from .. import ai

    opts = job.options
    s = ai.settings()
    target = opts.get("target") or s["target_lang"]
    explicit = bool(opts.get("line_ids"))
    with connection() as conn:
        src = repo.get_source(conn, source_id)
        all_lines = scan.lines(conn, source_id)
        chosen = {ln["id"] for ln in _target_lines(conn, source_id, opts)}
    by_page: dict[int, list] = {}
    for ln in all_lines:
        by_page.setdefault(ln["page_id"], []).append(ln)
    origin = f"KI ({s['model']})" + ("" if target == "Deutsch" else f", {target}")
    batches = []
    for page_lines in by_page.values():
        idx = [i for i, ln in enumerate(page_lines) if ln["id"] in chosen and ln["text"]
               and (explicit or opts.get("overwrite") or not ln["translation"])]
        # zusammenhängende Stücke von höchstens AI_TRANSLATE_CHUNK Zeilen
        chunk: list[int] = []
        for i in idx:
            if chunk and (i != chunk[-1] + 1 and i - chunk[-1] > 3 or len(chunk) >= config.AI_TRANSLATE_CHUNK):
                batches.append((page_lines, chunk))
                chunk = []
            chunk.append(i)
        if chunk:
            batches.append((page_lines, chunk))
    total = sum(len(c) for _, c in batches)
    done = 0
    for page_lines, chunk in batches:
        job.progress(done / max(1, total), f"Übersetze Zeilen {done + 1}–{done + len(chunk)} von {total}")
        a, b = chunk[0], chunk[-1]
        span = page_lines[a:b + 1]          # Lücken mitschicken, damit Sätze zusammenhängen
        texts = [ln["text"] for ln in span]
        out = ai.translate_lines(
            texts, target,
            context_before=[ln["text"] for ln in page_lines[max(0, a - 3):a] if ln["text"]],
            context_after=[ln["text"] for ln in page_lines[b + 1:b + 4] if ln["text"]],
            title=src["title"], s=s)
        targets = {page_lines[i]["id"] for i in chunk}
        with connection() as conn:
            for ln, tr in zip(span, out):
                if ln["id"] in targets and tr is not None:
                    scan.set_translation(conn, ln["id"], tr, origin)
        done += len(chunk)
    job.progress(1, "Übersetzung gespeichert", force=True)
    return None
