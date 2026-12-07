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
for why this uses simulated LLM calls):

| Concurrent users | 1 replica | 2 replicas | 4 replicas |
|---|---|---|---|
| 1 | 0.32 req/s | 0.35 req/s | 0.37 req/s |
| 10 | 3.08 req/s | 3.27 req/s | 3.18 req/s |
| 25 | 7.35 req/s | 7.67 req/s | 7.94 req/s |
| 50 | 11.53 req/s | 14.44 req/s | 14.97 req/s |
| 100 | 14.71 req/s | 25.81 req/s | 27.10 req/s |

At low concurrency, replica count barely matters — one replica comfortably
handles light load. At 100 concurrent users, going from 1→2 replicas
nearly **doubles throughput** (14.7 → 25.8 req/s) and cuts p95 latency
more than half (5.6s → 2.4s); 2→4 gives a further, smaller gain (~5%
throughput). This is the expected horizontal-scaling curve: real benefit
once a single replica saturates, diminishing returns once the bottleneck
shifts elsewhere (most likely the shared embedding service and Qdrant
cluster, which weren't scaled in this experiment).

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

| Users | 1 replica | 2 replicas | 4 replicas |
|---|---|---|---|
| 1 | 3 completed, avg 6.4s | 0 completed | 0 completed |
| 10 | 0 completed | 1 completed, avg 7.5s | 0 completed |
| 25 | 2 completed, avg 15.1s | 1 completed, avg 1.2s | 1 completed, avg 5.3s |
| 50 | 0 completed | 0 completed | 1 completed, avg 6.2s |
| 100 | 0 completed | 0 completed | 2 completed, avg 10.9s |

Most runs completed 0-3 requests in the 30s window — **not a failure of
our system**, but a hard external ceiling: Groq's free tier caps
`openai/gpt-oss-20b` at 8000 tokens/minute (confirmed via the API's own
`x-ratelimit-*` response headers), and our prompts run ~2800-3300 tokens
each, so only ~2-3 real queries can succeed **per minute, system-wide**,
regardless of replica count. One logged request took 18.7 seconds for the
LLM call alone under light concurrent load; everything after it got an
immediate HTTP 429 from Groq. This is documented here as the assignment
explicitly asks ("document external LLM rate limits") — it is not
meaningful data about our own scaling, which is why it's reported
separately from the next section.

### Simulated LLM (infrastructure-only) — `loadtest/results/stub/`

See section 2's table and graphs in `loadtest/results/stub/*.png`. This is
the data that actually reflects our own infrastructure's horizontal
scaling, with `LLM_MODE=stub` standing in for the Groq call so the
external rate limit doesn't dominate the measurement. Error rate stayed at
0% throughout except a single 0.25% blip at 100 users/1 replica — the
system handled sustained high concurrency cleanly once it wasn't also
fighting Groq's rate limit.

## 5. Bottlenecks and limitations

- **Groq free-tier token-per-minute limit is the dominant real-world
  bottleneck**, not our own infrastructure. ~2-3 real queries/minute,
  system-wide, is the practical ceiling for actual RAG answers regardless
  of how many replicas run. A paid tier or a different provider would be
  needed to validate real end-to-end throughput at any real concurrency.
- **No backpressure on `query` until this was caught during fault
  testing** (now fixed) — a concurrent burst used to queue indefinitely
  behind slow LLM calls instead of failing fast; `QUERY_MAX_CONCURRENT`
  now bounds this per replica.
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
