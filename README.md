# Insurance Policy Assistant

Ask a question about a real insurance policy and get an answer that points to the exact document and page it came from. If the policies don't contain the answer, the assistant says so instead of guessing.

![System architecture](architecture.svg)

## How it works

The system has two pipelines that share one Qdrant vector database and one embedding model.

**The offline pipeline** reads the policy PDFs, pulls out the text (using OCR for scanned pages), cuts it into token sized chunks with a little overlap, turns each chunk into a vector, and stores it in Qdrant together with the document name, page and section. It skips files it has already indexed and logs any file it cannot read, so it can run again at any time without disturbing the live system.

**The online pipeline** takes a question through the API gateway, turns it into a vector with the same embedding model, finds the most relevant chunks in Qdrant, and asks the LLM to answer using only those chunks. The answer comes back with numbered citations. When the retrieved text is not relevant enough, or the model reports that the excerpts don't contain the answer, the service abstains.

Every component runs in its own container:

* **Gateway** (Nginx, port 8080): the single entry point. It spreads requests across however many query replicas are running.
* **Query service**: embedding, retrieval, prompt building, generation and abstention. Stateless, so it scales with replicas.
* **Embedding service**: open source `jinaai/jina-embeddings-v2-small-en` model, 512 dimensions. Runs as 2 replicas by default.
* **Ingestion service** (port 8001): the offline pipeline.
* **Qdrant**: a 3 node cluster. Every collection has 3 shards with 2 copies each, so losing one node loses no data. Storage lives on Docker volumes and survives restarts.
* **Prometheus** (9090), **Loki** with **Promtail** (3100) and **Grafana** (3000): metrics, centralized logs, dashboards and alerts.
* **Groq** hosts the LLM (`openai/gpt-oss-20b`). It is the one external service.

## What you need

* Docker Desktop (or Docker Engine) with Docker Compose
* A Groq API key for answers: https://console.groq.com
* A Gemini API key, only if you want to run the Ragas evaluation: https://aistudio.google.com
* Python 3.12, only for the evaluation, load test and fault test scripts that run on your machine

## Installation and deployment

**1. Get the code**

```
git clone https://github.com/AreebaAliAsghar/ragops-insurance-assistant.git
cd ragops-insurance-assistant
```

**2. Add your keys**

Copy the example settings file and fill in your keys. The real `.env` file is ignored by Git, so keys never end up in the repository.

```
cp .env.example .env
```

Open `.env` and set `GROQ_API_KEY`. Set `GEMINI_API_KEY` too if you plan to run the evaluation. You can also change `GRAFANA_ADMIN_PASSWORD` here.

**3. Start everything**

```
docker compose up --build -d
```

The first build takes a few minutes because it downloads the embedding model and the OCR tools. Run `docker compose ps` to check that every service is up.

**4. Index the policy documents (once)**

```
curl -X POST http://localhost:8001/ingest/directory
```

This reads every PDF in `data/raw`, indexes it, and returns one result per file. Running it again is safe: files that are already indexed are reported as duplicates and skipped.

**5. Ask a question**

```
curl -X POST http://localhost:8080/query -H "Content-Type: application/json" -d "{\"question\": \"Does motor insurance cover flood damage?\"}"
```

**Scaling a service**

Stateless services scale with one command, and nothing else needs to change. The gateway and Prometheus pick up new replicas by themselves.

```
docker compose up -d --scale query=4
docker compose up -d --scale embedding=4
```

**Where to find things once it is running**

* Query API through the gateway: http://localhost:8080/query
* Ingestion API and its interactive docs: http://localhost:8001/docs
* Grafana dashboards: http://localhost:3000 (user `admin`, password from `GRAFANA_ADMIN_PASSWORD`)
* Prometheus and its alerts: http://localhost:9090
* Qdrant dashboard: http://localhost:6333/dashboard

## API documentation

### Ask a question: `POST /query` (gateway, port 8080)

Request body:

```json
{ "question": "Does motor insurance cover flood damage?", "top_k": 5, "collection": "insurance_policies" }
```

Only `question` is required. `top_k` sets how many chunks to retrieve (default 5). `collection` lets the evaluation scripts point at an experiment collection such as `policies_c256_o10`.

Response:

