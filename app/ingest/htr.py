"""Zeilen auf Seitenbildern finden und lesen.

- Druck: Tesseract (lokal, CPU) liefert Zeilen mit Text und Sicherheit.
- Handschrift: Kraken (lokal, CPU) findet Zeilen samt Grundlinie und Umriss.
  Kraken läuft in einer eigenen Python-Umgebung als Unterprozess (kraken_run.py).
  Ohne Kraken werden Zeilen von Hand auf dem Faksimile gezogen.
- Den Text der Handschrift-Zeilen liest optional ein Kraken-Erkennungsmodell
  (FUNDUS_KRAKEN_MODEL, z. B. McCATMuS). Ohne Modell bleiben die Zeilen leer
  und werden von Hand oder später per KI-Modell befüllt.
"""
from __future__ import annotations

import csv
import io
import logging
import shutil
import subprocess
from pathlib import Path
import json
from typing import Iterator

from .. import config

log = logging.getLogger("fundus.htr")


# ---------------------------------------------------------------- Tesseract

def tesseract_available() -> bool:
    return shutil.which(config.TESSERACT_CMD) is not None


def tesseract_languages() -> set[str]:
    if not tesseract_available():
        return set()
    try:
        out = subprocess.run([config.TESSERACT_CMD, "--list-langs"], capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {x.strip() for x in out.splitlines()[1:] if x.strip()}


def tesseract_lines(image: Path, langs: list[str]) -> list[dict]:
    """Gedruckten Text erkennen. Rückgabe: Zeilen mit box, text, confidence."""
    if not tesseract_available():
        raise RuntimeError("Tesseract ist nicht installiert")
    have = tesseract_languages()
    use = [lang for lang in langs if lang in have] or (["eng"] if "eng" in have else [])
    missing = [lang for lang in langs if lang not in have]
    if missing:
        log.warning("Tesseract-Sprachen fehlen: %s", ", ".join(missing))
    cmd = [config.TESSERACT_CMD, str(image), "stdout", "--psm", "3"]
    if use:
        cmd += ["-l", "+".join(use)]
    cmd.append("tsv")
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=config.OCR_TIMEOUT)
    if res.returncode != 0:
        raise RuntimeError(f"Tesseract: {res.stderr.strip()[:500]}")
    return parse_tesseract_tsv(res.stdout, cjk=any(lang.startswith(("jpn", "chi")) for lang in use))


