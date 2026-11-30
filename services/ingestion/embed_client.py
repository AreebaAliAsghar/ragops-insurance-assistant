"""
Step 3 of ingestion: send chunk texts to the embedding service and get vectors back.

Includes the reliability features the assignment asks for:
  - timeout:         don't wait forever for a reply
  - bounded retries: try at most 3 times, waiting 1s, then 2s, between tries
"""
import os
import time

import httpx

from ragcommon.observability import current_request_id, log_event

EMBEDDING_URL = os.getenv("EMBEDDING_URL", "http://embedding:8000")
BATCH_SIZE = 32         # how many chunks to send in one request
MAX_ATTEMPTS = 3
TIMEOUT_SECONDS = 60


class EmbeddingServiceDown(Exception):
    """Raised when the embedding service still fails after all retries."""


def embed_one_batch(texts):
    """Send one batch to the embedding service, retrying on failure."""
    wait_seconds = 1

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = httpx.post(
                f"{EMBEDDING_URL}/embed",
                json={"texts": texts, "kind": "passage"},
                headers={"X-Request-ID": current_request_id.get()},  # keep the same request ID
                timeout=TIMEOUT_SECONDS,
            )
            if response.status_code == 200:
                return response.json()["vectors"]

            problem = f"HTTP {response.status_code}"
            if response.status_code < 500:
                # 4xx = our request is wrong; retrying won't help.
                raise EmbeddingServiceDown(f"embedding service rejected request: {problem}")

        except httpx.HTTPError as error:   # connection refused, timeout, ...
            problem = type(error).__name__

        log_event("embedding_retry", level="WARNING", attempt=attempt, problem=problem)
        if attempt < MAX_ATTEMPTS:
            time.sleep(wait_seconds)
            wait_seconds = wait_seconds * 2   # wait longer each time

    raise EmbeddingServiceDown(f"embedding service failed {MAX_ATTEMPTS} times")


def embed_texts(texts):
    """Embed any number of texts by sending them in batches."""
    all_vectors = []
    for i in range(0, len(texts), BATCH_SIZE):
        batch = texts[i:i + BATCH_SIZE]
        all_vectors.extend(embed_one_batch(batch))
    return all_vectors


def embedding_service_is_up():
    try:
        return httpx.get(f"{EMBEDDING_URL}/health", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False
