# Query service image.
# Build from the repository root:  docker build -f services/query/Dockerfile .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    SERVICE_NAME=query

WORKDIR /app

# 1. Install Python libraries
COPY services/query/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 2. Copy our code
COPY services/common/ragcommon ./ragcommon
COPY services/query/*.py ./

EXPOSE 8002

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8002/health')"

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8002"]
