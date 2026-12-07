"""
Load test for the /query endpoint, through the API gateway.

Each simulated user asks a random question from the 50-question
evaluation set (not just one repeated question), so the mix includes the
unanswerable/irrelevant questions too -- a realistic sample of what the
abstention path has to handle under load as well.

Run from the repo root, after `docker compose up -d`:

    locust -f loadtest/locustfile.py --host http://localhost:8080

Then open http://localhost:8089 to pick concurrent users and start a run,
or run headless for one fixed workload (e.g. 25 users for 2 minutes),
saving results to a CSV for later comparison:

    locust -f loadtest/locustfile.py --host http://localhost:8080 \
        --users 25 --spawn-rate 5 --run-time 2m --headless \
        --csv loadtest/results/u25_replicas1

The required workload sweep (assignment section 8) is 1/10/25/50/100 users,
each repeated at 1, 2 and 4 query replicas:

    docker compose up -d --scale query=1   # then run all 5 workloads
    docker compose up -d --scale query=2   # then run all 5 workloads
    docker compose up -d --scale query=4   # then run all 5 workloads
"""
import json
import random
from pathlib import Path

from locust import HttpUser, between, task

QUESTIONS_FILE = Path(__file__).parent.parent / "evaluation" / "dataset" / "eval_questions.json"
QUESTIONS = [row["question"] for row in json.loads(QUESTIONS_FILE.read_text(encoding="utf-8"))]


class QueryUser(HttpUser):
    # Think time between requests, so this models real users pausing to
    # read an answer rather than a tight loop that mostly measures
    # network overhead instead of real query load.
    wait_time = between(1, 3)

    @task
    def ask_question(self):
        question = random.choice(QUESTIONS)
        # name="/query" groups every question under one stat line instead
        # of Locust splitting stats per unique request body.
        self.client.post("/query", json={"question": question}, name="/query")
