"""Fundus – Web-Oberfläche und API."""
from __future__ import annotations

import base64
import logging
import re
import secrets
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pydantic import BaseModel

from . import ai, config, db, evidence, repo, scan, social, theses, worker
from .diff import diff_blocks
from .ingest.watch import WATCH_CHOICES, set_watch
from .ingest.files import kind_for
from .ingest.scan import IMAGE_EXT, parse_ranges
from .ingest.web import looks_like_media
from .render import color_slug, render_blocks, resolve_highlights
from .util import human_date, human_datetime, timecode

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
BASE = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    if config.RUN_WORKER:
        worker.start()
    yield
    worker.stop()


app = FastAPI(title="Fundus", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


def _snippet(value: str | None) -> Markup:
    s = escape(value or "")
    return Markup(s.replace("[[", "<b>").replace("]]", "</b>"))


templates.env.filters.update(
    hdate=human_date, hdatetime=human_datetime, timecode=timecode,
    cslug=color_slug, snippet=_snippet,
    domain=lambda u: urlparse(u).netloc.removeprefix("www.") if u else "",
)
def _eta(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds < 60:
        return "noch < 1 Min."
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"noch ca. {minutes} Min."
    return f"noch ca. {minutes / 60:.1f} Std.".replace(".", ",", 1)


def _job_options(whisper_model: str = "", use_subtitles: str | None = "1",
                 force_whisper: bool = False) -> dict:
    opts: dict = {}
    if whisper_model in config.WHISPER_MODELS:
        opts["whisper_model"] = whisper_model
    if not use_subtitles:
        opts["subtitles"] = "off"
    if force_whisper:
        opts["force_whisper"] = True
    return opts


def _points(polygon_json: str | None) -> str:
    import json

    try:
        return " ".join(f"{float(x):.0f},{float(y):.0f}" for x, y in json.loads(polygon_json or "[]"))
    except (ValueError, TypeError):
        return ""


templates.env.filters["points"] = _points
templates.env.filters["eta"] = _eta
templates.env.filters["filesize"] = lambda n: (
    f"{n / 1_048_576:.1f} MB" if n >= 1_048_576 else f"{max(1, round(n / 1024))} KB").replace(".", ",")
templates.env.filters["basename"] = lambda p: Path(p).name if p else ""
templates.env.globals.update(PLATFORMS=social.PLATFORMS, CONTENT=social.CONTENT,
                             INTERVALS=social.INTERVALS)
templates.env.globals.update(ARTIFACT_LABELS=evidence.ARTIFACT_LABELS, REASONS=evidence.REASONS,
                             WATCH_CHOICES=WATCH_CHOICES, describe_tsa=evidence.describe_tsa)
templates.env.globals.update(SCAN_MODES=scan.MODES, SCAN_LANGS=scan.LANGUAGES, crop=scan.crop_style)
templates.env.globals.update(TH_KINDS=theses.KINDS, TH_KIND_HINTS=theses.KIND_HINTS,
                             TH_STATUSES=theses.STATUSES, TH_STANCES=theses.STANCES)
templates.env.globals.update(KINDS=repo.KINDS, STATUSES=repo.STATUSES, COLORS=repo.COLORS,
                             WHISPER_MODELS=config.WHISPER_MODELS,
                             DEFAULT_MODEL=config.WHISPER_MODEL)


# ------------------------------------------------------------ Zugangsschutz

@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if not config.AUTH_PASSWORD or request.url.path == "/health":
        return await call_next(request)
    header = request.headers.get("authorization", "")
    if header.startswith("Basic "):
        try:
            user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
            if secrets.compare_digest(user, config.AUTH_USER) and secrets.compare_digest(
                pw, config.AUTH_PASSWORD
            ):
                return await call_next(request)
        except Exception:
            pass
    return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Fundus"'})


@app.get("/health")
def health():
    return {"ok": True}


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name, ctx)


def _404(what: str = "Nicht gefunden"):
    raise HTTPException(status_code=404, detail=what)


def back(url: str, **params: Any) -> RedirectResponse:
    q = {k: v for k, v in params.items() if v}
    return RedirectResponse(url + (("?" + urlencode(q)) if q else ""), status_code=303)


# ------------------------------------------------------------ Projekte

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    with db.connection() as conn:
        projects = repo.list_projects(conn)
    return render(request, "home.html", projects=projects)


@app.post("/projects")
def create_project(name: str = Form(...), description: str = Form("")):
    with db.connection() as conn:
        pid = repo.create_project(conn, name, description)
    return back(f"/p/{pid}")


def _project_ctx(conn, pid: int) -> dict:
    p = repo.get_project(conn, pid)
    if p is None:
        _404("Projekt nicht gefunden")
    return {"project": p, "tags": repo.project_tags(conn, pid)}


@app.get("/p/{pid}", response_class=HTMLResponse)
def project(request: Request, pid: int, kind: str = "", status: str = "", tag: str = "",
            order: str = "captured", msg: str = ""):
    with db.connection() as conn:
        ctx = _project_ctx(conn, pid)
        sources = repo.list_sources(conn, pid, kind or None, status or None, tag or None, order)
        stags = repo.source_tags(conn, [s["id"] for s in sources])
        active = repo.active_jobs_for_project(conn, pid)
        busy = any(s["state"] in ("wartet", "läuft") for s in sources)
    return render(request, "project.html", tab="sources", sources=sources, stags=stags, active=active,
                  f={"kind": kind, "status": status, "tag": tag, "order": order},
                  busy=busy, msg=msg, **ctx)


@app.post("/p/{pid}/edit")
def edit_project(pid: int, name: str = Form(...), description: str = Form("")):
    with db.connection() as conn:
        repo.update_project(conn, pid, name=name.strip(), description=description.strip())
    return back(f"/p/{pid}")


@app.post("/p/{pid}/delete")
def delete_project(pid: int, confirm: str = Form("")):
    with db.connection() as conn:
        p = repo.get_project(conn, pid)
        if p is None:
            _404()
        if confirm.strip() != p["name"]:
            return back(f"/p/{pid}", msg="Zum Löschen den Projektnamen exakt eingeben.")
        repo.delete_project(conn, pid)
    return back("/")


@app.get("/p/{pid}/timeline", response_class=HTMLResponse)
def project_timeline(request: Request, pid: int, basis: str = "event"):
    with db.connection() as conn:
        ctx = _project_ctx(conn, pid)
        entries = repo.timeline(conn, pid, basis)
    groups: list[dict] = []
    for e in entries:
        key = (e["date"] or "")[:4] or "Ohne Datum"
        if not groups or groups[-1]["key"] != key:
            groups.append({"key": key, "entries": []})
        groups[-1]["entries"].append(e)
    return render(request, "timeline.html", tab="timeline", groups=groups, basis=basis, **ctx)


@app.get("/p/{pid}/highlights", response_class=HTMLResponse)
def project_highlights(request: Request, pid: int, color: str = "", tag: str = ""):
    with db.connection() as conn:
        ctx = _project_ctx(conn, pid)
        hls = repo.project_highlights(conn, pid, color or None, tag or None)
        htags = repo.highlight_tags(conn, [h["id"] for h in hls])
    return render(request, "highlights.html", tab="highlights", highlights=hls, htags=htags,
                  f={"color": color, "tag": tag}, **ctx)


@app.get("/p/{pid}/export.md")
def export_markdown(pid: int):
    """Dossier: alle Quellen mit Metadaten und Markierungen als Markdown."""
    with db.connection() as conn:
        p = repo.get_project(conn, pid) or _404()
        sources = repo.list_sources(conn, pid, order="event")
        stags = repo.source_tags(conn, [s["id"] for s in sources])
        lines = [f"# {p['name']}", ""]
        if p["description"]:
            lines += [p["description"], ""]
        for n, s in enumerate(reversed(sources), 1):
            full = repo.get_source(conn, s["id"])
            hls = repo.list_highlights(conn, s["id"])
            htags = repo.highlight_tags(conn, [h["id"] for h in hls])
            lines.append(f"## [{n}] {s['title'] or s['url'] or 'Ohne Titel'}")
            meta = [repo.KINDS[s["kind"]]]
            if s["author"]:
                meta.append(s["author"])
            if s["site_name"]:
                meta.append(s["site_name"])
            if s["published_at"]:
                meta.append(f"veröffentlicht {human_date(s['published_at'])}")
            if s["event_date"]:
                meta.append(f"betrifft {human_date(s['event_date'])}")
            meta.append(f"gesichert {human_datetime(s['captured_at'])}")
            lines.append("*" + " · ".join(meta) + "*  ")
            if s["url"]:
                lines.append(f"<{s['url']}>  ")
            lines.append(f"Status: {s['status']}" + (f" · Glaubwürdigkeit {s['credibility']}/5" if s["credibility"] else ""))
            if full["content_hash"]:
                lines.append(f"SHA-256: `{full['content_hash']}`")
            if stags.get(s["id"]):
                lines.append("Tags: " + ", ".join(stags[s["id"]]))
            if full["notes"]:
                lines += ["", full["notes"]]
            for h in hls:
                stamp = f" [{timecode(h['media_time'])}]" if h["media_time"] is not None else ""
                if s["kind"] == "scan":
                    where = scan.cite(scan.locate(conn, s["id"], h["start_offset"]))
                    stamp = f" [{where}]" if where else ""
                lines += ["", "> " + h["quote"].replace("\n", "\n> ") + stamp]
                extra = []
                if h["note"]:
                    extra.append(h["note"])
                if htags.get(h["id"]):
                    extra.append("Tags: " + ", ".join(htags[h["id"]]))
                if extra:
                    lines.append("")
                    lines.append("— " + " · ".join(extra))
            lines.append("")
        lines += theses.markdown(conn, pid)
    name = re.sub(r"[^\w\-]+", "_", p["name"]).strip("_") or "projekt"
    return PlainTextResponse(
        "\n".join(lines), media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}.md"'},
    )