def parse_tesseract_tsv(tsv: str, cjk: bool = False) -> list[dict]:
    lines: dict[tuple, dict] = {}
    order: list[tuple] = []
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        try:
            level = int(row["level"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (row["page_num"], row["block_num"], row["par_num"], row["line_num"])
        box = tuple(int(row[k]) for k in ("left", "top", "width", "height"))
        if level == 4:
            lines[key] = {"box": box, "words": [], "confs": []}
            order.append(key)
        elif level == 5 and key in lines:
            word = (row.get("text") or "").strip()
            if not word:
                continue
            lines[key]["words"].append(word)
            try:
                conf = float(row["conf"])
                if conf >= 0:
                    lines[key]["confs"].append(conf)
            except (TypeError, ValueError):
                pass
    out = []
    for key in order:
        ln = lines[key]
        if not ln["words"]:
            continue
        text = ("" if cjk else " ").join(ln["words"])
        conf = sum(ln["confs"]) / len(ln["confs"]) / 100 if ln["confs"] else None
        out.append({"box": ln["box"], "text": text, "confidence": conf})
    return out


def line_image(page_path: Path, box: tuple[int, int, int, int], pad: float = 0.25,
               min_height: int = 0, max_width: int = 0):
    """Bildausschnitt einer Zeile (PIL-Bild) mit etwas Rand oben/unten und links/rechts."""
    from PIL import Image

    x, y, w, h = box
    with Image.open(page_path) as im:
        im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
        dy, dx = int(h * pad), int(h * pad * 0.6)
        crop = im.crop((max(0, x - dx), max(0, y - dy), min(im.width, x + w + dx), min(im.height, y + h + dy)))
        crop.load()
    if min_height and crop.height < min_height:
        f = min_height / crop.height
        crop = crop.resize((max(1, int(crop.width * f)), min_height), Image.LANCZOS)
    if max_width and crop.width > max_width:
        f = max_width / crop.width
        crop = crop.resize((max_width, max(1, int(crop.height * f))), Image.LANCZOS)
    return crop


def tesseract_line(image, langs: list[str]) -> tuple[str, float | None]:
    """Eine einzelne Zeile (PIL-Bild) lesen – z. B. mit einer anderen Sprache."""
    import tempfile

    if not tesseract_available():
        raise RuntimeError("Tesseract ist nicht installiert")
    have = tesseract_languages()
    use = [lang for lang in langs if lang in have] or (["eng"] if "eng" in have else [])
    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
        image.save(tmp.name)
        cmd = [config.TESSERACT_CMD, tmp.name, "stdout", "--psm", "7"]
        if use:
            cmd += ["-l", "+".join(use)]
        cmd.append("tsv")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=config.OCR_TIMEOUT)
    if res.returncode != 0:
        raise RuntimeError(f"Tesseract: {res.stderr.strip()[:500]}")
    found = parse_tesseract_tsv(res.stdout, cjk=any(lang.startswith(("jpn", "chi")) for lang in use))
    if not found:
        return "", None
    text = " ".join(ln["text"] for ln in found)
    confs = [ln["confidence"] for ln in found if ln["confidence"] is not None]
    return text, (sum(confs) / len(confs) if confs else None)


# ---------------------------------------------------------------- Kraken

KRAKEN_SCRIPT = Path(__file__).with_name("kraken_run.py")


def kraken_python() -> str | None:
    """Python-Interpreter mit Kraken: eigene Umgebung (Docker) oder die laufende."""
    if config.KRAKEN_PYTHON and Path(config.KRAKEN_PYTHON).is_file():
        return config.KRAKEN_PYTHON
    import importlib.util
    import sys

    return sys.executable if importlib.util.find_spec("kraken") else None


def kraken_available() -> bool:
    return config.KRAKEN_SEGMENT and kraken_python() is not None


def kraken_model() -> str | None:
    m = config.KRAKEN_MODEL
    return m if m and Path(m).is_file() else None


def kraken_pages(images: list[Path], model: str | None = None) -> Iterator[tuple[Path, list[dict]]]:
    """Seiten nacheinander mit Kraken bearbeiten (ein Prozess für alle Seiten).

    Liefert je Seite (Pfad, Zeilen). Wird der Generator vorzeitig geschlossen
    (z. B. Abbruch), endet auch der Kraken-Prozess.
    """
    py = kraken_python()
    if py is None:
        raise RuntimeError("Kraken ist nicht installiert – Zeilen bitte im Faksimile von Hand ziehen")
    cmd = [py, "-I", str(KRAKEN_SCRIPT)] + (["--model", model] if model else []) + [str(p) for p in images]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        by_path = {str(p): p for p in images}
        for raw in proc.stdout:
            raw = raw.strip()
            if not raw.startswith("{"):
                continue
            msg = json.loads(raw)
            if msg.get("error"):
                raise RuntimeError(f"Kraken ({Path(msg['image']).name}): {msg['error']}")
            yield by_path.get(msg["image"], Path(msg["image"])), _reading_order(msg["lines"])
        if proc.wait() != 0:
            err = (proc.stderr.read() or "").strip().splitlines()
            raise RuntimeError("Kraken: " + (err[-1] if err else f"Rückgabewert {proc.returncode}"))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def kraken_engine_name(model: str | None) -> str:
    return f"Kraken + {Path(model).stem}" if model else "Kraken (Zeilen)"


def _reading_order(lines: list[dict]) -> list[dict]:
    # Krümel (Punkte, Kleckse) sind keine Zeilen
    lines = [ln for ln in lines if ln.get("polygon")]
    for ln in lines:
        xs = [p[0] for p in ln["polygon"]]
        ys = [p[1] for p in ln["polygon"]]
        ln["_w"], ln["_h"] = max(xs) - min(xs), max(ys) - min(ys)
    lines = [ln for ln in lines if ln.pop("_w") >= 12 and ln.pop("_h") >= 6]
    for ln in lines:
        xs = [p[0] for p in ln["polygon"]]
        ys = [p[1] for p in ln["polygon"]]
        ln["_box"] = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    ordered = _rows_then_columns([{**ln, "box": ln["_box"]} for ln in lines])
    for ln in ordered:  # Rechteck wird aus dem Umriss berechnet
        ln.pop("box", None)
        ln.pop("_box", None)
    return ordered


# ---------------------------------------------------------------- Lesereihenfolge

def _rows_then_columns(lines: list[dict]) -> list[dict]:
    """Lesereihenfolge: erst Spalten/Blöcke von links nach rechts, darin von oben nach unten.

    Blöcke = Gruppen von Zeilen, die sich waagerecht überlappen (z. B. ein Etikett).
    """
    groups: list[list[dict]] = []
    for ln in sorted(lines, key=lambda l: l["box"][0]):
        x, _, w, _ = ln["box"]
        for g in groups:
            gx0 = min(l["box"][0] for l in g)
            gx1 = max(l["box"][0] + l["box"][2] for l in g)
            if min(gx1, x + w) - max(gx0, x) > 0.3 * min(w, gx1 - gx0):
                g.append(ln)
                break
        else:
            groups.append([ln])
    groups.sort(key=lambda g: min(l["box"][0] for l in g))
    out = []
    for g in groups:
        out += sorted(g, key=lambda l: l["box"][1])
    return out


# ---------------------------------------------------------------- Druck

def tesseract_engine_name(langs: list[str]) -> str:
    return f"Tesseract ({'+'.join(langs) or 'eng'})"
