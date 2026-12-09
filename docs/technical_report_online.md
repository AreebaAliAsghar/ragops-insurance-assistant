# Technical Report — Online Pipeline (Person B)

Covers the serving side: query service, API gateway, monitoring,
load testing, and fault tolerance. The offline/ingestion pipeline is
covered in Person A's corresponding sections.

## 1. Architecture of the query path

```
Client
  │  POST /query
  ▼
API Gateway (Nginx)  ── load-balances across query replicas
  │
  ▼
Query service (any replica)
  │
  ├─ 1. Embed question ──────► Embedding service (shared with offline pipeline)
  │                              kind="query"
  │
  ├─ 2. Retrieve chunks ──────► Qdrant (3-node cluster, collection "insurance_policies")
  │                              top_k nearest chunks by cosine similarity
  │
  ├─ 3. Abstention check #1 ──  top chunk score < 0.5? → abstain, skip the LLM entirely
  │
  ├─ 4. Build prompt ─────────  numbered excerpts + question + instruction to
  │                              reply NO_ANSWER_IN_CONTEXT if unsupported
  │
  ├─ 5. Generate answer ──────► Groq API (openai/gpt-oss-20b)
  │                              timeout + 3 bounded retries, backoff 1s/2s
  │
  ├─ 6. Abstention check #2 ──  answer contains NO_ANSWER_IN_CONTEXT? → abstain
  │
  └─ 7. Respond ───────────────  answer + citations (doc/page/section/score/text)
                                  + per-stage latency + token usage/cost
```

Every stage is timed independently and logged as one structured JSON line
per request (`ragcommon.observability.log_event`), tagged with a request
ID that's generated or forwarded from the gateway, so one query's full
path can be traced across services in Loki.

**Concurrency control**: each query replica caps itself at
`QUERY_MAX_CONCURRENT` (default 10) in-flight requests via a non-blocking
semaphore. A request beyond that gets an immediate `429` rather than
queueing — added after load testing exposed that without it, a
concurrent burst would pile up behind however slow the LLM happened to
be responding (see section 5).

**Load balancing**: the gateway uses Nginx with a `resolver` directive and
a variable in `proxy_pass`, rather than a static `upstream` block. Plain
Nginx's `upstream` block resolves a hostname once at startup — it would
never notice replicas added later via `docker compose up -d --scale
query=N` (the DNS-refresh-on-scale feature, `resolve`, is an NGINX Plus
paid feature). The variable-based approach forces re-resolution on every
request against Docker's embedded DNS, which returns the current set of
replica IPs in rotation.

## 2. Scaling results

Horizontal scaling is purely stateless-replica scaling:
`docker compose up -d --scale query=N`. No code or config changes needed —
both the gateway and Prometheus (via `dns_sd_configs` scrape targets,
not static ones) automatically discover however many replicas exist.

Infrastructure scaling results (measured, not estimated — see section 4
for the full per-workload table and why this uses simulated LLM calls).
**Raw throughput** (every request Locust fired, including instant `429`
"busy" rejections from `QUERY_MAX_CONCURRENT`) actually *falls* as
replica count rises at high concurrency:

| Concurrent users | 1 replica | 2 replicas | 4 replicas |
|---|---|---|---|
| 1 | 0.35 req/s | 0.31 req/s | 0.36 req/s |
| 10 | 3.35 req/s | 3.26 req/s | 3.37 req/s |
| 25 | 8.52 req/s | 8.05 req/s | 7.91 req/s |
| 50 | 19.45 req/s | 16.86 req/s | 15.60 req/s |
| 100 | 41.77 req/s | 37.84 req/s | 31.44 req/s |

That looks backwards until you separate out the `429`s. Each replica only
accepts `QUERY_MAX_CONCURRENT=10` requests at once; everything past that
gets an immediate, near-zero-latency rejection — which still counts as one
more request/second in the raw total. With fewer total concurrent slots
(1 replica = 10, vs. 4 replicas = 40), *more* of the burst gets bounced
instantly instead of actually processed, which inflates raw req/s while
most of it is rejections, not real work. The error-rate column confirms
this directly:

