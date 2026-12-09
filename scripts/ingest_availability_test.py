"""
Section 5.1: the online pipeline must keep serving while the offline pipeline ingests.

What this does:
  1. sends a few questions through the gateway before ingestion (baseline)
  2. starts a full ingestion of data/raw into a scratch collection (real parsing, OCR,
     embedding and Qdrant writes on the same embedding replicas and Qdrant cluster the
     query service uses), in a background thread
  3. keeps sending questions every --interval seconds until ingestion finishes
  4. sends a few more questions afterwards, then deletes the scratch collection

The production collection (insurance_policies) is only read, never written.

    .venv\\Scripts\\python scripts\\ingest_availability_test.py
    .venv\\Scripts\\python scripts\\ingest_availability_test.py --interval 25 --keep

Results: evaluation/results/ingestion_availability.txt and .json
"""
import argparse
import json
import statistics
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "evaluation" / "dataset" / "eval_questions.json"
OUT_TXT = ROOT / "evaluation" / "results" / "ingestion_availability.txt"
OUT_JSON = ROOT / "evaluation" / "results" / "ingestion_availability.json"

GATEWAY = "http://localhost:8080/query"
INGESTION = "http://localhost:8001"
QDRANT = "http://localhost:6333"
# Overlap 15% is not used by any experiment, so the scratch collection is always fresh.
SCRATCH_CHUNK_SIZE = 512
SCRATCH_OVERLAP = 0.15
SCRATCH_COLLECTION = "policies_c512_o15"


def now():
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def load_questions():
    rows = json.loads(DATASET.read_text(encoding="utf-8"))
    rows = rows["questions"] if isinstance(rows, dict) else rows
    return [r for r in rows if r["expected_behavior"] == "answer" and r["category"] == "simple_factual"]


def ask(question, phase):
    start = time.time()
    record = {"time_utc": now(), "phase": phase, "id": question["id"]}
    try:
        resp = requests.post(GATEWAY, json={"question": question["question"]}, timeout=60)
        record["status"] = resp.status_code
        if resp.ok:
            body = resp.json()
            record["abstained"] = body.get("abstained")
            record["sources"] = len(body.get("sources") or [])
            record["server_ms"] = (body.get("latency_ms") or {}).get("total")
            record["embedding_ms"] = (body.get("latency_ms") or {}).get("embedding")
            record["retrieval_ms"] = (body.get("latency_ms") or {}).get("retrieval")
    except requests.RequestException as error:
        record["status"] = f"error: {type(error).__name__}"
    record["client_s"] = round(time.time() - start, 2)
    print(f"[{record['time_utc']}] {phase:<6} {record['id']}: HTTP {record['status']} in {record['client_s']} s")
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--interval", type=float, default=25.0, help="seconds between questions")
    parser.add_argument("--before", type=int, default=3, help="questions before ingestion starts")
    parser.add_argument("--after", type=int, default=2, help="questions after ingestion ends")
    parser.add_argument("--keep", action="store_true", help="keep the scratch collection afterwards")
    args = parser.parse_args()

    if requests.get(f"{QDRANT}/collections/{SCRATCH_COLLECTION}", timeout=10).ok:
        raise SystemExit(f"{SCRATCH_COLLECTION} already exists; delete it first so ingestion does real work")

    questions = load_questions()
    queue = iter(questions * 10)
    records = []

    for _ in range(args.before):
        records.append(ask(next(queue), "before"))
        time.sleep(args.interval)

    ingest = {"done": False}

    def run_ingestion():
        ingest["started"] = now()
        t0 = time.time()
        try:
            resp = requests.post(f"{INGESTION}/ingest/directory",
                                 params={"chunk_size": SCRATCH_CHUNK_SIZE, "overlap": SCRATCH_OVERLAP},
                                 timeout=1800)
            ingest["status"] = resp.status_code
            ingest["body"] = resp.json()
        except requests.RequestException as error:
            ingest["status"] = f"error: {type(error).__name__}"
        ingest["seconds"] = round(time.time() - t0, 1)
        ingest["finished"] = now()
        ingest["done"] = True

    worker = threading.Thread(target=run_ingestion, daemon=True)
    worker.start()
    print(f"[{now()}] ingestion started into {SCRATCH_COLLECTION}")
    time.sleep(3)

    while not ingest["done"]:
        records.append(ask(next(queue), "during"))
        waited = 0.0
        while waited < args.interval and not ingest["done"]:
            time.sleep(1)
            waited += 1
    worker.join()
    print(f"[{now()}] ingestion finished: HTTP {ingest['status']} in {ingest['seconds']} s")

    for _ in range(args.after):
        time.sleep(args.interval)
        records.append(ask(next(queue), "after"))

    if not args.keep:
        requests.delete(f"{QDRANT}/collections/{SCRATCH_COLLECTION}", timeout=30)

    # ---- report -------------------------------------------------------------
    files = (ingest.get("body") or {}).get("results") or []
    lines = ["Section 5.1: online availability during ingestion",
             f"Run: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
             f"Ingestion: all PDFs in data/raw into scratch collection {SCRATCH_COLLECTION} "
             f"({SCRATCH_CHUNK_SIZE} tokens, {int(SCRATCH_OVERLAP * 100)}% overlap), "
             f"{ingest['started']} to {ingest['finished']} UTC, {ingest['seconds']} s, HTTP {ingest['status']}"]
    for f in files:
        lines.append(f"  {f.get('doc_name')}: {f.get('status')}, {f.get('chunks')} chunks, {f.get('seconds')} s")
    lines.append(f"Queries: production collection insurance_policies through the gateway, one every {args.interval:.0f} s")
    lines.append("")
    lines.append(f"{'phase':<7} {'queries':>7} {'HTTP 200':>8} {'median s':>9} {'max s':>6} {'median embed+retrieve ms':>25}")
    for phase in ("before", "during", "after"):
        rs = [r for r in records if r["phase"] == phase]
        if not rs:
            continue
        ok = [r for r in rs if r["status"] == 200]
        lat = [r["client_s"] for r in ok]
        er = [r["embedding_ms"] + r["retrieval_ms"] for r in ok
              if r.get("embedding_ms") is not None and r.get("retrieval_ms") is not None]
        lines.append(f"{phase:<7} {len(rs):>7} {len(ok):>8} "
                     f"{statistics.median(lat) if lat else 0:>9.2f} {max(lat) if lat else 0:>6.2f} "
                     f"{statistics.median(er) if er else 0:>25.0f}")
    lines.append("")
    lines.append("Every query:")
    for r in records:
        lines.append(f"  {r['time_utc']} {r['phase']:<6} {r['id']:<4} HTTP {r['status']}  {r['client_s']} s  "
                     f"abstained={r.get('abstained')}  sources={r.get('sources')}")
    during = [r for r in records if r["phase"] == "during"]
    failed = [r for r in during if r["status"] != 200]
    lines.append("")
    lines.append(f"RESULT: {len(during) - len(failed)} of {len(during)} queries during ingestion succeeded"
                 + (" (PASS)" if during and not failed else " (CHECK)"))

    OUT_TXT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    OUT_JSON.write_text(json.dumps({"ingestion": ingest, "queries": records}, indent=2), encoding="utf-8")
    print("\n".join(lines))
    print(f"\nwritten to {OUT_TXT}")


if __name__ == "__main__":
    main()
