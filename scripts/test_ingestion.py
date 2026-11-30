"""
Tests for the offline pipeline (assignment sections 3.1 and 9).

Checks that:
  1. all policy PDFs can be ingested
  2. uploading the same PDF again does NOT create duplicates
  3. invalid files (not a PDF, a corrupt PDF, an empty file) are rejected with
     a clear error, and the ingestion service keeps running afterwards

Run (with docker compose up):
    python scripts/test_ingestion.py
"""
import sys
import time
from pathlib import Path

import httpx

INGESTION_URL = "http://localhost:8001"
DATA_FOLDER = Path(__file__).parent.parent / "data" / "raw"

passed = 0
failed = 0


def check(name, condition, details=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}   {details}")


def upload(file_name, content):
    files = {"file": (file_name, content, "application/pdf")}
    return httpx.post(f"{INGESTION_URL}/ingest/file", files=files, timeout=600)


def total_chunks():
    response = httpx.get(f"{INGESTION_URL}/documents", timeout=30)
    if response.status_code != 200:
        return 0
    return sum(doc["chunks"] for doc in response.json()["documents"])


# ---------------------------------------------------------------------------
print("\n1. Ingest every policy PDF")
start = time.time()
response = httpx.post(f"{INGESTION_URL}/ingest/directory", timeout=1800)
check("directory ingestion returns 200", response.status_code == 200, response.text[:300])

for result in response.json().get("results", []):
    print(f"        {result['doc_name']:<50} {result['status']:<10} chunks={result.get('chunks')}")
    check(f"{result['doc_name']} indexed", result["status"] in ("indexed", "duplicate"),
          result.get("error", ""))
print(f"        took {time.time() - start:.1f}s")

chunks_before = total_chunks()
print(f"        total chunks in Qdrant: {chunks_before}")

# ---------------------------------------------------------------------------
print("\n2. Upload a document that is already indexed")
motor_pdf = DATA_FOLDER / "Motor-Insurance-Policy-Wording.pdf"
response = upload(motor_pdf.name, motor_pdf.read_bytes())
check("duplicate upload returns 200", response.status_code == 200, response.text[:300])
check("status is 'duplicate'", response.json().get("status") == "duplicate", response.text[:300])
check("chunk count unchanged", total_chunks() == chunks_before,
      f"before={chunks_before} after={total_chunks()}")

# ---------------------------------------------------------------------------
print("\n3. Upload invalid documents")
bad_files = {
    "not_a_pdf.pdf": b"This is just a text file pretending to be a PDF.",
    "corrupt.pdf": b"%PDF-1.4\n this is garbage, not a real PDF structure \x00\x01\x02",
    "empty.pdf": b"",
}
for file_name, content in bad_files.items():
    response = upload(file_name, content)
    reason = response.json().get("detail", {}).get("reason") if response.status_code == 422 else None
    check(f"{file_name} rejected with 422 (reason={reason})", response.status_code == 422,
          f"got {response.status_code}: {response.text[:200]}")

health = httpx.get(f"{INGESTION_URL}/health", timeout=10)
check("ingestion service still healthy after bad uploads", health.status_code == 200, health.text)
check("chunk count unchanged after bad uploads", total_chunks() == chunks_before)

# ---------------------------------------------------------------------------
print(f"\nResult: {passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
