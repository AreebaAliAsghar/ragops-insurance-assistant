"""
Embedding service.

Turns text into vectors (lists of numbers) so similar texts end up close together.
Both pipelines use this same service, so documents and questions are embedded
with exactly the same model.

    POST /embed    {"texts": ["..."], "kind": "query" or "passage"}
    GET  /health   is the model loaded?
    GET  /metrics  Prometheus metrics
"""
import os
import time

from fastapi import FastAPI, HTTPException
from fastembed import TextEmbedding
from prometheus_client import Counter, Histogram
from pydantic import BaseModel

from ragcommon.observability import log_event, setup_observability

# ---- Settings (can be changed from docker-compose / .env) -----------------
MODEL_NAME = os.getenv("EMBEDDING_MODEL", "jinaai/jina-embeddings-v2-small-en")
MAX_TEXTS_PER_REQUEST = 64

# ---- App -------------------------------------------------------------------
app = FastAPI(title="Embedding service")
setup_observability(app)

# ---- Metrics ---------------------------------------------------------------
EMBED_SECONDS = Histogram(
    "rag_embedding_latency_seconds", "Time taken to embed one request", ["kind"],
    buckets=[0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10],
)
TEXTS_EMBEDDED = Counter("rag_embedding_texts_total", "Number of texts embedded", ["kind"])
EMBED_ERRORS = Counter("rag_embedding_errors_total", "Number of failed embedding requests")

# ---- Load the model once when the service starts --------------------------
print(f"Loading embedding model {MODEL_NAME} ...", flush=True)
model = TextEmbedding(model_name=MODEL_NAME)
log_event("model_loaded", model=MODEL_NAME)


# ---- Request / response formats -------------------------------------------
class EmbedRequest(BaseModel):
    texts: list[str]
    kind: str = "passage"  # "passage" for document chunks, "query" for user questions


class EmbedResponse(BaseModel):
    vectors: list[list[float]]
    model: str
    dim: int
    latency_ms: float


# ---- Endpoints -------------------------------------------------------------
@app.post("/embed", response_model=EmbedResponse)
def embed(request: EmbedRequest):
    # 1. Check the input
    if len(request.texts) == 0:
        raise HTTPException(status_code=400, detail="texts must not be empty")
    if len(request.texts) > MAX_TEXTS_PER_REQUEST:
        raise HTTPException(status_code=413, detail=f"send at most {MAX_TEXTS_PER_REQUEST} texts")
    if request.kind not in ("query", "passage"):
        raise HTTPException(status_code=400, detail="kind must be 'query' or 'passage'")

    # 2. Run the model
    start = time.time()
    try:
        if request.kind == "query":
            results = model.query_embed(request.texts)
        else:
            results = model.passage_embed(request.texts)
        vectors = [vector.tolist() for vector in results]  # numpy array -> normal list
    except Exception as error:
        EMBED_ERRORS.inc()
        log_event("embedding_failed", level="ERROR", error=str(error))
        raise HTTPException(status_code=500, detail="embedding failed")
    seconds = time.time() - start

    # 3. Record metrics and return
    EMBED_SECONDS.labels(request.kind).observe(seconds)
    TEXTS_EMBEDDED.labels(request.kind).inc(len(request.texts))

    return EmbedResponse(
        vectors=vectors,
        model=MODEL_NAME,
        dim=len(vectors[0]),
        latency_ms=round(seconds * 1000, 2),
    )


@app.get("/health")
def health():
    return {"status": "ok", "model": MODEL_NAME}