| Concurrent users | 1 replica error % | 2 replicas error % | 4 replicas error % |
|---|---|---|---|
| 25 | 20.2% | 2.1% | 0.0% |
| 50 | 59.2% | 22.3% | 2.0% |
| 100 | 80.9% | 60.2% | 24.5% |

**Successful throughput** (requests that actually got a real answer, not
a `429`) is the metric that reflects actual horizontal-scaling benefit:

| Concurrent users | 1 replica | 2 replicas | 4 replicas |
|---|---|---|---|
| 1 | 0.33 req/s | 0.30 req/s | 0.33 req/s |
| 10 | 3.13 req/s | 3.17 req/s | 3.20 req/s |
| 25 | 6.60 req/s | 7.63 req/s | 7.63 req/s |
| 50 | 7.70 req/s | 12.77 req/s | 14.87 req/s |
| 100 | 7.77 req/s | 14.63 req/s | 23.17 req/s |

At low concurrency (1, 10 users), replica count barely matters — a
single replica's 10-slot cap is never threatened. Once demand exceeds
that cap (25+ users), successful throughput scales with replica count
almost linearly: at 100 users, 1→4 replicas roughly **triples** real
completions (7.8 → 23.2 req/s), because each extra replica is 10 more
slots that don't have to reject work. This is the expected
horizontal-scaling curve, just visible in the *success* numbers rather
than the raw request count, because the raw count is dominated by how
many requests got bounced, not how many got answered.

CPU/memory tells the same story from the other side: at 100 users, the
*query* service's average CPU drops as replica count rises (40.3% → 28.2%
→ 16.8% per replica — load spreading out, as expected), while *embedding*
— not scaled in this experiment, still a single pair of replicas
regardless of query replica count — climbs instead (54.8% → 90.1% →
104.8% average, i.e. pegged over 1 full core on 4 query replicas). This
is the bottleneck these numbers point to directly: once query stops being
the constraint, the shared embedding service becomes the next one (full
figures in section 4).

## 3. Monitoring and alerts

**Prometheus** scrapes every service's `/metrics`, including every replica
of a scaled service (`embedding`, `query`) via `dns_sd_configs` — a plain
static target would only ever see one replica's IP behind a Compose
service name, silently hiding the others from the dashboards.

**Grafana dashboard** ("RAG System Overview", provisioned automatically,
JSON in `monitoring/grafana/provisioning/dashboards/rag-overview.json`),
15 panels:
Request Rate by Service · Error Rate (%) by Service · Query Endpoint
Latency (p50/p95/p99) · Per-Stage Latency (embedding/retrieval/LLM, p95) ·
CPU Usage by Service · Memory Usage by Service · Token Usage per Second ·
Cumulative Estimated LLM Cost · Ingestion Throughput · Qdrant REST Latency
(p95) · Qdrant Collections · Qdrant Total Vectors · Qdrant Cluster Peers ·
Qdrant Services Up · Qdrant Memory Usage per node.

**Centralized logging**: Promtail ships every container's stdout (already
structured JSON) to Loki, labeled by Compose service name (not per-replica
container name), so a single Grafana Explore query like `{service="query"}`
covers every replica combined.

**Alerts** (Prometheus rules, `monitoring/alert_rules.yml`):
- `HighErrorRate` — >5% of a service's requests returning 5xx for 2+ minutes.
- `HighLatency` — `/query` p95 latency over 5s for 2+ minutes.
- `ServiceDown` — any scraped target unreachable for 1+ minute.

These are visible in Prometheus's own Alerts tab; no Alertmanager/notification
channel is wired up (out of scope for this assignment's requirements, which
only ask for the alerts to be configured).

