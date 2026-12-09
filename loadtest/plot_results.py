"""
Turn Locust's per-run CSV output into the comparison graphs assignment
section 8 asks for: throughput, latency and error rate vs. concurrent
users, compared across 1/2/4 query replicas.

Results live in two separate subfolders, never mixed, because they answer
different questions:
  - results/real/  -- actual Groq-backed answers (LLM_MODE=real). This is
    "real end-to-end RAG performance" -- but Groq's free tier caps
    openai/gpt-oss-20b at 8000 tokens/minute, and our prompts run
    ~2800-3300 tokens, so only ~2-3 real queries/minute can succeed system
    -wide no matter how many replicas run. These numbers mostly measure
    Groq's rate limit, not our scaling.
  - results/stub/  -- LLM_MODE=stub (see services/query/llm_client.py).
    Measures our own infrastructure's scaling (embedding, retrieval, the
    query service) with a fixed simulated LLM delay standing in for
    generation, uncontaminated by the external rate limit.

Usage:  python loadtest/plot_results.py <real|stub>

Expects one `*_stats.csv` file per (users, replicas) run in that subfolder,
named exactly as run_sweep.sh produces them:

    loadtest/results/<real|stub>/u1_replicas1_stats.csv
    loadtest/results/<real|stub>/u10_replicas1_stats.csv
    ...
    loadtest/results/<real|stub>/u100_replicas4_stats.csv

Run the sweep with:  bash loadtest/run_sweep.sh <real|stub>
"""
import csv
import re
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

FILENAME_RE = re.compile(r"^u(\d+)_replicas(\d+)_stats\.csv$")


def safe_float(value, default=0.0):
    """Locust writes 'N/A' for percentile/average columns when a run had
    zero completed requests (e.g. every request timed out mid-flight).
    Treat that as 0 rather than crashing -- it's a real, reportable result
    (the service was too overloaded to finish any request in the run
    window), not missing data."""
    try:
        return float(value)
    except ValueError:
        return default


def load_runs(results_dir):
    """Return one dict per run, with users/replicas/throughput/latency/errors."""
    runs = []
    for path in sorted(results_dir.glob("u*_replicas*_stats.csv")):
        match = FILENAME_RE.match(path.name)
        if not match:
            continue
        users, replicas = int(match.group(1)), int(match.group(2))

        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        # Locust's final row per run is always the "Aggregated" totals across
        # every named request -- that's the one number per metric we want.
        aggregated = next((r for r in rows if r["Name"] == "Aggregated"), None)
        if aggregated is None:
            print(f"skipping {path.name}: no 'Aggregated' row found")
            continue

        request_count = int(aggregated["Request Count"])
        failure_count = int(aggregated["Failure Count"])
        runs.append({
            "users": users,
            "replicas": replicas,
            "throughput": safe_float(aggregated["Requests/s"]),
            "avg_latency_ms": safe_float(aggregated["Average Response Time"]),
            "p95_latency_ms": safe_float(aggregated["95%"]),
            "error_rate_pct": 100 * failure_count / request_count if request_count else 0.0,
            "completed_requests": request_count,
        })
    return runs


def load_resources(results_dir):
    """Return {(users, replicas): row} from resources.csv (capture_resources.py),
    or {} if that file doesn't exist yet (older runs, captured before this
    tooling existed)."""
    path = results_dir / "resources.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return {(int(r["users"]), int(r["replicas"])): r for r in rows}


def plot_metric(runs, metric, ylabel, title, out_path):
    plt.figure(figsize=(8, 5))
    for replicas in sorted(set(r["replicas"] for r in runs)):
        series = sorted((r["users"], r.get(metric, 0.0)) for r in runs if r["replicas"] == replicas)
        if not series:
            continue
        xs, ys = zip(*series)
        plt.plot(xs, ys, marker="o", label=f"{replicas} replica(s)")
    plt.xlabel("Concurrent users")
    plt.ylabel(ylabel)
    plt.title(title)
    plt.legend()
    plt.grid(True, alpha=0.3)
    plt.tight_layout()
    plt.savefig(out_path, dpi=150)
    plt.close()
    print(f"wrote {out_path}")


def write_summary_csv(runs, out_path, has_resources):
    fieldnames = ["users", "replicas", "throughput", "avg_latency_ms", "p95_latency_ms",
                  "error_rate_pct", "completed_requests"]
    if has_resources:
        fieldnames += ["query_cpu_avg_pct", "query_cpu_max_pct", "query_mem_avg_mb", "query_mem_max_mb",
                       "embedding_cpu_avg_pct", "embedding_cpu_max_pct", "embedding_mem_avg_mb",
                       "embedding_mem_max_mb"]
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in sorted(runs, key=lambda r: (r["replicas"], r["users"])):
            writer.writerow(row)
    print(f"wrote {out_path}")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("real", "stub"):
        print("Usage: python loadtest/plot_results.py <real|stub>")
        sys.exit(1)

    mode = sys.argv[1]
    results_dir = Path(__file__).parent / "results" / mode

    runs = load_runs(results_dir)
    if not runs:
        print(f"No run CSVs found in {results_dir}. Run the workload sweep first: "
              f"bash loadtest/run_sweep.sh {mode}")
        return

    resources = load_resources(results_dir)
    has_resources = bool(resources)
    if has_resources:
        for run in runs:
            row = resources.get((run["users"], run["replicas"]))
            if row:
                for key, value in row.items():
                    if key not in ("users", "replicas"):
                        run[key] = float(value)
    else:
        print(f"No {results_dir / 'resources.csv'} found -- CPU/memory won't be in summary.csv or "
              f"graphed. Capture it by re-running the sweep (loadtest/run_sweep.sh now calls "
              f"loadtest/capture_resources.py automatically after each workload).")

    label = "real end-to-end (Groq-backed)" if mode == "real" else "stub LLM (infrastructure-only)"
    write_summary_csv(runs, results_dir / "summary.csv", has_resources)
    plot_metric(runs, "throughput", "Requests/sec", f"Throughput vs. concurrent users ({label})",
                results_dir / "throughput_comparison.png")
    plot_metric(runs, "avg_latency_ms", "Avg latency (ms)", f"Average latency vs. concurrent users ({label})",
                results_dir / "avg_latency_comparison.png")
    plot_metric(runs, "p95_latency_ms", "P95 latency (ms)", f"P95 latency vs. concurrent users ({label})",
                results_dir / "p95_latency_comparison.png")
    plot_metric(runs, "error_rate_pct", "Error rate (%)", f"Error rate vs. concurrent users ({label})",
                results_dir / "error_rate_comparison.png")
    if has_resources:
        plot_metric(runs, "query_cpu_avg_pct", "Avg CPU (%)", f"Query service CPU vs. concurrent users ({label})",
                    results_dir / "cpu_comparison.png")
        plot_metric(runs, "query_mem_avg_mb", "Avg memory (MB)",
                    f"Query service memory vs. concurrent users ({label})",
                    results_dir / "memory_comparison.png")


if __name__ == "__main__":
    main()