```json
{
  "request_id": "b6c1e0...",
  "answer": "Yes. Flood damage to the car is covered under Section I ... [1]",
  "abstained": false,
  "sources": [
    { "doc_id": "8d2c124c...", "doc_name": "Motor-Insurance-Policy-Wording.pdf", "page": 1,
      "section": "SECTION I", "score": 0.83, "text": "full chunk text" }
  ],
  "latency_ms": { "embedding": 20.1, "retrieval": 12.4, "llm": 1180.3, "total": 1215.0 },
  "usage": { "input_tokens": 2800, "output_tokens": 180, "cost_usd": 0.0006 }
}
```

When the policies don't support an answer, `abstained` is `true`, `answer` holds a fixed polite refusal, and `sources` is empty.

What the status codes mean:

* `200`: answered, or abstained on purpose
* `429`: this replica is already handling as many questions as it is allowed to (`QUERY_MAX_CONCURRENT`). Try again in a moment.
* `503`: the embedding service, Qdrant or the LLM is still unavailable after bounded retries

`GET /health` checks that Qdrant and the embedding service can be reached. `GET /metrics` exposes Prometheus metrics. The full contract and the abstention logic are described in [docs/query_api.md](docs/query_api.md) and [docs/CONTRACTS.md](docs/CONTRACTS.md).

### Index documents: ingestion service (port 8001)

* `POST /ingest/directory` indexes every PDF in `data/raw`.
* `POST /ingest/file` uploads and indexes one PDF (multipart field `file`).
* `GET /documents` lists the indexed documents in a collection.
* `GET /health` and `GET /metrics` work like the query service.

Both ingest endpoints accept `chunk_size` (tokens) and `overlap` (a fraction, for example `0.1`) as query parameters. The default settings write to `insurance_policies`. Any other setting writes to its own collection, named like `policies_c256_o10`, so experiments never touch the main index.

Example: build the 256 token collection used in our experiments.

```
curl -X POST "http://localhost:8001/ingest/directory?chunk_size=256&overlap=0.1"
```

An upload that is not a valid PDF is rejected with `422` and logged, and the service keeps running. Uploading a file that is already indexed returns `"status": "duplicate"` and writes nothing.

## Dataset

We use the UBL Insurers policy wordings from https://ublinsurers.com/media/policy-wordings. The five PDFs are in `data/raw`:

* Motor insurance policy wording
* Home insurance policy wording
* Domestic air travel policy wording
* International travel policy wording (schedule excluding some countries)
* Personal accident insurance policy wording

Three of them (home, motor and personal accident) are scanned images, so the ingestion service reads them with Tesseract OCR.

## Evaluation questions and reference answers

The evaluation set has 50 questions in [evaluation/dataset/eval_questions.json](evaluation/dataset/eval_questions.json), and every reference answer was checked by hand against the PDFs. You can read all of them, with their answers and source pages, in [evaluation_questions.md](evaluation_questions.md).

* 15 simple factual questions
* 10 complex and conditional questions
* 10 cross document questions
* 5 about exclusions and limitations
* 5 unanswerable questions (insurance related, but not in the documents)
* 5 irrelevant questions (for example the price of Bitcoin)

Every row stores the question, the expected behavior (answer or abstain), the reference answer and the pages it comes from. The 8 sample queries from the assignment brief are included and flagged. `scripts/validate_dataset.py` checks the category counts and that every cited page really exists in the index. [evaluation/dataset/CHANGELOG.md](evaluation/dataset/CHANGELOG.md) records every correction made during verification.

## Running the evaluation

Install the script dependencies once:

```
python -m venv .venv
.venv\Scripts\pip install -r evaluation/requirements.txt
```

(On Linux or macOS use `.venv/bin/pip` and `.venv/bin/python`.)

**1. Collect answers.** This sends every question through the gateway and records the answer, the retrieved chunks, the latency of each stage and whether abstaining was correct.

```
python evaluation/run_eval.py --out evaluation/results/tmp/combined_50.json
```

**2. Score them with Ragas.** This rates faithfulness, answer relevancy, context precision, context recall and answer correctness for every answerable question. The judge model is Gemini, and the script resumes where it stopped if a rate limit interrupts it.

```
python scripts/ragas_eval.py --judge-model gemini-3.1-flash-lite
```

**3. Run an experiment.** Collect answers from another collection or another `top_k`, score them, then build the comparison table.

