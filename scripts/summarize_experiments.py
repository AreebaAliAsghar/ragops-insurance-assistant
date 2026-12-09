"""
Build the section 7.2 experiment table from the saved Ragas scores.

    .venv\\Scripts\\python scripts\\summarize_experiments.py

Reads evaluation/results/experiments/exp_<config>.json (answers) and
ragas_exp_<config>.json (scores), and writes evaluation/results/experiments_7_2.md.

Every configuration is averaged over the SAME rows (COMMON_IDS), so the
numbers are comparable. A configuration missing any of those rows is
reported with the rows it has and flagged, never filled in.
"""
import json
import math
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / "evaluation" / "results" / "experiments"
OUT = ROOT / "evaluation" / "results" / "experiments_7_2.md"

COMMON_IDS = ["S01", "S04", "S07", "S10", "C01"]
METRICS = ["faithfulness", "answer_relevancy", "context_precision", "context_recall", "answer_correctness"]
CONFIGS = [
    # (file name, label, parameter changed)
    ("c512_o10_k5", "Baseline: 512 tokens, 10% overlap, top-k 5", "-"),
    ("c256_o10_k5", "256 tokens, 10% overlap, top-k 5", "chunk size"),
    ("c512_o0_k5", "512 tokens, 0% overlap, top-k 5", "overlap"),
    ("c512_o10_k3", "512 tokens, 10% overlap, top-k 3", "top-k"),
]


def is_number(value):
    return isinstance(value, (int, float)) and not (isinstance(value, float) and math.isnan(value))


def mean(values):
    values = [v for v in values if is_number(v)]
    return sum(values) / len(values) if values else None


def fmt(value, digits=2):
    return "n/a" if value is None else f"{value:.{digits}f}"


def summarize(name):
    path = TMP / f"ragas_exp_{name}.json"
    if not path.exists():
        return None
    rows = {r["id"]: r for r in json.loads(path.read_text(encoding="utf-8"))}
    used = [rows[i] for i in COMMON_IDS if i in rows]
    result = {m: mean([r["scores"][m] for r in used]) for m in METRICS}
    totals = [(r.get("latency_ms") or {}).get("total") for r in used]
    totals = sorted(v / 1000 for v in totals if is_number(v))
    result["latency_s"] = mean(totals)
    result["median_latency_s"] = statistics.median(totals) if totals else None
    # Prompt size comes from the answers file (the Ragas file has no token usage).
    answers_path = TMP / f"exp_{name}.json"
    tokens = []
    if answers_path.exists():
        records = json.loads(answers_path.read_text(encoding="utf-8"))["records"]
        tokens = [(r.get("usage") or {}).get("input_tokens") for r in records if r["id"] in COMMON_IDS]
    result["input_tokens"] = mean(tokens)
    result["rows"] = len(used)
    result["missing"] = [i for i in COMMON_IDS if i not in rows]
    return result


def main():
    lines = [
        "# Section 7.2: experiment results",
        "",
        f"Rows compared (same for every configuration): {', '.join(COMMON_IDS)}.",
        "Judge: gemini-3.1-flash-lite (Ragas). Answers: Groq openai/gpt-oss-20b via the query service.",
        "Latency is the end-to-end /query time for those rows, from the logged latency_ms. The mean is",
        "sensitive to Groq rate-limit retries on single rows, so the median is shown as well.",
        "Prompt tokens is the mean LLM input size, which drives both cost and the Groq per-minute budget.",
        "",
        "| Config | Parameter changed | Faithfulness | Relevancy | Precision | Recall | Answer correctness "
        "| Avg latency | Median latency | Prompt tokens | Rows |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    notes = []
    for name, label, param in CONFIGS:
        s = summarize(name)
        if s is None:
            lines.append(f"| {label} | {param} | not measured | | | | | | | | 0/{len(COMMON_IDS)} |")
            notes.append(f"- {label}: no scores file; not measured.")
            continue
        lines.append(
            f"| {label} | {param} | " + " | ".join(fmt(s[m]) for m in METRICS)
            + f" | {fmt(s['latency_s'], 1)} s | {fmt(s['median_latency_s'], 1)} s"
            + f" | {fmt(s['input_tokens'], 0)} | {s['rows']}/{len(COMMON_IDS)} |"
        )
        if s["missing"]:
            notes.append(f"- {label}: missing {', '.join(s['missing'])} "
                         "(no answer from the query service, usually the Groq per-minute limit).")
    if notes:
        lines += ["", "Notes:"] + notes
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    print(f"\nwritten to {OUT}")


if __name__ == "__main__":
    main()
