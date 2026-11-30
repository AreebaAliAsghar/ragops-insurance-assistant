# Ingestion service image.
# Build from the repository root:  docker build -f services/ingestion/Dockerfile .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    SERVICE_NAME=ingestion \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken \
    TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata

WORKDIR /app

# 0. Tesseract OCR - needed because some policy PDFs are scanned images
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*

# 1. Install Python libraries and pre-download the tokenizer
COPY services/ingestion/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

# 2. Copy our code
COPY services/common/ragcommon ./ragcommon
COPY services/ingestion/*.py ./

EXPOSE 8001

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8001/health')"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8001"]
