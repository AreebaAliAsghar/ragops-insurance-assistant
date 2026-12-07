"""
Shared logging + metrics helpers used by every service.

What this file gives you:
  1. log_event(...)        -> prints one JSON log line (Loki collects these)
  2. setup_observability() -> adds request IDs, request metrics and a /metrics page to a FastAPI app

CPU/memory are self-reported here via psutil rather than collected by an
external watcher (we tried cAdvisor; it failed two different ways on
WSL2/Docker Desktop, both stemming from how WSL2 isolates container
cgroups/overlay storage from anything trying to inspect them from outside).
A process reading its own resource usage sidesteps that entirely.
"""
import json
import os
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

import psutil
from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

# Every container sets SERVICE_NAME (e.g. "embedding", "ingestion") in docker-compose.
SERVICE_NAME = os.getenv("SERVICE_NAME", "unknown")

# Stores the ID of the request currently being handled.
# A ContextVar is like a global variable, but each request gets its own copy,
# so two requests running at the same time don't mix up their IDs.
current_request_id = ContextVar("current_request_id", default="-")

# Field names that might contain secrets. Their values are hidden in logs.
SECRET_WORDS = ["key", "token", "secret", "password"]


# ---------------------------------------------------------------------------
# 1. Structured (JSON) logging
# ---------------------------------------------------------------------------
def log_event(event, level="INFO", **fields):
    """
    Print one log line as JSON.

    Example:
        log_event("document_indexed", doc_name="motor.pdf", chunks=42)
    prints:
        {"ts": "...", "level": "INFO", "service": "ingestion", "request_id": "...",
         "event": "document_indexed", "doc_name": "motor.pdf", "chunks": 42}
    """
    line = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "service": SERVICE_NAME,
        "request_id": current_request_id.get(),
        "event": event,
    }

    for name, value in fields.items():
        # Never write passwords or API keys into the logs.
        if any(word in name.lower() for word in SECRET_WORDS):
            value = "***"
        line[name] = value

    print(json.dumps(line, default=str), flush=True)


# ---------------------------------------------------------------------------
# 2. Prometheus metrics for every HTTP request
# ---------------------------------------------------------------------------
REQUEST_COUNT = Counter(
    "rag_http_requests_total",
    "Number of HTTP requests",
    ["service", "path", "status"],
)

REQUEST_LATENCY = Histogram(
    "rag_http_request_duration_seconds",
    "How long HTTP requests take",
    ["service", "path"],
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60],
)

# ---------------------------------------------------------------------------
# 3. Self-reported CPU/memory (updated on every /metrics scrape, not polled
#    continuously -- cheap, and all Prometheus needs is a fresh value each
#    time it scrapes).
# ---------------------------------------------------------------------------
_PROCESS = psutil.Process()
_PROCESS.cpu_percent(interval=None)  # first call always returns 0.0; primes the baseline

PROCESS_CPU_PERCENT = Gauge(
    "rag_process_cpu_percent",
    "CPU usage of this process since the last scrape, percent of one core (self-reported)",
    ["service"],
)
PROCESS_MEMORY_BYTES = Gauge(
    "rag_process_memory_bytes",
    "Resident memory (RSS) of this process in bytes (self-reported)",
    ["service"],
)


def setup_observability(app: FastAPI):
    """Call this once right after creating your FastAPI app."""

    @app.middleware("http")
    async def track_request(request: Request, call_next):
        # Re-use the caller's request ID if it sent one, otherwise make a new one.
        # This lets us follow one user query across all services in Grafana/Loki.
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        current_request_id.set(request_id)

        start = time.time()
        status = 500  # assume failure until we get a response
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            seconds = time.time() - start
            path = request.url.path

            if path != "/metrics":  # don't measure Prometheus scraping itself
                REQUEST_COUNT.labels(SERVICE_NAME, path, str(status)).inc()
                REQUEST_LATENCY.labels(SERVICE_NAME, path).observe(seconds)
                log_event("http_request", method=request.method, path=path,
                          status=status, duration_ms=round(seconds * 1000, 1))

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        """Prometheus reads this page every few seconds."""
        PROCESS_CPU_PERCENT.labels(SERVICE_NAME).set(_PROCESS.cpu_percent(interval=None))
        PROCESS_MEMORY_BYTES.labels(SERVICE_NAME).set(_PROCESS.memory_info().rss)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
