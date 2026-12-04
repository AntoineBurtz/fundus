FROM python:3.12-slim

LABEL org.opencontainers.image.title="Fundus" \
      org.opencontainers.image.description="Selbst gehostete Recherche-Plattform" \
      org.opencontainers.image.source="https://github.com/AntoineBurtz/fundus"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1 \
    FUNDUS_DATA_DIR=/data \
    TZ=Europe/Berlin

# ffmpeg für Audio/Video, Tesseract mit Sprachen für gedruckte Scans
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-deu tesseract-ocr-lat tesseract-ocr-fra \
      tesseract-ocr-nld tesseract-ocr-ita tesseract-ocr-jpn tesseract-ocr-frk \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# Python-Pakete + Chromium für Screenshot/PDF (inkl. Schriften und Systembibliotheken)
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*
# Kraken (Zeilenerkennung in Handschriften) in eigener Umgebung mit CPU-PyTorch.
# Getrennt von Fundus, damit sich Abhängigkeiten nicht beißen. Mit
# --build-arg WITH_KRAKEN=0 lässt sich das Image ~1 GB schlanker bauen.
ARG WITH_KRAKEN=1
RUN if [ "$WITH_KRAKEN" = "1" ]; then \
      python -m venv /opt/kraken \
   && /opt/kraken/bin/pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu \
        "kraken>=6" \
   && ! /opt/kraken/bin/pip list 2>/dev/null | grep -qi "^nvidia-" \
   && /opt/kraken/bin/python -c "import kraken.blla"; \
    fi
ENV FUNDUS_KRAKEN_PYTHON=/opt/kraken/bin/python
COPY app ./app

VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
