# Service contracts

Shared agreements between the offline pipeline (Person A) and the online pipeline (Person B).
Change these only after both people agree, because both halves depend on them.

## 1. Embedding model

| Setting | Value |
|---|---|
| Model | `jinaai/jina-embeddings-v2-small-en` (fastembed / ONNX) |
| Dimension | 512 |
| Distance | Cosine |
| Max input | 8192 tokens (so 1,024-token chunks are not truncated) |

Both pipelines must call the **embedding service**. Never load a different model locally.

## 2. Embedding service — `http://embedding:8000`

`POST /embed`

```json
{ "texts": ["What does motor insurance cover?"], "kind": "query" }
```

`kind` is `"query"` or `"passage"`.

Response:

```json
{ "vectors": [[0.01, -0.03, ...]], "model": "jinaai/jina-embeddings-v2-small-en", "dim": 512, "latency_ms": 12.4 }
```

`GET /health` returns `{"status":"ok"}`. `GET /metrics` returns Prometheus metrics.

## 3. Qdrant collection

- Default collection: `insurance_policies`. Experiment collections are named `policies_c{chunk}_o{overlap%}`, for example `policies_c256_o0`.
- Cluster: 3 nodes, `shard_number=3`, `replication_factor=2`, `write_consistency_factor=1`.
- Point ID: `uuid5(NAMESPACE_URL, f"{doc_id}:{chunk_index}")` (deterministic, so re-indexing is idempotent).

Payload of every point:

| Field | Type | Example |
|---|---|---|
| `doc_id` | str | sha256 of (file bytes + parser version), first 16 hex chars |
| `parser_version` | str | `v2`. Bumped whenever parsing/chunking logic changes |
| `doc_name` | str | `Motor-Insurance-Policy-Wording.pdf` |
| `product` | str | `motor` / `home` / `travel_domestic` / `travel_international` / `personal_accident` |
| `page` | int | 1-based page number where the chunk starts |
| `section` | str | nearest heading above the chunk, e.g. `EXCLUSIONS` |
| `chunk_index` | int | 0-based position within the document |
| `text` | str | chunk text |
| `n_tokens` | int | token count (cl100k_base) |
| `indexed_at` | str | ISO-8601 UTC timestamp |

## 4. Query API (Person B) — used by evaluation and load tests

`POST /query`

```json
{ "question": "Does motor insurance cover flood damage?", "top_k": 5, "collection": "insurance_policies" }
```

`top_k` and `collection` are optional overrides. Evaluation needs them for the experiments.

Response:

```json
{
  "request_id": "b6c1…",
  "answer": "Yes, … [1]",
  "abstained": false,
  "sources": [
    { "doc_id": "…", "doc_name": "…", "page": 4, "section": "…", "score": 0.81, "text": "…" }
  ],
  "latency_ms": { "embedding": 15, "retrieval": 8, "llm": 1200, "total": 1230 },
  "usage": { "input_tokens": 1800, "output_tokens": 120, "cost_usd": 0.0002 }
}
```

`sources[].text` must contain the full retrieved chunk text, because Ragas needs it as `contexts`.
When `abstained` is true, `answer` is a fixed refusal message and `sources` may be empty.

## 5. Ingestion service (Person A) — `http://ingestion:8001`

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/ingest/file` | multipart upload; query params `collection`, `chunk_size`, `overlap` |
| `POST` | `/ingest/directory` | ingest every PDF in the mounted data folder |
| `GET` | `/documents` | list indexed documents |
| `GET` | `/health` | liveness + Qdrant/embedding reachability |
| `GET` | `/metrics` | Prometheus metrics |

## 6. Logging and metrics

- Logs are JSON lines on stdout with these keys: `ts`, `level`, `service`, `request_id`, `event`, and extra fields. Loki collects them from Docker.
- `request_id` comes from the `X-Request-ID` header, or is generated if missing. Forward it on every downstream call.
- Never log API keys or full prompts.
- Prometheus metric names are prefixed with `rag_`.