# ------------------------------------------------------------ Beobachtete Accounts

@app.get("/p/{pid}/accounts", response_class=HTMLResponse)
def project_accounts(request: Request, pid: int, msg: str = ""):
    with db.connection() as conn:
        ctx = _project_ctx(conn, pid)
        accounts = social.list_accounts(conn, pid)
    cookies = {p: social.cookie_status(p) for p in social.PLATFORMS}
    return render(request, "accounts.html", tab="accounts", accounts=accounts, cookies=cookies,
                  msg=msg, busy=any(a["job_status"] for a in accounts), **ctx)


@app.post("/p/{pid}/accounts")
def add_account(pid: int, platform: str = Form(...), handle: str = Form(...),
                stories: str | None = Form(None), highlights: str | None = Form(None),
                posts: str | None = Form(None), transcribe: str | None = Form(None),
                interval_hours: float = Form(3), history: str = Form("none"),
                history_since: str = Form(""), history_highlights: str | None = Form(None)):
    try:
        with db.connection() as conn:
            aid = social.add_account(conn, pid, platform, handle, stories=bool(stories),
                                     highlights=bool(highlights), posts=bool(posts),
                                     transcribe=bool(transcribe), interval_hours=interval_hours)
            # Erster Abruf: alle aktuell sichtbaren Stories (+ gewählte Inhalte)
            social.enqueue_check(conn, aid)
            # Optional: Archiv nachladen
            if history in ("since", "all") or history_highlights:
                if history == "since" and not history_since:
                    raise ValueError("Bitte ein Datum für „bisherige Beiträge ab“ angeben")
                social.enqueue_backfill(
                    conn, aid, posts=history in ("since", "all"),
                    highlights=bool(history_highlights) and not highlights and platform == "instagram",
                    since=history_since if history == "since" else None)
    except ValueError as e:
        return back(f"/p/{pid}/accounts", msg=str(e))
    worker.wake()
    return back(f"/p/{pid}/accounts", msg="Account wird jetzt zum ersten Mal abgerufen …")


def _account_or_404(conn, aid: int):
    return social.get_account(conn, aid) or _404("Account nicht gefunden")


@app.post("/accounts/{aid}/edit")
def edit_account(aid: int, stories: str | None = Form(None), highlights: str | None = Form(None),
                 posts: str | None = Form(None), transcribe: str | None = Form(None),
                 interval_hours: float = Form(3)):
    with db.connection() as conn:
        a = _account_or_404(conn, aid)
        if not (stories or highlights or posts):
            return back(f"/p/{a['project_id']}/accounts", msg="Mindestens eine Inhaltsart auswählen.")
        social.update_account(conn, aid, stories=int(bool(stories)), highlights=int(bool(highlights)),
                              posts=int(bool(posts)), transcribe=int(bool(transcribe)),
                              interval_hours=interval_hours)
    return back(f"/p/{a['project_id']}/accounts", msg="Gespeichert")


@app.post("/accounts/{aid}/backfill")
def account_backfill(aid: int, stories: str | None = Form(None), highlights: str | None = Form(None),
                     posts: str | None = Form(None), posts_mode: str = Form("since"),
                     since: str = Form("")):
    with db.connection() as conn:
        a = _account_or_404(conn, aid)
        try:
            if posts and posts_mode == "since" and not since:
                raise ValueError("Bitte ein Datum angeben oder „alle“ wählen")
            social.enqueue_backfill(conn, aid, stories=bool(stories), highlights=bool(highlights),
                                    posts=bool(posts), since=since if posts_mode == "since" else None)
        except ValueError as e:
            return back(f"/p/{a['project_id']}/accounts", msg=str(e))
    worker.wake()
    return back(f"/p/{a['project_id']}/accounts",
                msg=f"Archiv von @{a['handle']} wird nachgeladen – das kann je nach Umfang dauern.")


