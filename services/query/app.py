"""
Query service (the ONLINE pipeline).

    question -> embed -> retrieve from Qdrant -> build prompt -> LLM -> answer

Endpoints:
    POST /query    see docs/CONTRACTS.md section 4 for the exact request/response shape
    GET  /health   are Qdrant, the embedding service and the LLM reachable?
    GET  /metrics  Prometheus metrics
"""
import os
import threading
import time

import anyio.to_thread
from fastapi import FastAPI, HTTPException
from prometheus_client import Counter, Gauge, Histogram
from pydantic import BaseModel

from abstain import ABSTAIN_MESSAGE, llm_declined, no_relevant_context, visible_sources
from embed_client import EmbeddingServiceDown, embed_question, embedding_service_is_up
from llm_client import LLMServiceDown, generate_answer
from prompt import build_prompt
from ragcommon.observability import current_request_id, log_event, setup_observability
from retrieval import qdrant_is_up, search

DEFAULT_TOP_K = int(os.getenv("QUERY_TOP_K", "5"))

app = FastAPI(title="Query service")
setup_observability(app)

# Backpressure: each replica answers at most MAX_CONCURRENT_QUERIES requests
# at the same time. A request beyond that gets an immediate 429 ("busy, try
# again") instead of queueing indefinitely behind however slow the LLM call
# happens to be -- without this, a burst of concurrent requests just piles
# up waiting (observed: 46s for one LLM call under a 20-request burst)
# instead of failing fast with a clear "busy" response. Same pattern as
# ingestion's job_slots semaphore, but non-blocking: a query client wants a
# fast answer either way, not to wait out someone else's slow LLM call.
MAX_CONCURRENT_QUERIES = int(os.getenv("QUERY_MAX_CONCURRENT", "10"))
query_slots = threading.Semaphore(MAX_CONCURRENT_QUERIES)

# ---- Metrics ---------------------------------------------------------------
QUERIES = Counter("rag_query_total", "Queries answered, by result", ["result"])  # answered / abstained / error / busy
QUERIES_IN_FLIGHT = Gauge("rag_query_in_flight", "Queries currently being processed by this replica")
STAGE_SECONDS = Histogram(
    "rag_query_stage_seconds", "Time spent in each query stage", ["stage"],
    buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30],
)
TOKENS_USED = Counter("rag_query_tokens_total", "Tokens used, by direction", ["direction"])  # input / output
LLM_COST_USD = Counter("rag_query_llm_cost_usd_total", "Estimated LLM cost in USD")


class QueryRequest(BaseModel):
    question: str
    top_k: int = DEFAULT_TOP_K
    collection: str | None = None
    # Evaluation only: also return the retrieved chunks when the answer abstains.
    include_retrieved: bool = False


class QueryResponse(BaseModel):
    request_id: str
    answer: str
    abstained: bool
    sources: list[dict]
    latency_ms: dict
    usage: dict


@app.post("/query", response_model=QueryResponse)
async def query(request: QueryRequest):
    # The semaphore check itself must run directly on the event loop, not
    # in a worker thread. FastAPI/Starlette offloads a *sync* route handler
    # to a background thread pool (AnyIO's default capacity: 40 threads)
    # before a single line of it runs -- so with a sync `def query(...)`,
    # a burst of 40+ concurrent requests would have to wait for a free
    # thread just to reach this check, regardless of MAX_CONCURRENT_QUERIES.
    # Under real load that wait can exceed the gateway's 30s proxy_read_
    # timeout, producing a generic Nginx 504 instead of our own fast, clear
    # 429 -- found via the "high concurrent load" fault test (section 9):
    # 40 simultaneous requests produced 30x 429, 3x 200, and 7x 504. Making
    # `query` async and checking the semaphore here, before any thread is
    # needed, means rejection is instant no matter how many requests pile
    # up; only requests that actually get a slot are then offloaded to a
    # thread for the real (blocking) work below.
    if not query_slots.acquire(blocking=False):
        QUERIES.labels("busy").inc()
        log_event("query_rejected", level="WARNING", reason="too_many_concurrent_requests",
                   max_concurrent=MAX_CONCURRENT_QUERIES)
        raise HTTPException(status_code=429, detail="query service is busy, try again later")

    QUERIES_IN_FLIGHT.inc()
    try:
        return await anyio.to_thread.run_sync(_answer_query, request)
    finally:
        QUERIES_IN_FLIGHT.dec()
        query_slots.release()


