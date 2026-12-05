"""KI-Anbieter (OpenAI-kompatible Schnittstelle): Übersetzen und Zeilen lesen.

Funktioniert mit allem, was /chat/completions im OpenAI-Format anbietet –
z. B. OpenRouter, OpenAI, Mistral oder lokal Ollama / LM Studio.

Einstellungen kommen aus Umgebungsvariablen (FUNDUS_AI_*) und lassen sich in
der Oberfläche überschreiben (gespeichert in der Datenbank, Tabelle meta).
Es wird nur gesendet, was ausdrücklich angestoßen wird: Zeilentext zum
Übersetzen bzw. das Bild einer Zeile zum Lesen.
"""
from __future__ import annotations

import base64
import json
import re
import sqlite3
from typing import Any

import httpx

from . import config, db

META_KEY = "ai_settings"
FIELDS = ("base_url", "api_key", "model", "vision_model", "target_lang")
PRESETS = {
    "https://openrouter.ai/api/v1": "OpenRouter",
    "https://api.openai.com/v1": "OpenAI",
    "https://api.mistral.ai/v1": "Mistral",
}


class AIError(RuntimeError):
    pass


# ---------------------------------------------------------------- Einstellungen

def settings(conn: sqlite3.Connection | None = None) -> dict[str, str]:
    out = {
        "base_url": config.AI_URL,
        "api_key": config.AI_KEY,
        "model": config.AI_MODEL,
        "vision_model": config.AI_VISION_MODEL,
        "target_lang": config.AI_TARGET_LANG,
    }
    def load(c):
        raw = db.get_meta(c, META_KEY)
        return json.loads(raw) if raw else {}
    try:
        stored = load(conn) if conn is not None else _with_conn(load)
    except (ValueError, sqlite3.Error):
        stored = {}
    for k in FIELDS:
        if stored.get(k):
            out[k] = stored[k]
    out["base_url"] = (out["base_url"] or "").rstrip("/")
    out["vision_model"] = out["vision_model"] or out["model"]
    out["target_lang"] = out["target_lang"] or "Deutsch"
    return out


def _with_conn(fn):
    with db.connection() as conn:
        return fn(conn)


def save_settings(conn: sqlite3.Connection, data: dict[str, str]) -> None:
    raw = db.get_meta(conn, META_KEY)
    cur = json.loads(raw) if raw else {}
    for k in FIELDS:
        if k not in data:
            continue
        v = (data[k] or "").strip()
        if k == "api_key" and not v:
            continue  # leeres Feld = Schlüssel behalten
        cur[k] = v
    if data.get("clear_key"):
        cur["api_key"] = ""
    if cur.get("base_url") and not re.match(r"^https?://", cur["base_url"]):
        raise ValueError("Die Adresse muss mit http:// oder https:// beginnen")
    db.set_meta(conn, META_KEY, json.dumps(cur))


def configured(s: dict | None = None) -> bool:
    s = s or settings()
    return bool(s["base_url"] and s["model"])


def describe(s: dict | None = None) -> str:
    s = s or settings()
    if not configured(s):
        return ""
    host = re.sub(r"^https?://", "", s["base_url"]).split("/")[0]
    return f"{s['model']} über {host}"


# ---------------------------------------------------------------- Anfrage

def chat(messages: list[dict], model: str | None = None, s: dict | None = None,
         max_tokens: int = 4000) -> str:
    s = s or settings()
    if not configured(s):
        raise AIError("Kein KI-Anbieter eingerichtet (Einstellungen → KI-Anbieter)")
    headers = {"Content-Type": "application/json"}
    if s["api_key"]:
        headers["Authorization"] = f"Bearer {s['api_key']}"
    if "openrouter.ai" in s["base_url"]:
        headers["X-Title"] = "Fundus"
    body = {"model": model or s["model"], "messages": messages, "temperature": 0,
            "max_tokens": max_tokens}
    try:
        r = httpx.post(f"{s['base_url']}/chat/completions", json=body, headers=headers,
                       timeout=config.AI_TIMEOUT)
    except httpx.HTTPError as e:
        raise AIError(f"KI-Anbieter nicht erreichbar: {e}") from e
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {})
            msg = msg.get("message") if isinstance(msg, dict) else msg
        except ValueError:
            msg = r.text[:300]
        raise AIError(f"KI-Anbieter: HTTP {r.status_code} – {msg or r.reason_phrase}")
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise AIError("Unerwartete Antwort des KI-Anbieters") from e
    if isinstance(content, list):  # manche Anbieter liefern Teile
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return (content or "").strip()