```
python evaluation/run_eval.py --ids S01,S04,S07,S10,C01 --collection policies_c256_o10 --top-k 5 --delay 60 --out evaluation/results/experiments/exp_c256_o10_k5.json
python scripts/ragas_eval.py --judge-model gemini-3.1-flash-lite --input evaluation/results/experiments/exp_c256_o10_k5.json --output evaluation/results/experiments/ragas_exp_c256_o10_k5.json
python scripts/summarize_experiments.py
```

Scores are saved in `evaluation/results/`. A word of warning: both the Groq and Gemini free tiers are small. Groq allows about 8,000 tokens per minute, which is only two or three questions, so keep `--delay` at around 60 seconds.

## Load testing

Locust drives the gateway with questions drawn from the evaluation set, at 1, 10, 25, 50 and 100 concurrent users, against 1, 2 and 4 query replicas.

```
pip install -r loadtest/requirements.txt
bash loadtest/run_sweep.sh real
bash loadtest/run_sweep.sh stub
```

`real` uses the actual LLM. `stub` replaces only the LLM call with a simulated delay (`LLM_MODE=stub`), so we can measure how our own infrastructure scales without hitting Groq's rate limit. The two sets of results are kept apart in `loadtest/results/real` and `loadtest/results/stub`, together with the comparison graphs.

## Fault tolerance tests

```
python scripts/fault_tests_ingestion.py
python scripts/fault_tests_serving.py --destructive
```

These check the seven failure cases from the assignment: an embedding replica going down, a Qdrant node going down, the LLM API being unavailable, an invalid upload, a duplicate upload, a burst of concurrent requests, and a question with no relevant context. The destructive run stops and restarts containers, then puts everything back. The latest results are in `evaluation/results/fault_tests_ingestion.txt` and `evaluation/results/fault_tests_serving.txt`.

## Monitoring and logging

Grafana opens with the **RAG System Overview** dashboard already loaded. It shows request rate, P50, P95 and P99 latency, latency per stage (embedding, retrieval, LLM), error rate, CPU and memory per service, token usage, estimated LLM cost, ingestion throughput and Qdrant statistics.

Every service writes structured JSON logs with a timestamp, the service name, a request ID that follows the request from service to service, processing times and errors. Promtail ships them to Loki, so you can search them all from Grafana. API keys and full prompts are never logged.

Prometheus has three alerts: **HighLatency**, **HighErrorRate** and **ServiceDown**.

### Live monitoring URL

Live URL: **https://backside-disparity-disarm.ngrok-free.dev**

The link is served from the demo machine through an ngrok tunnel with a fixed address, so it stays the same every time the tunnel starts and works whenever the system is running. On the first visit ngrok shows a short notice page; click **Visit Site** to reach Grafana. The same link gives both the dashboards and the centralized logs (Grafana Explore with the Loki data source, for example `{service="query"}`). Grafana Cloud was not an option for us, because its pages fail to load from Pakistan, and free cloud servers had no capacity.

To serve the link after starting the stack:

```
ngrok http --url=backside-disparity-disarm.ngrok-free.dev 3000
```

Anyone running the project elsewhere can get a temporary public link with `cloudflared tunnel --url http://localhost:3000` instead.

For anyone viewing the project when the demo machine is off, the [screen_shot](screen_shot) folder has captures of every dashboard panel taken under load, the Loki logs, all three alerts and the Prometheus targets. The dashboard itself is stored as code in `monitoring/grafana/provisioning/dashboards/rag-overview.json` and loads automatically on `docker compose up`.

## Repository layout

* `services/` holds the code and Dockerfile for each service (gateway, query, embedding, ingestion) and the shared logging and metrics helper.
* `docker-compose.yml` deploys the whole system.
* `monitoring/` has the Prometheus, alert, Loki, Promtail and Grafana configuration.
* `data/raw/` contains the five policy PDFs.
* `evaluation/` has the dataset, the answer collection script and the results.
* `scripts/` has Ragas scoring, experiment summaries, dataset checks and fault tests.
* `loadtest/` has the Locust scenario, the sweep script, the results and the graphs.
* The root folder holds the main deliverables: `architecture.svg` (the diagram), `technical_report_offline_evaluation.md` and `technical_report_online.md` (the technical report in two parts) and `evaluation_questions.md` (all 50 questions with reference answers).
* `docs/` has the API contracts and the query API notes.

## Security

Keys are read from environment variables that Docker Compose loads from `.env`. That file is listed in `.gitignore`, and `.env.example` shows every setting without any real values.
