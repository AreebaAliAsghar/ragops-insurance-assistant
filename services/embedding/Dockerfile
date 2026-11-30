# Embedding service image.
# Build from the repository root:  docker build -f services/embedding/Dockerfile .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    SERVICE_NAME=embedding \
    EMBEDDING_MODEL=jinaai/jina-embeddings-v2-small-en \
    FASTEMBED_CACHE_PATH=/models

WORKDIR /app

# 1. Install Python libraries
COPY services/embedding/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 2. Download the model while building the image, so every replica starts fast
#    and doesn't need internet access at runtime.
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('jinaai/jina-embeddings-v2-small-en')"

# 3. Copy our code
COPY services/common/ragcommon ./ragcommon
COPY services/embedding/app.py .

EXPOSE 8000

# Docker marks the container "unhealthy" if /health stops answering.
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
