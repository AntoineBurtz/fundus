"""Zeilenerkennung mit Kraken – läuft als eigener Prozess.

Kraken bringt PyTorch und eigene Abhängigkeiten mit. Damit sich das nicht mit
Fundus beißt (und der Webserver nicht dauerhaft Hunderte MB belegt), läuft es
in einer eigenen Python-Umgebung:

    /opt/kraken/bin/python kraken_run.py [--model MODELL] bild1.jpg bild2.jpg …

Ausgabe: je Bild eine JSON-Zeile {"image", "lines": [{polygon, baseline, text, confidence}]}
oder {"image", "error"}. Das Skript importiert nichts aus Fundus.
"""
from __future__ import annotations

import json
import sys


def _points(seq):
    return [[float(x), float(y)] for x, y in (seq or [])]


def main(argv: list[str]) -> int:
    args = argv[1:]
    model_path = None
    if len(args) >= 2 and args[0] == "--model":
        model_path, args = args[1], args[2:]
    from PIL import Image
    from kraken import blla

    net = None
    if model_path:
        from kraken.lib import models

        net = models.load_any(model_path)
    for path in args:
        try:
            im = Image.open(path)
            seg = blla.segment(im)
            texts: dict[int, tuple[str, float | None]] = {}
            if net is not None:
                from kraken import rpred

                for i, rec in enumerate(rpred.rpred(net, im, seg)):
                    confs = list(getattr(rec, "confidences", None) or [])
                    texts[i] = (rec.prediction, sum(confs) / len(confs) if confs else None)
            lines = []
            for i, line in enumerate(seg.lines):
                boundary, baseline = _points(line.boundary), _points(line.baseline)
                if not boundary and not baseline:
                    continue
                text, conf = texts.get(i, ("", None))
                lines.append({"polygon": boundary or baseline, "baseline": baseline or None,
                              "text": text, "confidence": conf})
            print(json.dumps({"image": path, "lines": lines}), flush=True)
        except Exception as e:  # eine kaputte Seite soll den Rest nicht aufhalten
            print(json.dumps({"image": path, "error": f"{type(e).__name__}: {e}"}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
