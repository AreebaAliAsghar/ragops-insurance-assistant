"""
Step 1 of the query pipeline: turn the user's question into a vector by
calling the shared embedding service.

Same reliability pattern as services/ingestion/embed_client.py:
  - timeout:         don't wait forever for a reply
  - bounded retries: try at most 3 times, waiting 1s, then 2s, between tries

The only difference from ingestion's client is kind="query" instead of
"passage", and it embeds a single question instead of a batch of chunks.
"""
import os
import time

import httpx

from ragcommon.observability import current_request_id, log_event

EMBEDDING_URL = os.getenv("EMBEDDING_URL", "http://embedding:8000")
MAX_ATTEMPTS = 4
# Short timeouts so a dead embedding replica fails fast and the retry reaches a healthy one.
# Worst case: 4 x 5 s + 1 s + 2 s + 4 s of waiting = 27 s, which fits inside the gateway 30 s read timeout.
TIMEOUT_SECONDS = httpx.Timeout(5.0, connect=1.5)


class EmbeddingServiceDown(Exception):
    """Raised when the embedding service still fails after all retries."""


def embed_question(question):
    """Embed one question, returning its vector."""
    wait_seconds = 1

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = httpx.post(
                f"{EMBEDDING_URL}/embed",
                json={"texts": [question], "kind": "query"},
                headers={"X-Request-ID": current_request_id.get()},
                timeout=TIMEOUT_SECONDS,
            )
            if response.status_code == 200:
                return response.json()["vectors"][0]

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


def embedding_service_is_up():
    try:
        return httpx.get(f"{EMBEDDING_URL}/health", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False
