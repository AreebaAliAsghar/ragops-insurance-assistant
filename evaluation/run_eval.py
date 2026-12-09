"""
Runs the evaluation questions through the real /query endpoint and saves
everything needed for scoring.

    python evaluation/run_eval.py --limit 3 --out evaluation/results/dry_run.json
    python evaluation/run_eval.py --out evaluation/results/run_default.json

What it does, for each question in evaluation/dataset/eval_questions.json:
  1. sends it to POST /query (through the gateway by default)
  2. records the answer, the abstain flag, the retrieved chunks (the Ragas
     "contexts") and the latency that the query service itself reports
  3. checks whether the abstain decision was correct (abstain rows should
     abstain, answer rows should not)

Ragas metric scoring (faithfulness, relevancy, precision, recall, correctness)
is a separate step that reads the file this script writes.

Only the Python standard library is used, so this runs on the host without
installing anything.
"""
import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "evaluation" / "dataset" / "eval_questions.json"
DEFAULT_URL = "http://localhost:8080/query"  # the gateway, which load-balances the query replicas
RETRY_STATUSES = {429, 502, 503, 504}        # busy, bad gateway, unavailable: worth retrying
MAX_ATTEMPTS = 3


def ask_query(url, question, top_k, collection):
    """Send one question to /query. Returns (response_dict, error_message)."""
    # include_retrieved: keep the chunks even on an abstention, so Ragas can score them
    body = json.dumps({"question": question, "top_k": top_k, "collection": collection,
                       "include_retrieved": True}).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.load(response), None
        except urllib.error.HTTPError as error:
            last_error = f"HTTP {error.code}: {error.read().decode(errors='replace')[:200]}"
            if error.code not in RETRY_STATUSES:
                break  # a 4xx other than 429 will not fix itself
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = f"{type(error).__name__}: {error}"
        if attempt < MAX_ATTEMPTS:
            # Back off 30 s, then 60 s: the Groq free tier allows 8,000 tokens per minute and one
            # RAG query uses about 3,000-4,000, so a retry must wait for the next minute's window.
            time.sleep(30 * attempt)
    return None, last_error


def abstain_correct(expected_behavior, abstained):
    """True when the system did what the dataset expects. Answer rows need an answer."""
    if expected_behavior == "abstain":
        return abstained
    if expected_behavior == "answer":
        return not abstained
    return None


def run_row(row, url, top_k, collection):
    """Run one dataset row and return the record that goes into the results file."""
    record = {
        "id": row["id"],
        "category": row["category"],
        "question": row["question"],
        "expected_behavior": row["expected_behavior"],
        "reference_answer": row["reference_answer"],
        "reference_sources": row.get("sources", []),
        "verified": row.get("verified", False),
    }
    response, error = ask_query(url, row["question"], top_k, collection)
    if error is not None:
        record.update({"error": error, "answer": None, "abstained": None,
                       "contexts": [], "retrieved": [], "latency_ms": None,
                       "usage": None, "abstain_correct": None})
        return record

    abstained = bool(response.get("abstained"))
    sources = response.get("sources", [])
    record.update({
        "error": None,
        "request_id": response.get("request_id"),
        "answer": response.get("answer"),
        "abstained": abstained,
        # Ragas needs the full chunk text as "contexts"
        "contexts": [source.get("text", "") for source in sources],
        "retrieved": [
            {"doc_name": s.get("doc_name"), "page": s.get("page"),
             "section": s.get("section"), "score": s.get("score")}
            for s in sources
        ],
        # Latency comes from the query service itself (application instrumentation)
        "latency_ms": response.get("latency_ms"),
        "usage": response.get("usage"),
        "abstain_correct": abstain_correct(row["expected_behavior"], abstained),
    })
    return record


def summarise(records):
    """Simple counts that are easy to read before running the Ragas step."""
    answered = [r for r in records if r["error"] is None]
    abstain_rows = [r for r in answered if r["expected_behavior"] == "abstain"]
    answer_rows = [r for r in answered if r["expected_behavior"] == "answer"]
    return {
        "questions": len(records),
        "errors": len(records) - len(answered),
        "abstention_correct": sum(1 for r in answered if r["abstain_correct"]),
        "abstain_rows": len(abstain_rows),
        "answer_rows": len(answer_rows),
        "answer_rows_abstained": sum(1 for r in answer_rows if r["abstained"]),
        "abstain_rows_answered": sum(1 for r in abstain_rows if not r["abstained"]),
        "unverified_reference_answers": sum(1 for r in records if not r["verified"]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=DEFAULT_URL, help="the /query endpoint")
    parser.add_argument("--top-k", type=int, default=5, help="chunks to retrieve per question")
    parser.add_argument("--collection", default="insurance_policies", help="Qdrant collection to search")
    parser.add_argument("--limit", type=int, default=None, help="only run the first N questions (dry run)")
    parser.add_argument("--ids", default=None, help="only run these question IDs, e.g. I02,I03 (comma-separated)")
    parser.add_argument("--delay", type=float, default=20.0,
                        help="seconds to wait between questions (Groq free tier allows ~2-3 queries per minute)")
    parser.add_argument("--out", required=True, help="where to write the results JSON")
    args = parser.parse_args()

    rows = json.loads(DATASET.read_text(encoding="utf-8"))
    if args.ids:
        wanted = [item.strip() for item in args.ids.split(",") if item.strip()]
        rows = [row for row in rows if row["id"] in wanted]
        missing = set(wanted) - {row["id"] for row in rows}
        if missing:
            raise SystemExit(f"Unknown question IDs: {sorted(missing)}")
    if args.limit is not None:
        rows = rows[: args.limit]

    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    records = []
    for index, row in enumerate(rows, start=1):
        print(f"[{index}/{len(rows)}] {row['id']} {row['question'][:70]}", flush=True)
        records.append(run_row(row, args.url, args.top_k, args.collection))
        if index < len(rows):
            time.sleep(args.delay)

    output = {
        "config": {
            "url": args.url,
            "top_k": args.top_k,
            "collection": args.collection,
            "dataset": str(DATASET.relative_to(ROOT)),
            "started_utc": started,
        },
        "summary": summarise(records),
        "records": records,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(output["summary"], indent=2))
    print(f"Saved to {out_path}")


if __name__ == "__main__":
    main()
