FROM python:3.12-slim

# tesseract is only needed for scanned intake images; pytesseract calls the binary.
# The language packs are explicit: eng and msa (Malay) are the supported intake
# languages, and an absent pack turns OCR into a clear 503 instead of a guess.
# Pango/Cairo/gdk-pixbuf are WeasyPrint's native runtime for PDF templates.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-eng \
        tesseract-ocr-msa \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz0b \
        libfontconfig1 \
        libcairo2 \
        libgdk-pixbuf-2.0-0 \
        libffi-dev \
        shared-mime-info \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

EXPOSE 8000
CMD ["sh", "-c", "python -m src.storage.migrate && python -m src.storage.checkpoint_setup && python run.py"]