def extract_json(text: str) -> Any:
    """JSON aus einer Modellantwort holen – auch mit ```json-Zaun oder Vorrede."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        return json.loads(text)
    except ValueError:
        pass
    for open_, close in (("{", "}"), ("[", "]")):
        a, b = text.find(open_), text.rfind(close)
        if a >= 0 and b > a:
            try:
                return json.loads(text[a:b + 1])
            except ValueError:
                continue
    raise AIError("Die KI-Antwort war kein gültiges JSON")


# ---------------------------------------------------------------- Übersetzen

TRANSLATE_SYSTEM = (
    "Du übersetzt historische Quellen (Drucke, Briefe, Etiketten) für eine Recherche. "
    "Die Texte stammen aus Texterkennung und können Lesefehler enthalten; sie mischen oft "
    "Sprachen, z. B. englischen Fließtext mit lateinischen Diagnosen. Übersetze sinngemäß und "
    "genau ins {target}. Wissenschaftliche Namen (Gattungen, Arten), Personennamen, Ortsnamen, "
    "Zitate von Autoren und Abkürzungen wie „Newm.“ bleiben unverändert. Unklare Stellen "
    "kennzeichnest du mit [?]."
)


def translate_lines(lines: list[str], target: str = "", context_before: list[str] | None = None,
                    context_after: list[str] | None = None, title: str = "",
                    s: dict | None = None) -> list[str | None]:
    """Zeilen übersetzen – zeilentreu, aber mit Blick auf den Zusammenhang.

    Gibt je Zeile die Übersetzung zurück (None, wenn das Modell sie ausließ).
    """
    s = s or settings()
    target = target or s["target_lang"]
    if not lines:
        return []
    numbered = "\n".join(f"{i}\t{t}" for i, t in enumerate(lines, 1))
    parts = []
    if title:
        parts.append(f"Quelle: {title}")
    if context_before:
        parts.append("Davor (nur Zusammenhang, nicht übersetzen):\n" + "\n".join(context_before))
    parts.append("Zu übersetzen – eine Zeile je Nummer:\n" + numbered)
    if context_after:
        parts.append("Danach (nur Zusammenhang, nicht übersetzen):\n" + "\n".join(context_after))
    parts.append(
        f"Übersetze jede nummerierte Zeile ins {target}. Bleib zeilentreu: Jede Übersetzung "
        "gehört zu genau der Zeile mit dieser Nummer. Ist ein Wort am Zeilenende getrennt "
        "(„Cupreo-“ / „aenea“), übersetze es ganz in der Zeile, in der es beginnt, und lass den "
        "Rest in der nächsten weg. Ein Satz darf über mehrere Zeilen laufen. "
        'Antworte nur mit JSON in der Form {"1": "…", "2": "…"} und mit allen Nummern.'
    )
    raw = chat([{"role": "system", "content": TRANSLATE_SYSTEM.format(target=target)},
                {"role": "user", "content": "\n\n".join(parts)}], s=s)
    data = extract_json(raw)
    if isinstance(data, list):
        data = {str(i): v for i, v in enumerate(data, 1)}
    if not isinstance(data, dict):
        raise AIError("Die KI-Antwort hatte nicht die erwartete Form")
    out: list[str | None] = []
    for i in range(1, len(lines) + 1):
        v = data.get(str(i), data.get(i))
        out.append(" ".join(str(v).split()) if v is not None else None)
    return out


# ---------------------------------------------------------------- Zeilen lesen

READ_PROMPT = (
    "Transkribiere die Textzeile auf dem Bild buchstabengetreu (diplomatisch). Übernimm "
    "Schreibweisen, ſ, Ligaturen, Abkürzungen, Groß-/Kleinschreibung und Satzzeichen so, wie "
    "sie dastehen; nichts ergänzen, nichts übersetzen, nichts verbessern. Unleserliches als [?], "
    "unsichere Buchstaben in eckigen Klammern, z. B. [Z?]. Steht mehr als eine Zeile auf dem Bild, "
    "lies nur die mittlere, vollständig sichtbare. {hint}Antworte nur mit dem Text der Zeile."
)


def read_line(image: bytes, mime: str = "image/png", languages: str = "", previous: str = "",
              s: dict | None = None) -> str:
    s = s or settings()
    hint = ""
    if languages:
        hint += f"Sprache vermutlich: {languages}. "
    if previous:
        hint += f"Eine maschinelle Lesung (kann falsch sein) lautete: „{previous}“. "
    url = f"data:{mime};base64,{base64.b64encode(image).decode()}"
    text = chat([{"role": "user", "content": [
        {"type": "text", "text": READ_PROMPT.format(hint=hint)},
        {"type": "image_url", "image_url": {"url": url}},
    ]}], model=s["vision_model"], s=s, max_tokens=400)
    text = text.strip().strip("`").strip()
    if len(text) >= 2 and text[0] in "\"„“" and text[-1] in "\"“”":
        text = text[1:-1]
    return " ".join(text.split())
