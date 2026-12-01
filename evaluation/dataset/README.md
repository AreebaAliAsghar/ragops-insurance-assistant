# Evaluation dataset

`eval_questions.json` holds 50 questions for testing the RAG system, in the categories the assignment requires.

| Category | Count | What it tests |
|---|---|---|
| simple_factual | 15 | One fact: a limit, age, deductible or deadline |
| complex_conditional | 10 | Conditions and exceptions within one policy |
| cross_document | 10 | Answers that need two to four policy documents |
| exclusions_limitations | 5 | What is NOT covered |
| unanswerable | 5 | Insurance questions the documents do not answer |
| irrelevant | 5 | Off-topic questions |

## Fields

- `expected_behavior`: `answer` (the system must answer from the policies) or `abstain` (it must refuse).
- `reference_answer`: the expected answer, written from the policy text.
- `sources`: the policy file and page(s) where the answer is found.
- `from_assignment_brief`: `true` for the questions given in the assignment.
- `verified`: `false` until a person has checked the reference answer against the PDF.

## Verifying the dataset

1. Run `python scripts/validate_dataset.py` to check counts, fields and cited pages.
2. For each row, open the cited PDF page and confirm the reference answer.
3. Set `"verified": true` only for rows you have checked yourself.

Known limitations:
- Home, Motor and Personal Accident PDFs are scanned images read with OCR, so page numbers may be off by one.
- The domestic travel policy gives two different proof-of-ownership limits (PKR 10,000 and PKR 2,000). No question depends on this.
- Some depreciation table values in the Motor PDF are garbled by OCR. Check S13 against the original before relying on it.
