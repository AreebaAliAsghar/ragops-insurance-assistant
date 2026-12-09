#!/bin/bash
# Runs the full load-test sweep required by the assignment (section 8):
# 1/10/25/50/100 concurrent users, compared across 1/2/4 query replicas.
# Produces one *_stats.csv per (users, replicas) run in
# loadtest/results/<mode>/, which loadtest/plot_results.py then turns into
# comparison graphs.
#
# Usage (from the repository root, with the stack already up):
#     bash loadtest/run_sweep.sh real    # actual Groq-backed answers
#     bash loadtest/run_sweep.sh stub    # simulated LLM -- infra-only scaling
#
# "real" measures true end-to-end RAG performance, but Groq's free tier
# caps us at ~2-3 queries/minute system-wide (see llm_client.py), so most
# runs above 1 concurrent user will show near-zero completed requests --
# that's the rate limit, not a bug. Use "stub" to see how OUR OWN
# infrastructure scales, without that external ceiling. Report the two
# separately, per the assignment's explicit allowance for this.
#
# Needs: Docker running in the "Ubuntu-24.04" WSL distro (adjust
# REPO_DIR_WSL / the distro name below if your setup differs), and
# locust + matplotlib installed (pip install -r loadtest/requirements.txt).

set -e

MODE="$1"
if [ "$MODE" != "real" ] && [ "$MODE" != "stub" ]; then
  echo "Usage: bash loadtest/run_sweep.sh <real|stub>"
  exit 1
fi

cd "$(dirname "$0")/.."

REPO_DIR_WSL="/mnt/e/SEMESTER_7/MLOP/ragops-insurance-assistant"
WSL_DISTRO="Ubuntu-24.04"
RUN_TIME="30s"
RESULTS_DIR="loadtest/results/$MODE"
mkdir -p "$RESULTS_DIR"

LLM_MODE_ENV=""
if [ "$MODE" = "stub" ]; then
  LLM_MODE_ENV="LLM_MODE=stub"
fi

for replicas in 1 2 4; do
  echo "=== Scaling query to $replicas replica(s) (LLM_MODE=$MODE) ==="
  wsl -d "$WSL_DISTRO" -- bash -lc "cd $REPO_DIR_WSL && $LLM_MODE_ENV docker compose up -d --scale query=$replicas"
  echo "Waiting for replicas to become healthy..."
  sleep 15

  for users in 1 10 25 50 100; do
    spawn_rate=$users
    if [ "$spawn_rate" -gt 20 ]; then spawn_rate=20; fi
    echo "--- users=$users replicas=$replicas (spawn-rate=$spawn_rate, run-time=$RUN_TIME) ---"
    start_ts=$(date +%s)
    python -m locust -f loadtest/locustfile.py --host http://localhost:8080 \
      --users "$users" --spawn-rate "$spawn_rate" --run-time "$RUN_TIME" --headless \
      --csv "$RESULTS_DIR/u${users}_replicas${replicas}" \
      || echo "(run finished with errors -- expected at high concurrency, see CSV for details)"
    end_ts=$(date +%s)
    # Section 8 also asks for CPU/memory utilization per run -- pulled from
    # Prometheus's self-reported rag_process_cpu_percent/memory_bytes
    # metrics (already being scraped) for this run's exact time window.
    python loadtest/capture_resources.py "$MODE" "$users" "$replicas" "$start_ts" "$end_ts" \
      || echo "(resource capture failed -- is Prometheus up at localhost:9090?)"
  done
done

echo "=== Sweep complete. Scaling query back to 1 replica, LLM_MODE=real. ==="
wsl -d "$WSL_DISTRO" -- bash -lc "cd $REPO_DIR_WSL && docker compose up -d --scale query=1"

echo "=== Generating comparison graphs ==="
python loadtest/plot_results.py "$MODE"
