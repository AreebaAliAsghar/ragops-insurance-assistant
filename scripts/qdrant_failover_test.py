"""
Qdrant node-failure test: does retrieval still work when one Qdrant node is down?

This script runs INSIDE the ingestion container (that is where the Qdrant and
embedding hostnames resolve). It does not stop any containers itself. The
steps are run by hand from the host, one phase at a time:

    # run from the project root on the host (PowerShell or Git Bash)
    docker compose exec -T ingestion python - before < scripts/qdrant_failover_test.py > evaluation/results/qdrant_failover_before.json

The script prints one JSON document to stdout. For each question it asks
every Qdrant node for the top 5 chunks and records the chunk IDs, so the
results from "before" and "during" (one node stopped) can be compared.

Usage (phase name is just a label stored in the output):
    python - before      -> all 3 nodes up
    python - during      -> qdrant-node2 stopped
    python - after       -> qdrant-node2 started again
"""
import json
import os
import sys
from datetime import datetime, timezone

import httpx

EMBEDDING_URL = os.getenv("EMBEDDING_URL", "http://embedding:8000")
COLLECTION = os.getenv("QDRANT_COLLECTION", "insurance_policies")
# Each node is queried directly, so we can see which ones answer.
NODES = {
    "qdrant-node1": "http://qdrant-node1:6333",
    "qdrant-node2": "http://qdrant-node2:6333",
    "qdrant-node3": "http://qdrant-node3:6333",
}
TOP_K = 5

# The first five simple-factual questions from evaluation/dataset/eval_questions.json
QUESTIONS = [
    "What risks are covered under the motor insurance policy?",
    "Does international travel insurance cover medical emergencies?",
    "Does motor insurance cover damage caused by flooding?",
    "What is the maximum duration of a covered trip under the domestic air travel policy?",
    "What is the maximum insured age under the domestic air travel policy?",
]


def embed_questions(questions):
    """Turn each question into a vector using the embedding service (kind=query)."""
    response = httpx.post(
        f"{EMBEDDING_URL}/embed",
        json={"texts": questions, "kind": "query"},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()["vectors"]


def search_node(node_url, vector):
    """Ask one Qdrant node for the top chunks. Returns (chunk_ids, error_message)."""
    try:
        response = httpx.post(
            f"{node_url}/collections/{COLLECTION}/points/query",
            json={"query": vector, "limit": TOP_K, "with_payload": ["doc_name", "page"]},
            timeout=10,
        )
        response.raise_for_status()
        points = response.json()["result"]["points"]
        return [str(point["id"]) for point in points], None
    except Exception as error:  # we want to record any failure, not crash
        return None, f"{type(error).__name__}: {error}"


def main():
    phase = sys.argv[1] if len(sys.argv) > 1 else "unlabelled"
    vectors = embed_questions(QUESTIONS)

    results = []
    for question, vector in zip(QUESTIONS, vectors):
        per_node = {}
        for name, url in NODES.items():
            chunk_ids, error = search_node(url, vector)
            per_node[name] = {"chunk_ids": chunk_ids, "error": error}
        results.append({"question": question, "nodes": per_node})

    output = {
        "phase": phase,
        "time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "collection": COLLECTION,
        "top_k": TOP_K,
        "results": results,
    }
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
