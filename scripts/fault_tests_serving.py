"""
Serving-side fault tests (assignment section 9), run against the live gateway.

    .venv\\Scripts\\python scripts\\fault_tests_serving.py                 # safe tests only
    .venv\\Scripts\\python scripts\\fault_tests_serving.py --destructive   # also stop/restart containers

Safe tests (no containers stopped, no settings changed):
  - relevant context unavailable: an off-topic question must abstain
  - high concurrent load: many simultaneous requests must get a clear answer
    (200, or an explicit 429/503 "busy"), never a crash or a raw 500

Destructive tests (run only when the experiment grid has finished):
  - embedding replica fails: one embedding container is stopped; queries keep working
  - Qdrant node fails: one Qdrant node is stopped; queries keep working
  - LLM API unavailable: the query service is pointed at a dead address; it must
    return a clear error (503), not a crash, then it is restored

Each destructive test restores what it changed, even if it fails.
"""
import argparse
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
GATEWAY = "http://localhost:8080"
OFF_TOPIC = "What is the current price of Bitcoin?"
IN_SCOPE = "What is the deductible for storm damage under the home policy?"
OVERRIDE = "scripts/llm_down.override.yml"


def check(name, ok, detail):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return ok


def docker(*args):
    return subprocess.run(["docker", *args], cwd=ROOT, capture_output=True, text=True)


def ask(question, timeout=120):
    return requests.post(f"{GATEWAY}/query", json={"question": question}, timeout=timeout)


def wait_healthy(seconds=90):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if requests.get(f"{GATEWAY}/query", timeout=5).status_code in (200, 404, 405, 422):
                return True
        except requests.RequestException:
            pass
        time.sleep(3)
    return False


# ---- safe tests -------------------------------------------------------------

def test_context_unavailable():
    r = ask(OFF_TOPIC)
    if r.status_code != 200:
        return check("relevant context unavailable -> abstain", False, f"HTTP {r.status_code}")
    abstained = r.json().get("abstained")
    return check("relevant context unavailable -> abstain", abstained is True,
                 f"HTTP 200, abstained={abstained}")


def test_concurrent_load(n=40):
    # Off-topic questions abstain without calling the LLM, so this uses no LLM quota.
    def one(_):
        try:
            return ask(OFF_TOPIC, timeout=60).status_code
        except requests.RequestException:
            return "conn_error"
    with ThreadPoolExecutor(max_workers=n) as pool:
        codes = list(pool.map(one, range(n)))
    clear = sum(1 for c in codes if c == 200 or c in (429, 503))
    crashes = [c for c in codes if c not in (200, 429, 503)]
    summary = {c: codes.count(c) for c in set(codes)}
    return check(f"high concurrent load ({n} requests) -> balanced or clear busy response",
                 not crashes and clear == n, f"outcomes: {summary}")


# ---- destructive tests ------------------------------------------------------

def running_containers(name_part):
    out = docker("ps", "--filter", f"name={name_part}", "--format", "{{.Names}}").stdout
    return [line for line in out.splitlines() if line.strip()]


def test_embedding_replica_fails():
    names = running_containers("embedding")
    if len(names) < 2:
        return check("embedding replica fails -> requests keep working", False,
                     f"need 2+ embedding replicas, found {len(names)}")
    victim = names[0]
    docker("stop", victim)
    try:
        codes = [ask(IN_SCOPE).status_code for _ in range(5)]
    finally:
        docker("start", victim)
        wait_healthy()
    return check("embedding replica fails -> requests keep working", all(c == 200 for c in codes),
                 f"stopped {victim}; HTTP codes {codes}")


def test_qdrant_node_fails():
    victim = "qdrant-node2"
    docker("stop", victim)
    try:
        r = ask(IN_SCOPE)
        ok = r.status_code == 200
        detail = f"stopped {victim}; query HTTP {r.status_code}"
    finally:
        docker("start", victim)
        time.sleep(15)
    return check("Qdrant node fails -> retrieval continues where replication allows", ok, detail)


def test_llm_unavailable():
    compose = ["compose", "-f", "docker-compose.yml", "-f", OVERRIDE]
    docker(*compose, "up", "-d", "--force-recreate", "query")
    time.sleep(20)
    try:
        r = ask(IN_SCOPE, timeout=180)
        ok = r.status_code in (503, 502, 504) and "Traceback" not in r.text
        detail = f"HTTP {r.status_code}: {r.text[:160]}"
    except requests.RequestException as e:
        ok, detail = False, f"connection error: {e}"
    finally:
        docker("compose", "up", "-d", "--force-recreate", "query")
        wait_healthy()
    return check("LLM API unavailable -> bounded retries then clear error", ok, detail)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--destructive", action="store_true",
                        help="also stop/restart containers and change the query LLM URL (run after experiments)")
    args = parser.parse_args()

    results = [test_context_unavailable(), test_concurrent_load()]
    if args.destructive:
        results += [test_embedding_replica_fails(), test_qdrant_node_fails(), test_llm_unavailable()]
    else:
        print("(destructive tests skipped; run with --destructive after the experiments finish)")
    print(f"\n{sum(results)}/{len(results)} serving fault tests passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