@app.post("/accounts/{aid}/{action}")
def account_action(aid: int, action: str):
    with db.connection() as conn:
        a = _account_or_404(conn, aid)
        if action == "check":
            social.enqueue_check(conn, aid)
        elif action == "pause":
            social.update_account(conn, aid, active=0 if a["active"] else 1)
        elif action == "delete":
            social.delete_account(conn, aid)
        else:
            _404()
    worker.wake()
    return back(f"/p/{a['project_id']}/accounts")


# ------------------------------------------------------------ Einstellungen

@app.get("/einstellungen", response_class=HTMLResponse)
def settings(request: Request, msg: str = ""):
    cookies = {p: social.cookie_status(p) for p in social.PLATFORMS}
    with db.connection() as conn:
        ki = ai.settings(conn)
    return render(request, "settings.html", cookies=cookies, msg=msg, cfg=config, ki=ki,
                  ki_ready=ai.configured(ki), ki_presets=ai.PRESETS)


@app.post("/einstellungen/ki")
def save_ai(base_url: str = Form(""), api_key: str = Form(""), model: str = Form(""),
            vision_model: str = Form(""), target_lang: str = Form("Deutsch"),
            clear_key: str | None = Form(None), test: str | None = Form(None)):
    try:
        with db.connection() as conn:
            ai.save_settings(conn, {"base_url": base_url, "api_key": api_key, "model": model,
                                    "vision_model": vision_model, "target_lang": target_lang,
                                    "clear_key": clear_key})
    except ValueError as e:
        return back("/einstellungen", msg=str(e))
    if not test:
        return back("/einstellungen", msg="KI-Anbieter gespeichert")
    try:
        out = ai.translate_lines(["Habitat Insul. Japon."], "Deutsch")
        return back("/einstellungen", msg=f"Verbindung klappt – Testübersetzung: „{out[0]}“")
    except ai.AIError as e:
        return back("/einstellungen", msg=f"Gespeichert, aber der Test schlug fehl: {e}")


@app.post("/einstellungen/cookies/{platform}")
async def upload_cookies(platform: str, file: UploadFile = File(...)):
    try:
        info = social.save_cookies(platform, await file.read())
    except ValueError as e:
        return back("/einstellungen", msg=str(e))
    note = "" if info["session"] else " Achtung: kein Anmelde-Cookie (sessionid) gefunden – war das Konto eingeloggt?"
    return back("/einstellungen", msg=f"Cookies für {social.PLATFORMS[platform]} gespeichert.{note}")


@app.post("/einstellungen/cookies/{platform}/delete")
def remove_cookies(platform: str):
    if platform in social.PLATFORMS:
        social.delete_cookies(platform)
    return back("/einstellungen", msg="Cookies gelöscht")


# ------------------------------------------------------------ Quellen anlegen

@app.post("/p/{pid}/sources/url")
def add_url(pid: int, url: str = Form(...), mode: str = Form("auto"),
            event_date: str = Form(""), tags: str = Form(""),
            whisper_model: str = Form(""), use_subtitles: str | None = Form(None),
            options_shown: str = Form("")):
    url = url.strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    as_media = mode == "media" or (mode == "auto" and looks_like_media(url))
    try:
        with db.connection() as conn:
            sid = repo.create_source(conn, pid, "video" if as_media else "web", url=url,
                                     event_date=event_date or None, state="wartet")
            if tags:
                repo.set_source_tags(conn, sid, tags)
            # Ohne aufgeklappte Optionen (Bookmarklet, alte Formulare) gilt: Untertitel nutzen
            subs = use_subtitles if options_shown else "1"
            repo.enqueue_job(conn, sid, "media" if as_media else "web",
                             _job_options(whisper_model, subs))
    except ValueError as e:
        return back(f"/p/{pid}", msg=str(e))
    worker.wake()
    return back(f"/p/{pid}")


@app.post("/p/{pid}/sources/upload")
async def add_upload(pid: int, files: list[UploadFile] = File(...),
                     event_date: str = Form(""), tags: str = Form(""),
                     whisper_model: str = Form("")):
    created = []
    for up in files:
        if not up.filename:
            continue
        kind = kind_for(up.filename, up.content_type)
        with db.connection() as conn:
            sid = repo.create_source(conn, pid, kind, title=Path(up.filename).stem,
                                     mime_type=up.content_type, event_date=event_date or None,
                                     state="wartet")
            if tags:
                repo.set_source_tags(conn, sid, tags)
        folder = repo.source_dir(sid)
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.\-]+", "_", up.filename)[-120:] or "datei"
        dest = folder / safe
        with open(dest, "wb") as out:
            while chunk := await up.read(1 << 20):
                out.write(chunk)
        with db.connection() as conn:
            repo.update_source(conn, sid, snapshot_path=str(dest.relative_to(config.FILES_DIR)))
            repo.enqueue_job(conn, sid, "file", _job_options(whisper_model))
        created.append(sid)
    worker.wake()
    if len(created) == 1:
        return back(f"/s/{created[0]}")
    return back(f"/p/{pid}")


@app.post("/p/{pid}/sources/note")
def add_note(pid: int, title: str = Form(...), text: str = Form(""),
             event_date: str = Form(""), tags: str = Form("")):
    try:
        with db.connection() as conn:
            sid = repo.create_source(conn, pid, "note", title=title.strip(), text=text,
                                     event_date=event_date or None)
            if tags:
                repo.set_source_tags(conn, sid, tags)
    except ValueError as e:
        return back(f"/p/{pid}", msg=str(e))
    return back(f"/s/{sid}")


def _scan_options(mode: str, langs: list[str], pages: str) -> dict:
    if mode not in scan.MODES:
        mode = "handschrift"
    return {"mode": mode, "langs": [x for x in langs if x in scan.LANGUAGES], "pages": pages.strip()}


async def _save_uploads(sid: int, files: list[UploadFile]) -> list[str]:
    folder = repo.source_dir(sid) / "original"
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    def natural(f):  # „seite2“ vor „seite10“
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", f.filename)]

    for up in sorted((f for f in files if f and f.filename), key=natural):
        safe = re.sub(r"[^\w.\-]+", "_", Path(up.filename).name)[-120:] or "datei"
        dest = folder / safe
        n = 1
        while dest.exists():
            dest = folder / f"{dest.stem}-{n}{dest.suffix}"
            n += 1
        with open(dest, "wb") as out:
            while chunk := await up.read(1 << 20):
                out.write(chunk)
        if dest.suffix.lower() not in IMAGE_EXT | {".pdf"}:
            dest.unlink()
            raise ValueError(f"{up.filename}: nur Bilder (JPG, PNG, TIFF …) oder PDF möglich")
        saved.append(str(dest.relative_to(config.FILES_DIR)))
    return saved


