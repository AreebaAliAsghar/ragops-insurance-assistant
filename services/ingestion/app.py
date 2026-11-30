"""
Ingestion service (the OFFLINE pipeline).

    PDF  ->  parse  ->  chunk  ->  embed  ->  save in Qdrant

Endpoints:
    POST /ingest/file       upload one PDF
    POST /ingest/directory  ingest every PDF in the data folder
    GET  /documents         list what is indexed
    GET  /health            are Qdrant and the embedding service reachable?
    GET  /metrics           Prometheus metrics

Indexing only ADDS points to Qdrant, so the online query pipeline keeps
working while documents are being ingested.
"""
import hashlib
import os
import threading
import time
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from prometheus_client import Counter, Gauge, Histogram

import vector_store
from chunking import make_chunks
from embed_client import EmbeddingServiceDown, embed_texts, embedding_service_is_up
from parsing import PARSER_VERSION, InvalidDocumentError, guess_product, parse_pdf
from ragcommon.observability import log_event, setup_observability

# ---- Settings --------------------------------------------------------------
DEFAULT_COLLECTION = os.getenv("QDRANT_COLLECTION", "insurance_policies")
DEFAULT_CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "512"))
DEFAULT_OVERLAP = float(os.getenv("CHUNK_OVERLAP", "0.10"))
DATA_FOLDER = Path(os.getenv("DATA_DIR", "/data/raw"))
MAX_FILE_MB = 50
MAX_PARALLEL_JOBS = int(os.getenv("INGEST_MAX_PARALLEL", "2"))

app = FastAPI(title="Ingestion service")
setup_observability(app)

# ---- Metrics ---------------------------------------------------------------
DOCUMENTS = Counter("rag_ingestion_documents_total",
                    "Documents processed, by result", ["status"])  # indexed / duplicate / failed
FAILURES = Counter("rag_ingestion_failures_total", "Failures, by reason", ["reason"])
CHUNKS_INDEXED = Counter("rag_ingestion_chunks_total", "Chunks saved to Qdrant")
STEP_SECONDS = Histogram("rag_ingestion_step_seconds", "Time spent in each step", ["step"],
                         buckets=[0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300])
JOBS_RUNNING = Gauge("rag_ingestion_jobs_running", "Documents being ingested right now")

# Backpressure: one replica ingests at most MAX_PARALLEL_JOBS files at the same time.
# Extra requests get HTTP 429 ("busy, try again") instead of overloading the service.
job_slots = threading.Semaphore(MAX_PARALLEL_JOBS)


def pick_collection(chunk_size, overlap):
    """
    Default settings use the main collection.
    Experiment settings get their own collection, e.g. "policies_c256_o20",
    so different chunking experiments never mix.
    """
    if chunk_size == DEFAULT_CHUNK_SIZE and overlap == DEFAULT_OVERLAP:
        return DEFAULT_COLLECTION
    return f"policies_c{chunk_size}_o{round(overlap * 100)}"


def ingest_document(file_bytes, file_name, collection, chunk_size, overlap):
    """
    The full pipeline for ONE document.
    Never crashes: any problem is logged and returned as {"status": "failed", ...}.
    """
    # The document ID is a fingerprint (hash) of the file contents + the parser version.
    #   same file, same parser       -> same ID      -> skipped as a duplicate
    #   same file, parser changed    -> new ID       -> re-indexed, old chunks deleted
    #   file content changed         -> new ID       -> re-indexed, old chunks deleted
    doc_id = hashlib.sha256(file_bytes + PARSER_VERSION.encode()).hexdigest()[:16]
    info = {"doc_name": file_name, "doc_id": doc_id, "collection": collection,
            "parser_version": PARSER_VERSION}
    start = time.time()

    try:
        # Step 1: PDF -> paragraphs
        step_start = time.time()
        paragraphs = parse_pdf(file_bytes)
        STEP_SECONDS.labels("parse").observe(time.time() - step_start)

        # Step 2: paragraphs -> chunks
        step_start = time.time()
        chunks = make_chunks(paragraphs, chunk_size, overlap)
        STEP_SECONDS.labels("chunk").observe(time.time() - step_start)

        # Duplicate check: is this exact file already fully indexed?
        vector_store.create_collection_if_missing(collection)
        already_saved = vector_store.count_chunks_of_document(collection, doc_id)
        if already_saved == len(chunks):
            DOCUMENTS.labels("duplicate").inc()
            log_event("duplicate_skipped", **info, chunks=already_saved)
            return {**info, "status": "duplicate", "chunks": already_saved}

        # Step 3: chunks -> vectors
        step_start = time.time()
        vectors = embed_texts([chunk["text"] for chunk in chunks])
        STEP_SECONDS.labels("embed").observe(time.time() - step_start)

        # Step 4: save to Qdrant, then remove any older version of the same file
        step_start = time.time()
        product = guess_product(file_name)
        vector_store.save_chunks(collection, doc_id, file_name, product, chunks, vectors)
        old_chunks_removed = vector_store.delete_old_versions(collection, file_name, doc_id)
        STEP_SECONDS.labels("save").observe(time.time() - step_start)

    except InvalidDocumentError as error:
        return record_failure(info, error.reason, str(error))
    except EmbeddingServiceDown as error:
        return record_failure(info, "embedding_unavailable", str(error))
    except Exception as error:
        return record_failure(info, "unexpected_error", repr(error))

    seconds = time.time() - start
    DOCUMENTS.labels("indexed").inc()
    CHUNKS_INDEXED.inc(len(chunks))
    log_event("document_indexed", **info, chunks=len(chunks),
              old_chunks_removed=old_chunks_removed, seconds=round(seconds, 2),
              chunks_per_second=round(len(chunks) / seconds, 2))
    return {**info, "status": "indexed", "chunks": len(chunks),
            "old_chunks_removed": old_chunks_removed, "seconds": round(seconds, 2)}


