FROM python:3.12-slim

# tesseract is only needed for scanned intake images; pytesseract calls the binary.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

EXPOSE 8000
CMD ["sh", "-c", "python -m src.storage.migrate && python -m src.storage.checkpoint_setup && python run.py"]