def _answer_query(request: QueryRequest) -> QueryResponse:
    """The actual (blocking) embed -> retrieve -> LLM pipeline, run in a
    worker thread for whichever request made it past the semaphore check
    in query() above."""
    request_id = current_request_id.get()
    total_start = time.time()

    # Stage 1: embed the question
    stage_start = time.time()
    try:
        vector = embed_question(request.question)
    except EmbeddingServiceDown as error:
        QUERIES.labels("error").inc()
        log_event("query_failed", level="ERROR", reason="embedding_unavailable", error=str(error))
        raise HTTPException(status_code=503, detail="embedding service is unavailable")
    embedding_ms = round((time.time() - stage_start) * 1000, 1)
    STAGE_SECONDS.labels("embedding").observe(embedding_ms / 1000)

    # Stage 2: retrieve chunks from Qdrant
    stage_start = time.time()
    try:
        sources = search(vector, top_k=request.top_k, collection=request.collection)
    except Exception as error:
        QUERIES.labels("error").inc()
        log_event("query_failed", level="ERROR", reason="retrieval_failed", error=str(error))
        raise HTTPException(status_code=503, detail="retrieval failed")
    retrieval_ms = round((time.time() - stage_start) * 1000, 1)
    STAGE_SECONDS.labels("retrieval").observe(retrieval_ms / 1000)

    # Stage 3 + 4: build the prompt and call the LLM. Skip the LLM call
    # entirely when nothing relevant was retrieved -- no point asking it
    # to answer from nothing, and it saves tokens/latency.
    stage_start = time.time()
    usage = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    if no_relevant_context(sources):
        answer = ABSTAIN_MESSAGE
        abstained = True
    else:
        full_prompt = build_prompt(request.question, sources)
        try:
            answer, usage = generate_answer(full_prompt)
        except LLMServiceDown as error:
            QUERIES.labels("error").inc()
            log_event("query_failed", level="ERROR", reason="llm_unavailable", error=str(error))
            raise HTTPException(status_code=503, detail="LLM API is unavailable, try again later")
        abstained = llm_declined(answer)
        if abstained:
            answer = ABSTAIN_MESSAGE
    llm_ms = round((time.time() - stage_start) * 1000, 1)
    STAGE_SECONDS.labels("llm").observe(llm_ms / 1000)

    total_ms = round((time.time() - total_start) * 1000, 1)
    latency_ms = {"embedding": embedding_ms, "retrieval": retrieval_ms, "llm": llm_ms, "total": total_ms}

    TOKENS_USED.labels("input").inc(usage["input_tokens"])
    TOKENS_USED.labels("output").inc(usage["output_tokens"])
    LLM_COST_USD.inc(usage["cost_usd"])
    QUERIES.labels("abstained" if abstained else "answered").inc()

    log_event(
        "query_answered",
        question=request.question,
        abstained=abstained,
        retrieved_doc_ids=[s["doc_id"] for s in sources],
        top_k=request.top_k,
        collection=request.collection,
        latency_ms=latency_ms,
        usage=usage,
    )

    return QueryResponse(
        request_id=request_id,
        answer=answer,
        abstained=abstained,
        sources=visible_sources(sources, abstained, request.include_retrieved),
        latency_ms=latency_ms,
        usage=usage,
    )


@app.get("/health")
def health():
    qdrant_ok = qdrant_is_up()
    embedding_ok = embedding_service_is_up()
    body = {"qdrant": qdrant_ok, "embedding": embedding_ok}
    if not qdrant_ok:
        raise HTTPException(status_code=503, detail=body)
    return {"status": "ok" if embedding_ok else "degraded", **body}