def record_failure(info, reason, message):
    DOCUMENTS.labels("failed").inc()
    FAILURES.labels(reason).inc()
    log_event("ingestion_failed", level="ERROR", **info, reason=reason, error=message)
    return {**info, "status": "failed", "reason": reason, "error": message}


def run_job(file_bytes, file_name, collection, chunk_size, overlap):
    """Run ingest_document, but only if a job slot is free (backpressure)."""
    got_slot = job_slots.acquire(timeout=5)
    if not got_slot:
        raise HTTPException(status_code=429, detail="ingestion is busy, try again later")

    JOBS_RUNNING.inc()
    try:
        return ingest_document(file_bytes, file_name, collection, chunk_size, overlap)
    finally:
        JOBS_RUNNING.dec()
        job_slots.release()


# ---- Endpoints -------------------------------------------------------------
@app.post("/ingest/file")
def ingest_file(file: UploadFile = File(...),
                chunk_size: int = DEFAULT_CHUNK_SIZE,
                overlap: float = DEFAULT_OVERLAP):
    file_bytes = file.file.read()
    if len(file_bytes) > MAX_FILE_MB * 1024 * 1024:
        FAILURES.labels("too_large").inc()
        raise HTTPException(status_code=413, detail=f"file is bigger than {MAX_FILE_MB} MB")

    collection = pick_collection(chunk_size, overlap)
    result = run_job(file_bytes, file.filename, collection, chunk_size, overlap)

    if result["status"] == "failed":
        # 503 = a service we depend on is down; 422 = the file itself is bad
        status_code = 503 if result["reason"] == "embedding_unavailable" else 422
        raise HTTPException(status_code=status_code, detail=result)
    return result


@app.post("/ingest/directory")
def ingest_directory(chunk_size: int = DEFAULT_CHUNK_SIZE, overlap: float = DEFAULT_OVERLAP):
    pdf_files = sorted(DATA_FOLDER.glob("*.pdf"))
    if not pdf_files:
        raise HTTPException(status_code=404, detail=f"no PDFs found in {DATA_FOLDER}")

    collection = pick_collection(chunk_size, overlap)
    results = []
    for pdf in pdf_files:
        # One bad file doesn't stop the others.
        results.append(run_job(pdf.read_bytes(), pdf.name, collection, chunk_size, overlap))
    return {"collection": collection, "results": results}


@app.get("/documents")
def documents(collection: str = DEFAULT_COLLECTION):
    if not vector_store.qdrant.collection_exists(collection):
        raise HTTPException(status_code=404, detail=f"collection '{collection}' not found")
    return {"collection": collection, "documents": vector_store.list_documents(collection)}


@app.get("/health")
def health():
    qdrant_ok = vector_store.qdrant_is_up()
    embedding_ok = embedding_service_is_up()
    body = {"qdrant": qdrant_ok, "embedding": embedding_ok}
    if not qdrant_ok:
        raise HTTPException(status_code=503, detail=body)
    return {"status": "ok" if embedding_ok else "degraded", **body}
