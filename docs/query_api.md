# Query API (online pipeline)

The query service answers insurance policy questions over REST, using the
chunks the offline/ingestion pipeline has indexed into Qdrant. It's reached
through the API gateway, never directly — the gateway load-balances across
however many query replicas are running.

## Running it

```
cp .env.example .env    # fill in GROQ_API_KEY
docker compose up --build -d
```

That starts everything (Qdrant, embedding, ingestion, query, gateway,
Prometheus, Grafana, Loki). Before the query API has anything to answer
from, the policy PDFs need to be indexed once:

```
curl -X POST http://localhost:8001/ingest/directory
```

Then hit the query API through the gateway:

```
curl -X POST http://localhost:8080/query \
  -H "Content-Type: application/json" \
  -d '{"question": "Does motor insurance cover flood damage?"}'
```

### Scaling

```
docker compose up -d --scale query=4
```

No code or config change needed — the gateway and Prometheus both
automatically discover however many replicas are running (see
`services/gateway/nginx.conf` and `monitoring/prometheus.yml` for how).

## Endpoints

### `POST /query`

Request:

```json
{ "question": "Does motor insurance cover flood damage?", "top_k": 5, "collection": "insurance_policies" }
```

- `question` (required).
- `top_k` (optional, default 5) — how many chunks to retrieve.
- `collection` (optional, default `insurance_policies`) — lets the
  evaluation pipeline point at experiment collections, e.g.
  `policies_c256_o20`.

Response (see `docs/CONTRACTS.md` section 4 for the authoritative schema):

```json
{
  "request_id": "…",
  "answer": "Yes – … [1]",
  "abstained": false,
  "sources": [
    { "doc_id": "…", "doc_name": "Motor-Insurance-Policy-Wording.pdf", "page": 1,
      "section": "GENERAL", "score": 0.83, "text": "…full chunk text…" }
  ],
  "latency_ms": { "embedding": 20.1, "retrieval": 12.4, "llm": 1180.3, "total": 1215.0 },
  "usage": { "input_tokens": 2800, "output_tokens": 180, "cost_usd": 0.0006 }
}
```

When the retrieved chunks don't support an answer (off-topic questions, or
genuinely unanswerable ones), the service abstains instead of guessing:
`abstained: true`, `sources: []`, and a fixed refusal message as `answer`.
This is a deliberate design choice, not a fallback for errors — see
"How abstention works" below.

Status codes:

| Code | Meaning |
|---|---|
| 200 | Answered (possibly `abstained: true`) |
| 429 | Service is at its concurrency limit right now — retry shortly |
| 503 | A dependency (embedding service, Qdrant, or the LLM API) is unavailable after bounded retries |

### `GET /health`

Checks Qdrant and the embedding service are reachable. Returns `200` with
`{"status": "ok", ...}`, or `{"status": "degraded", ...}` if the embedding
service is down but Qdrant isn't (retrieval would still partially work),
or `503` if Qdrant itself is unreachable.

### `GET /metrics`

Prometheus metrics — request rate/latency, per-stage latency
(`rag_query_stage_seconds`), token usage, estimated LLM cost, and
self-reported CPU/memory (`rag_process_cpu_percent`,
`rag_process_memory_bytes`).

## How abstention works

Two independent checks, in `services/query/abstain.py`:

1. **Before calling the LLM**: if the top retrieved chunk's similarity
   score is below 0.5, the question is treated as off-topic or
   unanswerable from the indexed policies, and the LLM is never called
   (saves latency and tokens).
2. **After calling the LLM**: the prompt instructs the model to reply with
   the exact literal string `NO_ANSWER_IN_CONTEXT` if the excerpts don't
   contain enough information. `abstain.py` checks for that exact string,
   rather than pattern-matching free-form refusal phrases — an earlier
   version did substring-match phrases like `"does not contain"`, which
   missed a real refusal phrased as `"do not contain"` (different verb
   conjugation) and returned sources for a question the model had actually
   declined to answer. The sentinel approach doesn't have that failure mode.

## Reliability behavior

- **Embedding/LLM calls**: timeout + 3 bounded retries with exponential
  backoff (1s, 2s). A still-failing dependency returns a clean `503`,
  never a hang or a crash.
- **Backpressure**: each query replica processes at most
  `QUERY_MAX_CONCURRENT` requests at once (default 10). Beyond that,
  requests get an immediate `429 "query service is busy, try again
  later"` instead of queueing indefinitely — added after load testing
  showed a burst of concurrent requests would otherwise pile up behind
  however slow the LLM happened to be responding (observed: one request
  took 46s under a 20-request burst before this fix).

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | — | required |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Groq model id. Groq periodically retires models — if generation starts failing with HTTP 404, check `https://api.groq.com/openai/v1/models` for currently active models. |
| `QUERY_TOP_K` | 5 | default chunks retrieved per query |
| `QUERY_MAX_CONCURRENT` | 10 | per-replica concurrency cap before returning 429 |
| `QDRANT_URL` / `QDRANT_COLLECTION` | — | shared with the offline pipeline |
| `EMBEDDING_URL` | `http://embedding:8000` | the shared embedding service |
| `LLM_MODE` | `real` | set to `stub` to skip real Groq calls (see below) |
| `STUB_LLM_LATENCY_SECONDS` | 1.0 | simulated delay when `LLM_MODE=stub` |

### Simulated LLM mode (`LLM_MODE=stub`)

Groq's free tier caps `openai/gpt-oss-20b` at **8000 tokens/minute**, and a
typical prompt here runs ~2800-3300 tokens — so only ~2-3 real queries can
succeed per minute, *system-wide*, no matter how many replicas are
running. That makes a real load test mostly measure Groq's rate limit
rather than our own infrastructure's scaling.

Setting `LLM_MODE=stub` skips the real Groq call and returns a fixed,
clearly-labeled fake answer after a configurable delay — embedding and
retrieval still run for real, only generation is faked. Use this to load
test the infrastructure itself:

```
LLM_MODE=stub docker compose up -d --scale query=4
```

Always report stub-mode results separately from real end-to-end numbers
(see `loadtest/results/real/` vs `loadtest/results/stub/`, and
`technical_report_online.md` in the repository root, section 4).

### Fault-injecting an unavailable LLM

For testing the retry/error-handling path without touching real
infrastructure:

```
GROQ_BASE_URL=http://localhost:1 docker compose up -d --scale query=1
# ... test, then restore:
docker compose up -d --scale query=1
```

`GROQ_BASE_URL` is deliberately *not* a permanent line in
`docker-compose.yml` — the Groq SDK reads that env var directly, so even
leaving it set to an empty string breaks real calls. Only ever set it as a
one-off shell prefix like above.