@app.post("/p/{pid}/sources/scan")
async def add_scan(pid: int, files: list[UploadFile] = File(default=[]), url: str = Form(""),
                   title: str = Form(""), mode: str = Form("handschrift"),
                   langs: list[str] = Form(default=[]), pages: str = Form(""),
                   ocr_pages: str = Form(""), event_date: str = Form(""), tags: str = Form("")):
    """Scan, Foto oder Handschrift anlegen – aus Dateien, Bild-/PDF-Link oder IIIF-Manifest."""
    url = url.strip()
    has_files = any(f and f.filename for f in files)
    if not has_files and not url:
        return back(f"/p/{pid}", msg="Bitte Dateien auswählen oder eine Adresse angeben.")
    opts = _scan_options(mode, langs, pages)
    if ocr_pages.strip():
        opts["ocr_pages"] = ocr_pages.strip()
    try:
        for spec in (pages, ocr_pages):
            if spec.strip():
                parse_ranges(spec, 10_000)
        with db.connection() as conn:
            sid = repo.create_source(
                conn, pid, "scan", title=title.strip() or (Path(files[0].filename).stem if has_files else ""),
                url=url or None, event_date=event_date or None, state="wartet", scan_mode=opts["mode"],
                language=",".join(opts["langs"]))
            if tags:
                repo.set_source_tags(conn, sid, tags)
        try:
            if has_files:
                opts["files"] = await _save_uploads(sid, files)
        except ValueError:
            with db.connection() as conn:
                repo.delete_source(conn, sid)
            raise
        if url:
            if not re.match(r"^https?://", url):
                raise ValueError("Die Adresse muss mit http:// oder https:// beginnen")
            opts["iiif" if _looks_like_iiif(url) else "url"] = url
        with db.connection() as conn:
            repo.enqueue_job(conn, sid, "scan_import", opts)
    except ValueError as e:
        return back(f"/p/{pid}", msg=str(e))
    worker.wake()
    return back(f"/s/{sid}")


def _looks_like_iiif(url: str) -> bool:
    u = url.lower().split("?")[0]
    return u.endswith(("manifest", "manifest.json", "/manifest/")) or "/iiif/" in u and not u.endswith(
        tuple(IMAGE_EXT) + (".pdf",))


@app.post("/s/{sid}/scan/pages")
async def add_scan_pages(sid: int, files: list[UploadFile] = File(default=[]), url: str = Form(""),
                         pages: str = Form(""), recognize: str | None = Form(None),
                         ocr_pages: str = Form("")):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
    opts = _scan_options(s["scan_mode"] if recognize else "ohne",
                         (s["language"] or "").split(","), pages)
    if ocr_pages.strip():
        opts["ocr_pages"] = ocr_pages.strip()
    try:
        if ocr_pages.strip():
            parse_ranges(ocr_pages, 10_000)
        if any(f and f.filename for f in files):
            opts["files"] = await _save_uploads(sid, files)
        url = url.strip()
        if url:
            opts["iiif" if _looks_like_iiif(url) else "url"] = url
        if not opts.get("files") and not url:
            raise ValueError("Bitte Dateien auswählen oder eine Adresse angeben.")
        with db.connection() as conn:
            repo.enqueue_job(conn, sid, "scan_import", opts)
    except ValueError as e:
        return back(f"/s/{sid}", msg=str(e))
    worker.wake()
    return back(f"/s/{sid}")


@app.post("/s/{sid}/scan/recognize")
def scan_recognize(sid: int, mode: str = Form("handschrift"), langs: list[str] = Form(default=[]),
                   page_id: int | None = Form(None), page_ids: list[int] = Form(default=[]),
                   pages: str = Form(""), force: str | None = Form(None), view: str = Form("")):
    with db.connection() as conn:
        repo.get_source(conn, sid) or _404()
        opts = _scan_options(mode, langs, "")
        opts.pop("pages")
        try:
            ids = list(page_ids) + ([page_id] if page_id else [])
            if pages.strip():
                ids += scan.page_ids_for(conn, sid, pages)
                if not ids:
                    raise ValueError("Diese Seiten gibt es nicht")
        except ValueError as e:
            return back(f"/s/{sid}", msg=str(e), view=view)
        if ids:
            opts["page_ids"] = ids
        opts["force"] = bool(force)
        if opts["mode"] == "ohne":
            return back(f"/s/{sid}", msg="Bitte Druck oder Handschrift wählen.", view=view)
        repo.update_source(conn, sid, scan_mode=opts["mode"],
                           **({"language": ",".join(opts["langs"])} if opts["langs"] else {}))
        repo.enqueue_job(conn, sid, "scan_ocr", opts)
    worker.wake()
    return back(f"/s/{sid}", view=view)


# Seitenübersicht: mehrere Seiten auf einmal bearbeiten
@app.post("/s/{sid}/scan/pages/action")
def scan_pages_action(sid: int, action: str = Form(...), page_ids: list[int] = Form(default=[]),
                      overwrite: str | None = Form(None), only_empty: str | None = Form(None)):
    with db.connection() as conn:
        repo.get_source(conn, sid) or _404()
        valid = {p["id"] for p in scan.pages(conn, sid)}
        ids = [i for i in page_ids if i in valid]
        if not ids:
            return back(f"/s/{sid}", msg="Bitte zuerst Seiten auswählen.", view="seiten")
        if action == "entfernen":
            for pid in ids:
                scan.delete_page(conn, pid)
            return back(f"/s/{sid}", msg=f"{len(ids)} Seite(n) entfernt.", view="seiten")
        if action in ("übersetzen", "ki-lesen") and not ai.configured(ai.settings(conn)):
            return back(f"/s/{sid}", msg="Dafür zuerst unter Einstellungen einen KI-Anbieter eintragen.",
                        view="seiten")
        if action == "übersetzen":
            repo.enqueue_job(conn, sid, "ki_translate", {"page_ids": ids, "overwrite": bool(overwrite)})
        elif action == "ki-lesen":
            repo.enqueue_job(conn, sid, "ki_read", {"page_ids": ids, "only_empty": bool(only_empty)})
        else:
            return back(f"/s/{sid}", msg="Aktion nicht möglich.", view="seiten")
    worker.wake()
    return back(f"/s/{sid}", view="seiten")


@app.post("/s/{sid}/scan/translate")
def scan_translate(sid: int, pages: str = Form(""), overwrite: str | None = Form(None),
                   target: str = Form("")):
    with db.connection() as conn:
        repo.get_source(conn, sid) or _404()
        if not ai.configured(ai.settings(conn)):
            return back(f"/s/{sid}", msg="Dafür zuerst unter Einstellungen einen KI-Anbieter eintragen.")
        opts: dict = {"overwrite": bool(overwrite)}
        if target.strip():
            opts["target"] = target.strip()
        try:
            if pages.strip():
                opts["page_ids"] = scan.page_ids_for(conn, sid, pages) or [-1]
        except ValueError as e:
            return back(f"/s/{sid}", msg=str(e))
        repo.enqueue_job(conn, sid, "ki_translate", opts)
    worker.wake()
    return back(f"/s/{sid}", view="uebersetzung")


