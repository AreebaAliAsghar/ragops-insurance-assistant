"""
Score the answered rows with Ragas, using Gemini as the judge model.

Reads  evaluation/results/tmp/combined_50.json   (output of evaluation/run_eval.py)
Writes evaluation/results/ragas_scores.json       (one entry per scored row, resumable)

Only rows with expected_behavior == "answer" are scored. Abstain rows are
measured separately by the abstention check in run_eval.py.

Latency is not a Ragas metric; it is copied from the logged latency_ms.

    .venv\\Scripts\\python scripts\\ragas_eval.py --limit 1          # test on one row
    .venv\\Scripts\\python scripts\\ragas_eval.py                    # score all remaining rows

The script stops cleanly when the Gemini free-tier quota is hit, and a rerun
continues from the rows already saved.
"""
import argparse
import asyncio
import json
import time
from pathlib import Path

from google import genai
from ragas.embeddings import GoogleEmbeddings
from ragas.llms import llm_factory
from ragas.metrics.collections import (
    AnswerCorrectness,
    AnswerRelevancy,
    ContextPrecision,
    ContextRecall,
    Faithfulness,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = ROOT / "evaluation" / "results" / "tmp" / "combined_50.json"
DEFAULT_OUTPUT = ROOT / "evaluation" / "results" / "ragas_scores.json"
INPUT = DEFAULT_INPUT    # overridden by --input
OUTPUT = DEFAULT_OUTPUT  # overridden by --output
ENV_FILE = ROOT / ".env"

# provider name -> (OpenAI-compatible base URL, key name in .env)
OPENAI_COMPATIBLE = {
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY"),
    # Local Ollama server; it ignores the key, so no real key is needed (key name None).
    "ollama": ("http://localhost:11434/v1", None),
}


def read_gemini_key():
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("GEMINI_API_KEY="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("GEMINI_API_KEY is not set in .env")


def load_answer_rows():
    data = json.loads(INPUT.read_text(encoding="utf-8"))
    rows = data["records"]
    return [r for r in rows if r["expected_behavior"] == "answer"]


def load_saved():
    if OUTPUT.exists():
        return {r["id"]: r for r in json.loads(OUTPUT.read_text(encoding="utf-8"))}
    return {}


def save(saved):
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(list(saved.values()), indent=2, ensure_ascii=False), encoding="utf-8")


async def score_row(row, metrics):
    contexts = row["contexts"]
    if isinstance(contexts, str):
        contexts = json.loads(contexts)
    common = dict(user_input=row["question"], response=row["answer"])
    scores = {}
    scores["faithfulness"] = (await metrics["faithfulness"].ascore(
        retrieved_contexts=contexts, **common)).value
    scores["answer_relevancy"] = (await metrics["answer_relevancy"].ascore(**common)).value
    scores["context_precision"] = (await metrics["context_precision"].ascore(
        reference=row["reference_answer"], retrieved_contexts=contexts, user_input=row["question"])).value
    scores["context_recall"] = (await metrics["context_recall"].ascore(
        user_input=row["question"], retrieved_contexts=contexts, reference=row["reference_answer"])).value
    scores["answer_correctness"] = (await metrics["answer_correctness"].ascore(
        reference=row["reference_answer"], **common)).value
    return scores


def read_env_key(name):
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1].strip()
    raise SystemExit(f"{name} is not set in .env")


async def main_async(limit, judge_model, delay, judge_provider="gemini", skip=frozenset()):
    gemini = genai.Client(api_key=read_gemini_key(), http_options={"api_version": "v1beta", "timeout": 120_000})
    if judge_provider in OPENAI_COMPATIBLE:
        # These services expose an OpenAI-compatible API; Ragas talks to them through the openai provider.
        from openai import AsyncOpenAI
        base_url, key_name = OPENAI_COMPATIBLE[judge_provider]
        api_key = read_env_key(key_name) if key_name else "ollama"
        compatible = AsyncOpenAI(base_url=base_url, api_key=api_key)
        llm = llm_factory(judge_model, provider="openai", client=compatible, max_tokens=4096)
    else:
        llm = llm_factory(judge_model, provider="google", client=gemini, max_tokens=4096)
    embeddings = GoogleEmbeddings(client=gemini, model="gemini-embedding-001")
    metrics = {
        "faithfulness": Faithfulness(llm=llm),
        "answer_relevancy": AnswerRelevancy(llm=llm, embeddings=embeddings),
        "context_precision": ContextPrecision(llm=llm),
        "context_recall": ContextRecall(llm=llm),
        "answer_correctness": AnswerCorrectness(llm=llm, embeddings=embeddings),
    }

    saved = load_saved()
    todo = [r for r in load_answer_rows() if r["id"] not in saved and r["id"] not in skip]
    if limit:
        todo = todo[:limit]
    print(f"{len(saved)} rows already scored; {len(todo)} to score with judge {judge_model}")

    for row in todo:
        if not (row.get("answer") or "").strip():
            # The query service returned no answer (e.g. LLM rate limit). Ragas cannot score it; skip, don't stop.
            print(f"{row['id']}: no answer in the input file, skipped")
            continue
        scores = None
        for attempt in range(1, 31):
            try:
                scores = await score_row(row, metrics)
                break
            except Exception as exc:
                text = str(exc)
                transient = any(code in text for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))
                # The judge sometimes returns an empty or runaway structured output; a new call usually succeeds.
                transient = transient or type(exc).__name__ in ("IncompleteOutputException", "InstructorRetryException")
                if transient and attempt < 30:
                    print(f"{row['id']}: temporary error (attempt {attempt}), waiting 120s")
                    time.sleep(120)
                    continue
                print(f"STOPPED at {row['id']}: {type(exc).__name__}: {text[:200]}")
                print("Rerun later; saved rows are kept.")
                break
        if scores is None:
            break
        saved[row["id"]] = {
            "id": row["id"],
            "category": row["category"],
            "question": row["question"],
            "abstained": row["abstained"],
            "scores": scores,
            "latency_ms": row["latency_ms"],
        }
        save(saved)
        print(f"{row['id']}: " + ", ".join(f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}" for k, v in scores.items()))
        time.sleep(delay)

    print(f"Total scored: {len(saved)}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="score at most this many new rows")
    parser.add_argument("--judge-model", default="gemini-2.5-flash-lite")
    parser.add_argument("--judge-provider", default="gemini", choices=["gemini", *OPENAI_COMPATIBLE])
    parser.add_argument("--delay", type=float, default=6.0, help="seconds between rows (free-tier rate limit)")
    parser.add_argument("--skip", default="", help="comma-separated row IDs to leave out, e.g. S11")
    parser.add_argument("--input", default=str(DEFAULT_INPUT), help="run_eval output JSON to score")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="Ragas scores JSON to write")
    args = parser.parse_args()
    global INPUT, OUTPUT
    INPUT, OUTPUT = Path(args.input), Path(args.output)
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}
    asyncio.run(main_async(args.limit, args.judge_model, args.delay, args.judge_provider, skip))


if __name__ == "__main__":
    main()
