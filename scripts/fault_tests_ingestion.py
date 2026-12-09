"""
Ingestion-side fault tests (assignment section 9), run against the live ingestion service.

    .venv\\Scripts\\python scripts\\fault_tests_ingestion.py

Covers:
  - invalid document uploaded  -> rejected or logged as failed, service still healthy
  - duplicate document uploaded -> reported as duplicate, nothing re-indexed

These tests write nothing new: the duplicate upload is skipped by the ingestion
service, and the invalid upload fails before any chunk is saved.
The Qdrant node failure test is separate, because it stops a running node.
"""
import json
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
INGEST = "http://localhost:8001"
RAW = ROOT / "data" / "raw"


def check(name, ok, detail):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return ok


def test_invalid_document():
    # A plain text file named like a PDF is not a valid PDF.
    files = {"file": ("not_a_real_policy.pdf", b"this is not a pdf", "application/pdf")}
    r = requests.post(f"{INGEST}/ingest/file", files=files, timeout=120)
    body = r.text[:200]
    # Accept either a clean 4xx/5xx rejection or a 200 that reports status "failed".
    rejected = r.status_code >= 400
    reported_failed = False
    if r.status_code == 200:
        try:
            reported_failed = r.json().get("status") == "failed"
        except ValueError:
            pass
    ok = rejected or reported_failed
    ok = check("invalid document is rejected or logged as failed", ok,
               f"HTTP {r.status_code}, body: {body}")
    health = requests.get(f"{INGEST}/health", timeout=30)
    ok = check("service still healthy after invalid upload", health.status_code == 200,
               f"health HTTP {health.status_code}") and ok
    return ok


def test_duplicate_document():
    pdf = next(iter(sorted(RAW.glob("*.pdf"))), None)
    if pdf is None:
        return check("duplicate document skipped", False, f"no PDFs in {RAW}")
    with pdf.open("rb") as f:
        r = requests.post(f"{INGEST}/ingest/file", files={"file": (pdf.name, f, "application/pdf")}, timeout=600)
    if r.status_code != 200:
        return check("duplicate document skipped", False, f"HTTP {r.status_code}: {r.text[:200]}")
    status = r.json().get("status")
    return check("duplicate document skipped", status == "duplicate",
                 f"{pdf.name} -> status '{status}'")


def main():
    results = [test_invalid_document(), test_duplicate_document()]
    passed = sum(results)
    print(f"\n{passed}/{len(results)} ingestion fault tests passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