@app.get("/s/{sid}/thumb/{page_id}")
def scan_thumb(sid: int, page_id: int):
    """Kleine Vorschau einer Seite (wird beim ersten Abruf erzeugt)."""
    from PIL import Image

    with db.connection() as conn:
        p = scan.get_page(conn, page_id)
    if p is None or p["source_id"] != sid:
        _404()
    src = _safe_file(p["path"])
    dest = repo.source_dir(sid) / "vorschau" / f"{page_id}.jpg"
    if not dest.exists() or dest.stat().st_mtime < src.stat().st_mtime:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            im.thumbnail((360, 520))
            (im if im.mode in ("RGB", "L") else im.convert("RGB")).save(dest, "JPEG", quality=80)
    return FileResponse(dest, headers={"Cache-Control": "max-age=3600"})


@app.post("/s/{sid}/scan/page/{page_id}")
def scan_page_edit(sid: int, page_id: int, label: str = Form(""), delete: str | None = Form(None)):
    with db.connection() as conn:
        p = scan.get_page(conn, page_id)
        if p is None or p["source_id"] != sid:
            _404()
        if delete:
            scan.delete_page(conn, page_id)
        else:
            scan.update_page(conn, page_id, label=label.strip())
            repo.reindex_source(conn, sid)
    return back(f"/s/{sid}", view="faksimile")


@app.get("/s/{sid}/transkription.txt")
def scan_text(sid: int, uebersetzung: int = 0):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        text = scan.plain_text(conn, sid, translation=bool(uebersetzung))
    name = re.sub(r"[^\w\-]+", "_", s["title"] or "transkription").strip("_") or "transkription"
    if uebersetzung:
        name += "_mit_Uebersetzung"
    return PlainTextResponse(text, headers={"Content-Disposition": f'attachment; filename="{name}.txt"'})


@app.get("/s/{sid}/page.xml")
def scan_page_xml(sid: int):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        xml = scan.page_xml(conn, sid)
    name = re.sub(r"[^\w\-]+", "_", s["title"] or "seiten").strip("_") or "seiten"
    return Response(xml, media_type="application/xml",
                    headers={"Content-Disposition": f'attachment; filename="{name}.page.xml"'})


@app.get("/p/{pid}/vergleich", response_class=HTMLResponse)
def compare(request: Request, pid: int, r: list[int] = Query(default=[]), height: int = 140):
    """Bildausschnitte (z. B. Handschriften auf Etiketten und in Briefen) nebeneinander."""
    with db.connection() as conn:
        ctx = _project_ctx(conn, pid)
        all_regions = scan.regions(conn, project_id=pid)
    chosen = [x for i in r for x in all_regions if x["id"] == i]
    return render(request, "compare.html", tab="compare", regions=all_regions, chosen=chosen,
                  selected={x["id"] for x in chosen}, height=max(40, min(height, 600)), **ctx)


# Schnell-Erfassung (Bookmarklet / Teilen-Menü)
@app.get("/add", response_class=HTMLResponse)
def quick_add(request: Request, url: str = "", title: str = "", text: str = ""):
    if not url and text:  # Android-Teilen liefert die URL oft im Text
        m = re.search(r"https?://\S+", text)
        url = m.group(0) if m else ""
    with db.connection() as conn:
        projects = repo.list_projects(conn)
    return render(request, "quick_add.html", url=url, title=title, projects=projects)


@app.post("/add")
def quick_add_post(url: str = Form(...), project_id: str = Form(""), new_project: str = Form(""),
                   mode: str = Form("auto"), tags: str = Form("")):
    with db.connection() as conn:
        pid = repo.create_project(conn, new_project) if new_project.strip() else int(project_id)
    return add_url(pid, url=url, mode=mode, event_date="", tags=tags, whisper_model="",
                   use_subtitles="1", options_shown="")


# ------------------------------------------------------------ Quelle ansehen

@app.get("/s/{sid}", response_class=HTMLResponse)
def source(request: Request, sid: int, t: float | None = None, h: int | None = None, msg: str = "",
           view: str = "", line: int | None = None):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404("Quelle nicht gefunden")
        p = repo.get_project(conn, s["project_id"])
        segments = repo.get_segments(conn, sid)
        hls, orphans = resolve_highlights(s["text"], repo.list_highlights(conn, sid))
        htags = repo.highlight_tags(conn, [x["id"] for x in hls + orphans])
        tags = repo.source_tags(conn, [sid])[sid]
        jobs = repo.source_jobs(conn, sid)
        active = repo.active_job(conn, sid)
        versions = evidence.list_versions(conn, sid)
        varts = evidence.artifacts_by_version(conn, sid)
        sc = None
        if s["kind"] == "scan":
            sc = {"pages": scan.pages(conn, sid), "lines": scan.lines_by_page(conn, sid),
                  "regions": scan.regions(conn, source_id=sid), "stats": scan.stats(conn, sid),
                  "translation": scan.translation_pages(conn, sid)}
            for x in hls:
                x["cite"] = scan.cite(scan.locate(conn, sid, x["start_offset"]))
        ki = ai.settings(conn)
        th_choices = theses.choices(conn, s["project_id"])
        hl_theses = theses.for_highlights(conn, [x["id"] for x in hls])
    latest_arts = {a["kind"]: a for v in reversed(versions) for a in varts.get(v["id"], [])}
    blocks = render_blocks(s["text"], hls, segments)
    if sc is not None:
        # Lesefassung: Seitenwechsel markieren, jede Zeile kennt ihre Stelle im Bild
        by_off = {ln["char_offset"]: ln for lns in sc["lines"].values() for ln in lns
                  if ln["char_offset"] is not None}
        labels = {pg["id"]: pg["label"] or f"Seite {pg['n']}" for pg in sc["pages"]}
        last = None
        for b in blocks:
            ln = by_off.get(b["offset"])
            if ln:
                b["line"] = ln
                if ln["page_id"] != last:
                    b["page_head"] = labels.get(ln["page_id"])
                    last = ln["page_id"]
        if view not in ("zeilen", "lesen", "uebersetzung", "faksimile", "seiten"):
            st = sc["stats"]
            view = "zeilen" if st["lines"] else ("seiten" if st["pages"] > 3 else "faksimile")
    return render(request, "source.html", s=s, project=p, blocks=blocks, highlights=hls,
                  orphans=orphans, htags=htags, tags=tags, jobs=jobs, segments=segments, active=active,
                  versions=versions, varts=varts, latest_arts=latest_arts,
                  start_time=t, focus=h, msg=msg, sc=sc, view=view, focus_line=line,
                  ki_ready=ai.configured(ki), ki_desc=ai.describe(ki), ki_target=ki["target_lang"],
                  th_choices=th_choices, hl_theses=hl_theses)