**CPU/memory collection — a design change worth explaining**: the original
plan was cAdvisor, watching every container's cgroups from the outside.
It failed for two different, unrelated reasons across two different Docker
backends (Docker Desktop: couldn't see individual containers at all, since
Docker Desktop's real engine runs in a separate hidden VM; native Docker
Engine inside WSL2: could see the containers but couldn't read their
overlay-filesystem metadata, because a plain `/:/rootfs:ro` bind mount
doesn't propagate nested mounts like `/var/lib/docker`). Two independent
WSL2-specific failures was enough signal to abandon cAdvisor rather than
keep chasing mount-propagation flags — cAdvisor just isn't a good fit for
a WSL2-hosted Docker setup. Replaced with **self-reported metrics**: each
Python service reports its own CPU%/memory via `psutil` through its
existing `/metrics` endpoint (added to the shared
`ragcommon/observability.py`). This sidesteps the host/kernel mount issue
entirely, at the cost of not covering non-Python processes (nginx gateway,
Qdrant) for CPU — Qdrant's own memory metric is still covered via its
native `/metrics` endpoint.

## 4. Load test results

Workload sweep per the assignment: 1/10/25/50/100 concurrent users,
compared across 1/2/4 query replicas, 30s per run
(`loadtest/run_sweep.sh`, `loadtest/locustfile.py`).

### Real end-to-end (actual Groq calls) — `loadtest/results/real/`

| Users | Replicas | Throughput | Avg latency | Error rate | What's actually happening |
|---|---|---|---|---|---|
| 1 | 1 | 0.21 req/s | 3585 ms | 0.0% | 3/3 requests genuinely answered by Groq |
| 1 | 2 | — | — | — | 0 requests recorded: the one in-flight request didn't finish before the 30s window closed |
| 1 | 4 | — | — | — | same as above |
| 10 | 1 | 0.46 req/s | 1890 ms | 92.3% | 1/13 genuinely answered; rest `429 busy` |
| 10 | 2 | 0.44 req/s | 2262 ms | 0.0% | 1/1 genuinely answered |
| 10 | 4 | 0.05 req/s | 21350 ms | 0.0% | 1/1 genuinely answered (slow — stuck in Groq retries) |
| 25 | 1 | 11.73 req/s | 58 ms | 100.0% | 0/342 answered — all `429 busy` |
| 25 | 2 | 8.38 req/s | 163 ms | 99.2% | ~1/244 answered; rest `429 busy` |
| 25 | 4 | 1.64 req/s | 300 ms | 94.4% | ~1/18 answered; rest `429 busy` |
| 50 | 1 | 23.95 req/s | 60 ms | 100.0% | 0/696 answered — all `429 busy` |
| 50 | 2 | 23.81 req/s | 54 ms | 100.0% | 0/694 answered — all `429 busy` |
| 50 | 4 | 21.89 req/s | 56 ms | 100.0% | 0/638 answered — all `429 busy` |
| 100 | 1 | 46.74 req/s | 61 ms | 100.0% | 0/1364 answered — all `429 busy` |
| 100 | 2 | 45.84 req/s | 60 ms | 100.0% | 0/1339 answered — all `429 busy` |
| 100 | 4 | 46.63 req/s | 58 ms | 100.0% | 0/1361 answered — all `429 busy` |

**Not a failure of our system — a hard external ceiling, made worse by
our own (correct) backpressure.** Groq's free tier caps
`openai/gpt-oss-20b` at 8000 tokens/minute (confirmed via the API's own
`x-ratelimit-*` response headers), and our prompts run ~2800-3300 tokens
each, so only ~2-3 real queries can succeed **per minute, system-wide**,
regardless of replica count. Checking every run's `*_failures.csv`
confirms the failure mode directly: at 25+ users, **100% of the
"completed requests" are `HTTPError('429 Client Error: Too Many
Requests')` from our *own* gateway/query service, not Groq.** This is
`QUERY_MAX_CONCURRENT=10` doing exactly what it's supposed to do, but the
practical effect under real Groq calls is harsher than under the stub:
the one or two requests that *do* get a concurrency slot sit there for a
long time (one logged call took 18.7 seconds; another, at 10
users/4 replicas, took 21.4 seconds) stuck retrying against Groq's own
429s, so that slot almost never frees up — meaning virtually every other
concurrent request bounces off our backpressure instead of ever reaching
Groq at all. Net result: above light load (roughly 10 concurrent users),
essentially 0% of real traffic gets an actual answer. This is documented
here as the assignment explicitly asks ("document external LLM rate
limits") — it is not meaningful data about our own infrastructure's
scaling, which is why it's reported separately from the next section.

CPU/memory during these runs stayed modest for both services (`query`
10.5-19.0% avg CPU at 100 users across replica counts; `embedding` never
above ~3.6% avg) — most "work" at high concurrency is our own instant
`429` rejection, which never reaches the embedding step at all (the
concurrency semaphore in `services/query/app.py` is checked before
anything else). Full figures: `loadtest/results/real/summary.csv`.

### Simulated LLM (infrastructure-only) — `loadtest/results/stub/`

`LLM_MODE=stub` stands in for the Groq call (fixed fake answer, 1s
simulated latency) so the external rate limit doesn't dominate the
measurement — this is the data that actually reflects our own
infrastructure's horizontal scaling. Full numbers in
`loadtest/results/stub/summary.csv`; graphs in
`loadtest/results/stub/*.png` (throughput, avg/P95 latency, error rate,
CPU, memory).

**Throughput, latency, error rate:**

| Users | Replicas | Throughput | Avg latency | P95 latency | Error rate |
|---|---|---|---|---|---|
| 1 | 1 | 0.35 req/s | 1133 ms | 1200 ms | 0.0% |
| 10 | 1 | 3.35 req/s | 1154 ms | 1300 ms | 0.0% |
| 25 | 1 | 8.52 req/s | 929 ms | 1200 ms | 20.2% |
| 50 | 1 | 19.45 req/s | 512 ms | 1300 ms | 59.2% |
| 100 | 1 | 41.77 req/s | 278 ms | 1200 ms | 80.9% |
| 1 | 2 | 0.31 req/s | 1144 ms | 1200 ms | 0.0% |
| 10 | 2 | 3.26 req/s | 1136 ms | 1200 ms | 0.0% |
| 25 | 2 | 8.05 req/s | 1166 ms | 1600 ms | 2.1% |
| 50 | 2 | 16.86 req/s | 929 ms | 1400 ms | 22.3% |
| 100 | 2 | 37.84 req/s | 517 ms | 1300 ms | 60.2% |
| 1 | 4 | 0.36 req/s | 1145 ms | 1200 ms | 0.0% |
| 10 | 4 | 3.37 req/s | 1148 ms | 1300 ms | 0.0% |
| 25 | 4 | 7.91 req/s | 1191 ms | 1800 ms | 0.0% |
| 50 | 4 | 15.60 req/s | 1196 ms | 1500 ms | 2.0% |
| 100 | 4 | 31.44 req/s | 971 ms | 1500 ms | 24.5% |

See section 2 for why error rate *rises* with concurrency (the
`QUERY_MAX_CONCURRENT=10` backpressure deliberately rejecting excess load
with a fast `429` instead of queueing it) and *falls* as replica count
increases (more replicas = more accepted slots = fewer rejections) — this
is the backpressure mechanism working as designed, not a reliability
regression.

**CPU and memory utilization** (`loadtest/capture_resources.py`, pulling
Prometheus's self-reported `rag_process_cpu_percent` /
`rag_process_memory_bytes` over each run's window — one reading roughly
every 15s during each 30s run):

| Users | Replicas | Query CPU avg/max | Query mem avg/max | Embedding CPU avg/max | Embedding mem avg/max |
|---|---|---|---|---|---|
| 1 | 1 | 9.0% / 24.7% | 128.0 / 129.3 MB | 1.3% / 3.3% | 261.1 / 262.9 MB |
| 10 | 1 | 6.5% / 11.9% | 136.8 / 141.8 MB | 8.7% / 18.5% | 263.4 / 264.0 MB |
| 25 | 1 | 17.3% / 23.9% | 144.1 / 146.4 MB | 30.3% / 44.5% | 264.7 / 264.9 MB |
| 50 | 1 | 29.0% / 35.4% | 148.0 / 148.9 MB | 50.5% / 57.6% | 265.3 / 266.5 MB |
| 100 | 1 | 40.3% / 50.2% | 150.5 / 152.3 MB | 54.8% / 69.3% | 266.5 / 268.2 MB |
| 1 | 2 | 5.2% / 17.3% | 142.2 / 152.4 MB | 12.6% / 58.4% | 267.1 / 268.2 MB |
| 10 | 2 | 3.4% / 6.0% | 142.9 / 154.9 MB | 10.3% / 20.5% | 267.8 / 268.3 MB |
| 25 | 2 | 10.4% / 17.4% | 148.1 / 157.6 MB | 34.6% / 52.3% | 268.3 / 269.2 MB |
| 50 | 2 | 19.6% / 28.9% | 150.9 / 157.8 MB | 60.5% / 86.3% | 268.9 / 269.9 MB |
| 100 | 2 | 28.2% / 33.0% | 152.1 / 157.1 MB | 90.1% / 98.3% | 269.6 / 270.6 MB |
| 1 | 4 | 3.8% / 10.0% | 140.7 / 153.0 MB | 18.8% / 94.7% | 270.2 / 270.5 MB |
| 10 | 4 | 2.0% / 3.6% | 140.9 / 155.1 MB | 8.6% / 25.1% | 270.2 / 270.5 MB |
| 25 | 4 | 5.5% / 9.3% | 144.8 / 157.5 MB | 32.3% / 62.2% | 271.0 / 272.3 MB |
| 50 | 4 | 10.0% / 16.1% | 147.0 / 157.5 MB | 64.9% / 96.6% | 271.9 / 273.2 MB |
| 100 | 4 | 16.8% / 24.1% | 149.0 / 154.1 MB | 104.8% / 135.1% | 272.9 / 273.8 MB |

CPU% is per-process, so >100% means more than one full core (`psutil`
convention). `embedding` was never scaled in this experiment (always its
compose-declared 2 replicas); its CPU climbs with *query* replica count
too, because more query replicas push through more successful requests
at the same user count (see section 2), each needing an embedding call —
by 100 users/4 query replicas it averages over one full core, making it
the next bottleneck once query itself stops being the constraint. Memory
is flat for both services across the whole sweep (no leak under
sustained load); the small CPU readings at `users=1` are noisy by nature
of only 1-2 Prometheus samples per 30s run and some bleed-over from the
immediately preceding run's tail traffic, not a real effect worth
over-interpreting.

## 5. Bottlenecks and limitations

- **Groq free-tier token-per-minute limit is the dominant real-world
  bottleneck**, not our own infrastructure. ~2-3 real queries/minute,
  system-wide, is the practical ceiling for actual RAG answers regardless
  of how many replicas run. A paid tier or a different provider would be
  needed to validate real end-to-end throughput at any real concurrency.
- **No backpressure on `query` until this was caught during fault
  testing** (now fixed) — a concurrent burst used to queue indefinitely
  behind slow LLM calls instead of failing fast; `QUERY_MAX_CONCURRENT`
  now bounds this per replica. One side effect worth flagging so it isn't
  mistaken for a regression: this makes the stub sweep's raw error rate
  *rise* with concurrency (up to 80.9% at 100 users/1 replica) — that's
  `429`s from the cap doing its job, not failures. The successful-request
  throughput in section 2 is the number that actually reflects scaling.
- **Embedding is the next bottleneck once `query` stops being the
  constraint.** It was never scaled in the load-test sweep (stayed at its
  compose-declared 2 replicas throughout), and its CPU climbs as *query*
  replica count rises — more query replicas push through more successful
  requests at the same user count, each needing an embedding call. At 100
  users/4 query replicas it averages over one full core. Scaling
  `embedding` alongside `query` would likely be the next lever for real
  gains past 4 query replicas.
- **Embedding replica failover is not instant.** Killing one of two
  embedding replicas mid-traffic, all subsequent requests still succeeded,
  but with degraded latency (1.4s → 24s across 5 requests) while requests
  intermittently still landed on the dead replica before erroring out and
  retrying — full recovery, but not graceful. A separate, unexplained
  observation: the killed container never auto-restarted despite
  `restart: unless-stopped` (manually restarted it); root cause wasn't
  tracked down (would have needed `sudo` access to the Docker daemon's own
  logs, unavailable in this environment).
- **Nginx's load balancing is approximate, not actively health-aware.**
  The DNS-based approach (see section 1) spreads load across replicas and
  stops routing to a replica once its container is gone, but it can't
  retry mid-request onto a different replica if one is running-but-broken
  — that's covered instead by Docker's own healthcheck restarting an
  unhealthy container, not by the gateway.
- **CPU usage for non-Python processes (nginx, Qdrant) isn't monitored** —
  the self-reported-metrics approach (section 3) only covers our own
  Python services.
- **An unexplained, one-time data loss**: partway through testing,
  Qdrant's `insurance_policies` collection disappeared with no crash, no
  restart, and no delete event visible in its logs — re-ingested and
  moved on, but the root cause is still unknown. Worth monitoring if this
  recurs, especially before any unattended long-running test.
- **Development environment itself was unreliable mid-project**: repeated
  transient network failures (TLS timeouts, DNS failures) during Docker
  image pulls and `pip install` steps, and a background-process reaper
  that killed a build under host memory pressure — none of these are
  issues with the application, but they did slow down iteration and are
  worth knowing about if reproducing this setup on similar hardware/network.

## 6. Reliability and fault-tolerance testing

Formalized as a reusable suite in `faulttest/` (one script per scenario,
`faulttest/run_all.py` runs all five against a live stack and writes
`faulttest/results/*.json`), covering the scenarios from assignment
section 9 that belong to the serving side. "Invalid document uploaded"
and "duplicate document uploaded" are ingestion-side and covered by
Person A instead.

| Failure scenario | Expected behavior | Result |
|---|---|---|
| Embedding replica fails | Route requests to available replicas | *(pending live run — `faulttest/test_embedding_failure.py`)* |
| Qdrant node fails | Continue retrieval where replication/consistency permit | *(pending live run — `faulttest/test_qdrant_node_failure.py`)* |
| LLM API unavailable | Bounded retries, then a graceful error response | *(pending live run — `faulttest/test_llm_unavailable.py`)* |
| High concurrent load | Load balancing or controlled backpressure | *(pending live run — `faulttest/test_high_concurrency.py`)* |
| Relevant context unavailable | Abstain rather than generate an unsupported answer | *(pending live run — `faulttest/test_context_unavailable.py`)* |

**Qdrant node fails — a deliberate two-case test.** The collection is
`shard_number=3, replication_factor=2` (`docs/CONTRACTS.md` section 3),
so losing any one node should leave every shard with a live copy
elsewhere. But `services/query/retrieval.py`'s `QDRANT_URL` is hardcoded
to `qdrant-node1` as the client's *only* entry point — the query service
never talks to node2/node3 directly. The test therefore kills node2 (not
the entry point) and node1 (the entry point) as two separate cases,
because they're expected to behave differently: killing node2 should be
fully survived by replication; killing node1 is expected to break
retrieval for every query replica even though node2/node3 still hold the
data intact, since nothing in the query service knows to fail over to a
different Qdrant node. *(To confirm once the suite is run against a live
stack — see the `finding` field in `faulttest/results/qdrant_node_failure.json`.)*
If confirmed, the fix is to give the Qdrant client multiple seed
addresses with failover (or put it behind its own load balancer, the way
the gateway already does for `query`), not a one-line config change.

*(This section's result column and the paragraph above will be updated
with the actual measured pass/fail per scenario once `python
faulttest/run_all.py` is run against the live stack — see `faulttest/README.md`.)*
