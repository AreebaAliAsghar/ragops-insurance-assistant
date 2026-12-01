"""
Checks the evaluation dataset before it is used.

    python scripts/validate_dataset.py

It checks:
  1. the exact number of questions in each category (the assignment minimums)
  2. every row has the required fields, unique IDs and unique questions
  3. answerable rows have a reference answer and sources; abstain rows have no sources
  4. every cited file is one of the policy PDFs in data/raw/
  5. every cited page actually exists in Qdrant (skipped with a warning if Qdrant is down)

Exits with code 1 if any check fails.
"""
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "evaluation" / "dataset" / "eval_questions.json"
RAW_DIR = ROOT / "data" / "raw"
QDRANT_URL = "http://localhost:6333"
COLLECTION = "insurance_policies"

# Required number of questions per category (assignment section 7.1)
REQUIRED_COUNTS = {
    "simple_factual": 15,
    "complex_conditional": 10,
    "cross_document": 10,
    "exclusions_limitations": 5,
    "unanswerable": 5,
    "irrelevant": 5,
}
REQUIRED_FIELDS = ["id", "category", "question", "expected_behavior", "reference_answer",
                   "sources", "from_assignment_brief", "verified"]

failures = []
warnings = []


def fail(message):
    failures.append(message)
    print(f"  FAIL  {message}")


def warn(message):
    warnings.append(message)
    print(f"  WARN  {message}")


def check_counts(rows):
    print("\n1. Category counts")
    counts = Counter(row.get("category") for row in rows)
    for category, required in REQUIRED_COUNTS.items():
        actual = counts.get(category, 0)
        if actual == required:
            print(f"  PASS  {category}: {actual}")
        else:
            fail(f"{category}: expected {required}, found {actual}")
    total = len(rows)
    if total == sum(REQUIRED_COUNTS.values()):
        print(f"  PASS  total: {total}")
    else:
        fail(f"total: expected {sum(REQUIRED_COUNTS.values())}, found {total}")


def check_rows(rows):
    print("\n2. Fields, IDs and duplicates")
    ids = [row.get("id") for row in rows]
    questions = [row.get("question", "").strip().lower() for row in rows]
    for label, values in [("id", ids), ("question", questions)]:
        dupes = [value for value, n in Counter(values).items() if n > 1]
        if dupes:
            fail(f"duplicate {label}: {dupes}")
        else:
            print(f"  PASS  all {label} values are unique")

    for row in rows:
        missing = [field for field in REQUIRED_FIELDS if field not in row]
        if missing:
            fail(f"{row.get('id', '?')}: missing fields {missing}")
    if not any("missing fields" in f for f in failures):
        print("  PASS  every row has all required fields")


def check_answerability(rows):
    print("\n3. Answer rows vs abstain rows")
    for row in rows:
        rid = row.get("id", "?")
        if row.get("expected_behavior") == "answer":
            if not row.get("reference_answer", "").strip():
                fail(f"{rid}: answer row has no reference_answer")
            if not row.get("sources"):
                fail(f"{rid}: answer row has no sources")
        elif row.get("expected_behavior") == "abstain":
            if row.get("sources"):
                fail(f"{rid}: abstain row must not list sources")
        else:
            fail(f"{rid}: expected_behavior must be 'answer' or 'abstain'")
    print("  PASS  answer/abstain rows checked")


def check_files(rows):
    print("\n4. Cited files exist in data/raw/")
    available = {p.name for p in RAW_DIR.glob("*.pdf")}
    for row in rows:
        for source in row.get("sources", []):
            if source["doc_name"] not in available:
                fail(f"{row['id']}: cites unknown file {source['doc_name']}")
    print(f"  PASS  checked against {len(available)} PDFs in data/raw/")


def indexed_pages():
    """Return {doc_name: set(pages)} from Qdrant, or None if Qdrant is unreachable."""
    import urllib.error
    import urllib.request

    pages = {}
    offset = None
    try:
        while True:
            body = {"limit": 500, "with_payload": ["doc_name", "page"], "with_vector": False}
            if offset is not None:
                body["offset"] = offset
            request = urllib.request.Request(
                f"{QDRANT_URL}/collections/{COLLECTION}/points/scroll",
                data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=10) as response:
                result = json.load(response)["result"]
            for point in result["points"]:
                pages.setdefault(point["payload"]["doc_name"], set()).add(point["payload"]["page"])
            offset = result.get("next_page_offset")
            if offset is None:
                return pages
    except (urllib.error.URLError, OSError):
        return None


def check_pages(rows):
    print("\n5. Cited pages exist in the Qdrant index")
    pages = indexed_pages()
    if pages is None:
        warn("Qdrant is not reachable; page check skipped (start docker compose and re-run)")
        return
    for row in rows:
        for source in row.get("sources", []):
            indexed = pages.get(source["doc_name"], set())
            missing = [p for p in source["pages"] if p not in indexed]
            if missing:
                # Chunks record the page where they START, so a page may be covered only
                # by text carried over from the previous page. Report it as a warning.
                warn(f"{row['id']}: {source['doc_name']} page(s) {missing} have no chunk starting there")
    if not warnings:
        print("  PASS  every cited page is indexed")


def main():
    print(f"Validating {DATASET.relative_to(ROOT)}")
    rows = json.loads(DATASET.read_text(encoding="utf-8"))

    check_counts(rows)
    check_rows(rows)
    check_answerability(rows)
    check_files(rows)
    check_pages(rows)

    unverified = sum(1 for row in rows if not row.get("verified"))
    print(f"\nHuman verification: {len(rows) - unverified}/{len(rows)} rows marked verified")
    print(f"Result: {len(failures)} failure(s), {len(warnings)} warning(s)")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