@app.get("/s/{sid}/state")
def source_state(sid: int):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        job = repo.active_job(conn, sid)
    out = {"state": s["state"], "error": s["error"]}
    if job is not None:
        out.update(job=job["type"], job_status=job["status"], note=job["note"],
                   progress=job["progress"], eta=job["eta"], eta_text=_eta(job["eta"]),
                   cancelling=bool(job["cancel"]))
    return out


@app.post("/s/{sid}/edit")
def edit_source(sid: int, title: str = Form(""), url: str = Form(""), author: str = Form(""),
                site_name: str = Form(""), published_at: str = Form(""), event_date: str = Form(""),
                event_date_end: str = Form(""), status: str = Form("neu"),
                credibility: str = Form(""), notes: str = Form(""), description: str = Form(""),
                tags: str = Form("")):
    try:
        with db.connection() as conn:
            repo.update_source(
                conn, sid, title=title.strip(), url=url.strip() or None, author=author.strip(),
                site_name=site_name.strip(), published_at=published_at, event_date=event_date,
                event_date_end=event_date_end, status=status, credibility=credibility,
                notes=notes, description=description,
            )
            repo.set_source_tags(conn, sid, tags)
    except ValueError as e:
        return back(f"/s/{sid}", msg=str(e))
    return back(f"/s/{sid}", msg="Gespeichert")


@app.post("/s/{sid}/text")
def edit_text(sid: int, text: str = Form("")):
    """Text einer Notiz bearbeiten (Markierungen werden neu verortet)."""
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        if s["kind"] != "note":
            return back(f"/s/{sid}", msg="Nur Notizen sind direkt bearbeitbar.")
        repo.update_source(conn, sid, text=text.replace("\r\n", "\n"))
    return back(f"/s/{sid}")


@app.post("/s/{sid}/delete")
def delete_source(sid: int):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        repo.delete_source(conn, sid)
    return back(f"/p/{s['project_id']}")


@app.post("/s/{sid}/run/{action}")
def rerun(sid: int, action: str, whisper_model: str = Form("")):
    """Abruf wiederholen, als Medium laden, neu transkribieren oder abbrechen."""
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        if action == "retry" and s["kind"] == "scan":
            last = conn.execute(
                """SELECT type, options FROM jobs WHERE source_id = ? AND type IN ('scan_import', 'scan_ocr')
                   AND status = 'failed' ORDER BY id DESC LIMIT 1""", (sid,)).fetchone()
            if last is None:
                return back(f"/s/{sid}", msg="Nichts zu wiederholen.")
            import json
            repo.enqueue_job(conn, sid, last["type"], json.loads(last["options"] or "{}"))
        elif action == "retry":
            job = {"web": "web", "video": "media", "audio": "media"}.get(s["kind"], "file")
            if job == "media" and not s["url"]:
                job = "file"
            if job == "file" and not s["snapshot_path"]:
                return back(f"/s/{sid}", msg="Keine Datei vorhanden.")
            repo.enqueue_job(conn, sid, job, _job_options(whisper_model))
        elif action == "media" and s["url"]:
            repo.enqueue_job(conn, sid, "media", _job_options(whisper_model))
        elif action == "transcribe" and s["media_path"]:
            repo.enqueue_job(conn, sid, "transcribe", _job_options(whisper_model, force_whisper=True))
        elif action == "cancel":
            repo.request_cancel(conn, sid)
        elif action == "recheck" and s["url"] and s["kind"] == "web":
            repo.enqueue_job(conn, sid, "recheck", {"force": True})
        elif action == "archive" and s["url"]:
            repo.enqueue_job(conn, sid, "archive")
        else:
            return back(f"/s/{sid}", msg="Aktion nicht möglich.")
    worker.wake()
    return back(f"/s/{sid}")


@app.post("/s/{sid}/watch")
def watch(sid: int, hours: int = Form(0)):
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        if hours and not s["url"]:
            return back(f"/s/{sid}", msg="Nur Quellen mit URL können überwacht werden.")
        set_watch(conn, sid, hours if hours in WATCH_CHOICES and hours > 0 else None)
    return back(f"/s/{sid}", msg="Überwachung " + ("eingeschaltet" if hours else "ausgeschaltet"))


@app.get("/s/{sid}/v/{n}", response_class=HTMLResponse)
def version(request: Request, sid: int, n: int, msg: str = ""):
    """Eine Fassung ansehen – mit Unterschieden zur vorherigen."""
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
        v = evidence.get_version_n(conn, sid, n) or _404("Fassung nicht gefunden")
        p = repo.get_project(conn, s["project_id"])
        prev = conn.execute(
            """SELECT * FROM versions WHERE source_id = ? AND n < ? AND text_hash IS NOT NULL
               ORDER BY n DESC LIMIT 1""", (sid, n)).fetchone()
        arts = evidence.artifacts_for(conn, v["id"])
        total = conn.execute("SELECT MAX(n) FROM versions WHERE source_id = ?", (sid,)).fetchone()[0]
        if s["watch_alert"] and n == total:
            conn.execute("UPDATE sources SET watch_alert = 0 WHERE id = ?", (sid,))
    blocks, stats = diff_blocks(prev["text"] or "", v["text"] or "") if prev and v["text"] is not None else ([], None)
    return render(request, "version.html", s=s, v=v, prev=prev, arts=arts, project=p,
                  blocks=blocks, stats=stats, total=total, msg=msg)


@app.post("/s/{sid}/v/{n}/seal")
def reseal(sid: int, n: int):
    with db.connection() as conn:
        v = evidence.get_version_n(conn, sid, n) or _404()
        repo.enqueue_job(conn, sid, "seal", {"version_id": v["id"]})
    worker.wake()
    return back(f"/s/{sid}/v/{n}", msg="Zeitstempel wird angefordert …")


@app.get("/s/{sid}/v/{n}/nachweis.zip")
def evidence_zip(sid: int, n: int):
    with db.connection() as conn:
        v = evidence.get_version_n(conn, sid, n) or _404()
        name, data = evidence.evidence_zip(conn, v["id"])
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/a/{aid}")
def artifact(aid: int, download: int = 0):
    """Gesicherte Datei ausliefern. HTML nur in einer Sandbox ohne Skripte."""
    with db.connection() as conn:
        a = conn.execute("SELECT * FROM artifacts WHERE id = ?", (aid,)).fetchone() or _404()
    path = _safe_file(a["path"])
    headers = _sandbox_headers(a["mime"] or path.name)
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
    return FileResponse(path, headers=headers, media_type=a["mime"] or None)


