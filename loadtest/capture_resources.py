"""
Captures CPU% and memory usage during one load-test run, by querying
Prometheus for the self-reported `rag_process_cpu_percent` /
`rag_process_memory_bytes` metrics (services/common/ragcommon/
observability.py) over that run's time window, across every replica of
the service under test.

This fills the "CPU and memory utilization" part of assignment section 8
-- the existing summary.csv (from plot_results.py) only had throughput/
latency/error rate.

Called once per (users, replicas) run by run_sweep.sh, right after the
Locust run for that workload finishes. Appends one row to
loadtest/results/<mode>/resources.csv.

Usage:
    python loadtest/capture_resources.py <mode> <users> <replicas> <start_epoch> <end_epoch>
"""
import csv
import sys
from pathlib import Path

import requests

PROMETHEUS_URL = "http://localhost:9090"
SERVICES = ["query", "embedding"]
STEP_SECONDS = "15s"


def query_range(promql, start, end):
    response = requests.get(
        f"{PROMETHEUS_URL}/api/v1/query_range",
        params={"query": promql, "start": start, "end": end, "step": STEP_SECONDS},
        timeout=10,
    )
    response.raise_for_status()
    data = response.json()["data"]["result"]
    values = []
    for series in data:
        values.extend(float(v) for _, v in series["values"])
    return values


def avg_max(values):
    if not values:
        return 0.0, 0.0
    return sum(values) / len(values), max(values)


def capture(mode, users, replicas, start, end):
    row = {"users": users, "replicas": replicas}
    for service in SERVICES:
        cpu_values = query_range(f'rag_process_cpu_percent{{service="{service}"}}', start, end)
        mem_values = query_range(f'rag_process_memory_bytes{{service="{service}"}}', start, end)
        cpu_avg, cpu_max = avg_max(cpu_values)
        mem_avg, mem_max = avg_max(mem_values)
        row[f"{service}_cpu_avg_pct"] = round(cpu_avg, 2)
        row[f"{service}_cpu_max_pct"] = round(cpu_max, 2)
        row[f"{service}_mem_avg_mb"] = round(mem_avg / (1024 * 1024), 1)
        row[f"{service}_mem_max_mb"] = round(mem_max / (1024 * 1024), 1)

    out_path = Path(__file__).parent / "results" / mode / "resources.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(row.keys())
    write_header = not out_path.exists()
    with open(out_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        writer.writerow(row)
    print(f"appended {row} to {out_path}")


def main():
    if len(sys.argv) != 6:
        print("Usage: python loadtest/capture_resources.py <mode> <users> <replicas> <start_epoch> <end_epoch>")
        sys.exit(1)
    mode, users, replicas, start, end = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5]
    capture(mode, users, replicas, start, end)


if __name__ == "__main__":
    main()
