"""
Helps a person verify the reference answers in evaluation/dataset/eval_questions.json.

The script never decides that an answer is correct. It only shows you the
question, the reference answer and the cited PDF pages, so you can check them.

    python scripts/verify_row.py --list              # status of every row
    python scripts/verify_row.py --next              # show the next unverified row
    python scripts/verify_row.py --id S01            # show one row
    python scripts/verify_row.py --id S01 --mark     # after you have checked it, confirm and save

For each cited page it prints the text layer of the page, and renders the page
as a PNG in evaluation/results/tmp/verify/ so you can compare it with the
reference answer by eye. The scanned policies (Home, Motor, Personal Accident)
have no text layer, so for those pages open the PNG.

Only the rows you confirm with --mark are changed to "verified": true.
"""
import argparse
import json
import re
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
DATASET = ROOT / "evaluation" / "dataset" / "eval_questions.json"
RAW_DIR = ROOT / "data" / "raw"
PNG_DIR = ROOT / "evaluation" / "results" / "tmp" / "verify"
RENDER_DPI = 110


def load_rows():
    return json.loads(DATASET.read_text(encoding="utf-8"))


def set_verified_flag(row_id):
    """Change only the "verified" value of one row, leaving the rest of the file byte-for-byte unchanged."""
    text = DATASET.read_bytes().decode("utf-8")
    start = text.index(f'"id": "{row_id}"')
    next_row = re.search(r'\n  \{\n    "id": "', text[start:])
    end = start + next_row.start() if next_row else len(text)
    block = text[start:end]
    if block.count('"verified": false') != 1:
        raise SystemExit(f"{row_id}: expected exactly one '\"verified\": false' line; file not changed")
    block = block.replace('"verified": false', '"verified": true')
    DATASET.write_bytes((text[:start] + block + text[end:]).encode("utf-8"))


def show_list(rows):
    for row in rows:
        status = "verified" if row.get("verified") else "pending"
        print(f"{row['id']:4} {status:9} {row['category']:24} {row['question'][:70]}")
    done = sum(1 for row in rows if row.get("verified"))
    print(f"\n{done} of {len(rows)} verified")


def show_row(row):
    print("=" * 78)
    print(f"{row['id']}  ({row['category']}, expected: {row['expected_behavior']})")
    print(f"QUESTION:  {row['question']}")
    print(f"REFERENCE: {row['reference_answer']}")
    print("-" * 78)

    if not row.get("sources"):
        print("No sources cited (abstain row). Check that the policies do not answer the question.")
        print("Search the PDFs in data/raw/ for the topic before confirming.")
        return

    PNG_DIR.mkdir(parents=True, exist_ok=True)
    for source in row["sources"]:
        pdf_path = RAW_DIR / source["doc_name"]
        pdf = pymupdf.open(pdf_path)
        for page_number in source["pages"]:
            page = pdf[page_number - 1]  # the dataset uses 1-based page numbers
            text = page.get_text("text", sort=True).strip()
            png_name = f"{row['id']}_{pdf_path.stem}_p{page_number}.png"
            page.get_pixmap(dpi=RENDER_DPI).save(PNG_DIR / png_name)

            print(f"\n[{source['doc_name']}, page {page_number}]")
            if text:
                print(text)
            else:
                print("(no text layer: scanned page, open the PNG instead)")
            print(f"PNG: {PNG_DIR / png_name}")
        pdf.close()


def mark_verified(rows, row_id):
    answer = input(f"Have you checked {row_id} against the PDF? Type YES to mark it verified: ")
    if answer.strip() != "YES":
        print("Not marked. Nothing changed.")
        return
    set_verified_flag(row_id)
    print(f"{row_id} marked verified and saved.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true", help="show the status of every row")
    group.add_argument("--next", action="store_true", help="show the next unverified row")
    group.add_argument("--id", help="show one row, e.g. S01")
    parser.add_argument("--mark", action="store_true", help="after checking, mark the row verified (asks for YES)")
    args = parser.parse_args()

    rows = load_rows()
    if args.list:
        show_list(rows)
        return

    if args.next:
        row = next((r for r in rows if not r.get("verified")), None)
        if row is None:
            print("All rows are verified.")
            return
    else:
        row = next((r for r in rows if r["id"] == args.id), None)
        if row is None:
            raise SystemExit(f"No row with id {args.id}")

    show_row(row)
    if args.mark:
        mark_verified(rows, row["id"])


if __name__ == "__main__":
    main()