@app.get("/s/{sid}/snapshot")
def snapshot(sid: int):
    """Gesichertes Original anzeigen. HTML läuft in einer Sandbox ohne Skripte."""
    with db.connection() as conn:
        s = repo.get_source(conn, sid) or _404()
    if not s["snapshot_path"]:
        _404("Kein Original gesichert")
    path = _safe_file(s["snapshot_path"])
    return FileResponse(path, headers=_sandbox_headers(s["mime_type"] or path.name),
                        media_type=s["mime_type"] or None)


@app.get("/files/{rel:path}")
def files(rel: str):
    path = _safe_file(rel)
    return FileResponse(path, headers=_sandbox_headers(path.name))


def _sandbox_headers(mime_or_name: str) -> dict:
    """Gesicherte Webseiten dürfen kein JavaScript ausführen (Sandbox).

    PDFs und Bilder bekommen keine Sandbox, sonst zeigt der Browser sie nicht an.
    """
    m = (mime_or_name or "").lower()
    if "html" in m or m.endswith((".htm", ".svg")) or "svg" in m or "xml" in m:
        return {"Content-Security-Policy": "sandbox; default-src 'none'; img-src * data:; "
                                           "style-src * 'unsafe-inline'; font-src * data:"}
    return {"X-Content-Type-Options": "nosniff"}


def _safe_file(rel: str) -> Path:
    root = config.FILES_DIR.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        _404("Datei nicht gefunden")
    return path


# ------------------------------------------------------------ Markierungen (JSON)

class HighlightIn(BaseModel):
    source_id: int
    start: int
    end: int
    note: str = ""
    color: str = "gelb"
    tags: str = ""
    event_date: str | None = None


class HighlightPatch(BaseModel):
    note: str | None = None
    color: str | None = None
    tags: str | None = None
    event_date: str | None = None


@app.post("/api/highlights")
def api_add_highlight(body: HighlightIn):
    try:
        with db.connection() as conn:
            hid = repo.add_highlight(conn, body.source_id, body.start, body.end, body.note,
                                     body.color, body.tags, body.event_date)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"id": hid}


@app.patch("/api/highlights/{hid}")
def api_patch_highlight(hid: int, body: HighlightPatch):
    try:
        with db.connection() as conn:
            repo.update_highlight(conn, hid, **body.model_dump(exclude_unset=True))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True}


@app.delete("/api/highlights/{hid}")
def api_delete_highlight(hid: int):
    with db.connection() as conn:
        repo.delete_highlight(conn, hid)
    return {"ok": True}


# ------------------------------------------------------------ Scans (JSON)

class BoxIn(BaseModel):
    page_id: int
    x: float
    y: float
    w: float
    h: float
    text: str = ""
    label: str = ""
    note: str = ""


class LinePatch(BaseModel):
    text: str | None = None
    status: str | None = None
    uncertain: bool | None = None
    translation: str | None = None


class RegionPatch(BaseModel):
    label: str | None = None
    note: str | None = None


def _json_error(e: Exception):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/scan/lines")
def api_add_line(body: BoxIn):
    try:
        with db.connection() as conn:
            lid = scan.add_line(conn, body.page_id, body.x, body.y, body.w, body.h, body.text)
    except ValueError as e:
        return _json_error(e)
    return {"id": lid}


@app.patch("/api/scan/lines/{lid}")
def api_patch_line(lid: int, body: LinePatch):
    try:
        with db.connection() as conn:
            ln = scan.update_line(conn, lid, **body.model_dump(exclude_unset=True))
    except ValueError as e:
        return _json_error(e)
    return {"id": ln["id"], "text": ln["text"], "status": ln["status"], "uncertain": bool(ln["uncertain"]),
            "origin": ln["origin"], "translation": ln["translation"] or "",
            "translation_origin": ln["translation_origin"]}


class LinesBulk(BaseModel):
    ids: list[int]
    action: str
    langs: list[str] = []


@app.post("/api/scan/{sid}/lines/bulk")
def api_lines_bulk(sid: int, body: LinesBulk):
    """Mehrere Zeilen auf einmal: Status, unsicher, löschen – oder neu lesen / übersetzen (Hintergrund)."""
    try:
        with db.connection() as conn:
            if repo.get_source(conn, sid) is None:
                raise ValueError("Quelle nicht gefunden")
            ids = [ln["id"] for ln in scan.select_lines(conn, sid, body.ids)] if body.ids else []
            if not ids:
                raise ValueError("Keine Zeilen ausgewählt")
            if body.action in ("neu-lesen", "ki-lesen", "übersetzen"):
                if body.action != "neu-lesen" and not ai.configured(ai.settings(conn)):
                    raise ValueError("Dafür zuerst unter Einstellungen einen KI-Anbieter eintragen")
                job = {"neu-lesen": "scan_reread", "ki-lesen": "ki_read", "übersetzen": "ki_translate"}[body.action]
                opts: dict = {"line_ids": ids}
                if job == "scan_reread":
                    opts["langs"] = [x for x in body.langs if x in scan.LANGUAGES] or ["eng"]
                if job in ("scan_reread", "ki_read"):
                    opts["include_checked"] = True  # ausdrücklich ausgewählt
                repo.enqueue_job(conn, sid, job, opts)
                worker.wake()
                return {"ok": True, "count": len(ids), "job": job}
            n = scan.bulk(conn, sid, ids, body.action)
    except ValueError as e:
        return _json_error(e)
    return {"ok": True, "count": n}


@app.delete("/api/scan/lines/{lid}")
def api_delete_line(lid: int):
    with db.connection() as conn:
        scan.delete_line(conn, lid)
    return {"ok": True}


@app.post("/api/scan/regions")
def api_add_region(body: BoxIn):
    try:
        with db.connection() as conn:
            rid = scan.add_region(conn, body.page_id, body.x, body.y, body.w, body.h, body.label, body.note)
    except ValueError as e:
        return _json_error(e)
    return {"id": rid}


@app.patch("/api/scan/regions/{rid}")
def api_patch_region(rid: int, body: RegionPatch):
    with db.connection() as conn:
        scan.update_region(conn, rid, **body.model_dump(exclude_unset=True))
    return {"ok": True}


@app.delete("/api/scan/regions/{rid}")
def api_delete_region(rid: int):
    with db.connection() as conn:
        scan.delete_region(conn, rid)
    return {"ok": True}


# ------------------------------------------------------------ Thesen & Indizienkette

