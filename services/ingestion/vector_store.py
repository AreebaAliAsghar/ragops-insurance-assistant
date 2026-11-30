"""
Step 4 of ingestion: save chunks + vectors into Qdrant.

Also handles:
  - creating the collection (with sharding + replication)
  - duplicate detection
  - removing the old version when an updated file is uploaded
"""
import os
import uuid
from datetime import datetime, timezone

from parsing import PARSER_VERSION
from qdrant_client import QdrantClient
from qdrant_client.models import (Distance, FieldCondition, Filter, FilterSelector,
                                  MatchValue, PayloadSchemaType, PointStruct, VectorParams)

QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6333")
VECTOR_SIZE = 512                               # output size of jina-embeddings-v2-small-en
NUM_SHARDS = int(os.getenv("QDRANT_SHARDS", "3"))      # split the data across 3 nodes
NUM_REPLICAS = int(os.getenv("QDRANT_REPLICAS", "2"))  # keep 2 copies of every shard

qdrant = QdrantClient(url=QDRANT_URL, timeout=30)


def make_point_id(doc_id, chunk_index):
    """
    The same document + chunk number always gives the same ID.
    So if a file is ingested twice, Qdrant overwrites the points
    instead of storing duplicates.
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:{chunk_index}"))


def create_collection_if_missing(collection):
    if qdrant.collection_exists(collection):
        return

    try:
        qdrant.create_collection(
            collection_name=collection,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
            shard_number=NUM_SHARDS,
            replication_factor=NUM_REPLICAS,
        )
    except Exception:
        # Two ingestion workers might try to create it at the same moment.
        # That's fine as long as it exists now.
        if not qdrant.collection_exists(collection):
            raise

    # Indexes make filtering by these fields fast.
    for field in ["doc_id", "doc_name", "product"]:
        qdrant.create_payload_index(collection, field, PayloadSchemaType.KEYWORD)


def field_equals(field, value):
    return FieldCondition(key=field, match=MatchValue(value=value))


def count_chunks_of_document(collection, doc_id):
    """How many chunks of this exact document are already stored?"""
    result = qdrant.count(
        collection_name=collection,
        count_filter=Filter(must=[field_equals("doc_id", doc_id)]),
        exact=True,
    )
    return result.count


def save_chunks(collection, doc_id, doc_name, product, chunks, vectors):
    indexed_at = datetime.now(timezone.utc).isoformat()

    points = []
    for chunk, vector in zip(chunks, vectors):
        points.append(PointStruct(
            id=make_point_id(doc_id, chunk["index"]),
            vector=vector,
            payload={
                "doc_id": doc_id,
                "doc_name": doc_name,
                "product": product,
                "page": chunk["page"],
                "section": chunk["section"],
                "chunk_index": chunk["index"],
                "text": chunk["text"],
                "n_tokens": chunk["n_tokens"],
                "parser_version": PARSER_VERSION,
                "indexed_at": indexed_at,
            },
        ))

    # Send in groups of 100 so a single request doesn't get too big.
    for i in range(0, len(points), 100):
        qdrant.upsert(collection_name=collection, points=points[i:i + 100], wait=True)


def delete_old_versions(collection, doc_name, new_doc_id):
    """
    If a file with the same name was indexed before but its content changed,
    delete the old chunks. Returns how many old chunks were removed.
    """
    old_version_filter = Filter(
        must=[field_equals("doc_name", doc_name)],
        must_not=[field_equals("doc_id", new_doc_id)],
    )
    old_count = qdrant.count(collection, count_filter=old_version_filter, exact=True).count
    if old_count > 0:
        qdrant.delete(collection, points_selector=FilterSelector(filter=old_version_filter),
                      wait=True)
    return old_count


def list_documents(collection):
    """Return one summary per indexed document, with its number of chunks."""
    documents = {}
    next_page = None

    while True:
        points, next_page = qdrant.scroll(
            collection_name=collection, limit=500, offset=next_page,
            with_payload=["doc_id", "doc_name", "product", "parser_version", "indexed_at"],
            with_vectors=False,
        )
        for point in points:
            doc_id = point.payload["doc_id"]
            if doc_id not in documents:
                documents[doc_id] = {**point.payload, "chunks": 0}
            documents[doc_id]["chunks"] += 1

        if next_page is None:   # no more pages to read
            break

    return list(documents.values())


def qdrant_is_up():
    try:
        qdrant.get_collections()
        return True
    except Exception:
        return False
