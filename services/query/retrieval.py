"""
Step 2 of the query pipeline: search Qdrant for the chunks most similar to
the question's vector.

Read-only counterpart to services/ingestion/vector_store.py. Doesn't create
collections or write points -- the ingestion service owns that.
"""
import os

from qdrant_client import QdrantClient

QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
DEFAULT_COLLECTION = os.getenv("QDRANT_COLLECTION", "insurance_policies")

qdrant = QdrantClient(url=QDRANT_URL, timeout=30)


def search(question_vector, top_k=5, collection=None):
    """
    Return the top_k chunks most similar to question_vector, shaped as the
    sources[] format from CONTRACTS.md section 4:
    doc_id, doc_name, page, section, score, text.
    """
    hits = qdrant.query_points(
        collection_name=collection or DEFAULT_COLLECTION,
        query=question_vector,
        limit=top_k,
        with_payload=True,
    ).points

    sources = []
    for hit in hits:
        payload = hit.payload
        sources.append({
            "doc_id": payload["doc_id"],
            "doc_name": payload["doc_name"],
            "page": payload["page"],
            "section": payload["section"],
            "score": round(hit.score, 4),
            "text": payload["text"],
        })
    return sources


def qdrant_is_up():
    try:
        qdrant.get_collections()
        return True
    except Exception:
        return False