@app.get("/p/{pid}/thesen", response_class=HTMLResponse)
def project_theses(request: Request, pid: int, msg: str = "", neu: str = "", nach: int | None = None,
                   vor: int | None = None):
    with db.connection() as conn:
        ctx = _project_ctx(conn, pid)
        data = theses.load(conn, pid)
        hls = repo.project_highlights(conn, pid)
        regions = scan.regions(conn, project_id=pid)
        sources = repo.list_sources(conn, pid, order="title")
        cites = {}
        for h in hls:
            if h["source_kind"] == "scan":
                cites[h["id"]] = scan.cite(scan.locate(conn, h["source_id"], h["start_offset"]))
    by_source: dict = {}
    for h in sorted(hls, key=lambda h: ((h["source_title"] or "").lower(), h["start_offset"])):
        by_source.setdefault(h["source_title"] or "Ohne Titel", []).append(h)
    return render(request, "theses.html", tab="theses", items=data["items"], chain=theses.layout(data["items"]),
                  hl_by_source=by_source, cites=cites, regions=regions, sources=sources, msg=msg,
                  preset={"kind": neu, "after": nach, "before": vor}, **ctx)


def _thesis_or_404(conn, tid: int):
    return theses.get(conn, tid) or _404("Aussage nicht gefunden")


def _to_thesis(pid: int, tid: int | None = None, msg: str = "") -> RedirectResponse:
    url = f"/p/{pid}/thesen" + (("?" + urlencode({"msg": msg})) if msg else "")
    return RedirectResponse(url + (f"#t-{tid}" if tid else ""), status_code=303)


@app.post("/p/{pid}/thesen")
def create_thesis(pid: int, kind: str = Form("hypothese"), title: str = Form(""), body: str = Form(""),
                  date: str = Form(""), status: str = Form(""), after: list[str] = Form(default=[]),
                  before: list[str] = Form(default=[])):
    try:
        with db.connection() as conn:
            _project_ctx(conn, pid)
            tid = theses.create(conn, pid, kind, title, body, status, date,
                                after=[int(x) for x in after if x], before=[int(x) for x in before if x])
    except ValueError as e:
        return _to_thesis(pid, msg=str(e))
    return _to_thesis(pid, tid)


@app.post("/thesen/{tid}/edit")
def edit_thesis(tid: int, kind: str = Form(None), title: str = Form(None), body: str = Form(None),
                date: str = Form(None), status: str = Form(None)):
    with db.connection() as conn:
        t = _thesis_or_404(conn, tid)
        try:
            theses.update(conn, tid, kind=kind, title=title, body=body, date=date, status=status)
        except ValueError as e:
            return _to_thesis(t["project_id"], tid, str(e))
    return _to_thesis(t["project_id"], tid)


@app.post("/thesen/{tid}/delete")
def delete_thesis(tid: int):
    with db.connection() as conn:
        t = _thesis_or_404(conn, tid)
        theses.delete(conn, tid)
    return _to_thesis(t["project_id"])


@app.post("/thesen/{tid}/link")
def link_thesis(tid: int, after: str = Form(""), before: str = Form(""), remove: str | None = Form(None)):
    """after = diese Aussage führt zu …; before = diese Aussage folgt auf …"""
    with db.connection() as conn:
        t = _thesis_or_404(conn, tid)
        try:
            for other, forward in ((after, True), (before, False)):
                if not other:
                    continue
                a, b = (tid, int(other)) if forward else (int(other), tid)
                if remove:
                    theses.unlink(conn, a, b)
                else:
                    theses.link(conn, a, b)
        except ValueError as e:
            return _to_thesis(t["project_id"], tid, str(e))
    return _to_thesis(t["project_id"], tid)


@app.post("/thesen/{tid}/belege")
def add_thesis_evidence(tid: int, stance: str = Form("dafür"), ref: str = Form(""), note: str = Form("")):
    """ref: h<ID> (Markierung), r<ID> (Bildausschnitt) oder s<ID> (Quelle)."""
    with db.connection() as conn:
        t = _thesis_or_404(conn, tid)
        kw = {}
        if ref[:1] in ("h", "r", "s") and ref[1:].isdigit():
            kw = {{"h": "highlight_id", "r": "region_id", "s": "source_id"}[ref[0]]: int(ref[1:])}
        try:
            theses.add_evidence(conn, tid, stance, note=note, **kw)
        except ValueError as e:
            return _to_thesis(t["project_id"], tid, str(e))
    return _to_thesis(t["project_id"], tid)


@app.post("/thesen/belege/{eid}")
def edit_thesis_evidence(eid: int, stance: str = Form(None), note: str = Form(None),
                         delete: str | None = Form(None)):
    with db.connection() as conn:
        found = theses.project_of(conn, "thesis_evidence", eid) or _404()
        if delete:
            theses.delete_evidence(conn, eid)
        else:
            try:
                theses.update_evidence(conn, eid, stance, note)
            except ValueError as e:
                return _to_thesis(found[0], found[1], str(e))
    return _to_thesis(*found)


@app.post("/thesen/{tid}/pruefen")
def add_thesis_check(tid: int, text: str = Form("")):
    with db.connection() as conn:
        t = _thesis_or_404(conn, tid)
        try:
            theses.add_check(conn, tid, text)
        except ValueError as e:
            return _to_thesis(t["project_id"], tid, str(e))
    return _to_thesis(t["project_id"], tid)


@app.post("/thesen/pruefen/{cid}")
def edit_thesis_check(cid: int, done: str | None = Form(None), result: str = Form(None),
                      delete: str | None = Form(None), toggle: str | None = Form(None)):
    with db.connection() as conn:
        found = theses.project_of(conn, "thesis_checks", cid) or _404()
        if delete:
            theses.delete_check(conn, cid)
        else:
            theses.update_check(conn, cid, done=bool(done) if toggle else None, result=result)
    return _to_thesis(*found)


class EvidenceIn(BaseModel):
    highlight_id: int | None = None
    region_id: int | None = None
    source_id: int | None = None
    stance: str = "dafür"
    note: str = ""


@app.post("/api/thesen/{tid}/belege")
def api_add_thesis_evidence(tid: int, body: EvidenceIn):
    try:
        with db.connection() as conn:
            eid = theses.add_evidence(conn, tid, body.stance, body.highlight_id, body.region_id,
                                      body.source_id, body.note)
    except ValueError as e:
        return _json_error(e)
    return {"id": eid}


# ------------------------------------------------------------ Suche

@app.get("/search", response_class=HTMLResponse)
def search(request: Request, q: str = "", project: int | None = None):
    with db.connection() as conn:
        results = repo.search(conn, q, project) if q.strip() else []
        for r in results:
            params = {}
            if r.get("time") is not None:
                params["t"] = round(r["time"], 2)
            if r["kind"] == "highlight":
                params["h"] = r["ref_id"]
            if r["kind"] == "line":
                params["line"] = r["ref_id"]
            r["href"] = f"/s/{r['source_id']}" + (("?" + urlencode(params)) if params else "") + (
                f"#hl-{r['ref_id']}" if r["kind"] == "highlight" else "")
        projects = repo.list_projects(conn)
        p = repo.get_project(conn, project) if project else None
    return render(request, "search.html", q=q, results=results, projects=projects,
                  project=p, project_id=project)
