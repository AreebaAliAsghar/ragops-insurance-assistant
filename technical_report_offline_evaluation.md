# Technical Report: Offline Pipeline, Vector Store and Evaluation

This report covers the ingestion pipeline, the Qdrant cluster, the evaluation dataset, the Ragas evaluation, the
section 7.2 experiments and the fault tests we ran on the offline side. The query path, scaling, monitoring and load
testing are covered in [technical_report_online.md](technical_report_online.md). The overall architecture is shown in
[architecture.svg](architecture.svg).

## 1. Architecture

The system has two pipelines that meet at two shared components: the embedding service and the Qdrant cluster.

* The **offline pipeline** (ingestion service, port 8001) turns PDFs into vectors.
* The **online pipeline** (Nginx gateway on 8080, then the query service) turns a question into a cited answer.
* Both use the same embedding model, `jinaai/jina-embeddings-v2-small-en` (512 dimensions). This guarantees that
  questions and chunks live in the same vector space.
* Every component is its own container in `docker-compose.yml`. The stateless ones (query, embedding) scale with
  `--scale`. Qdrant scales by adding nodes to the cluster.

Keeping ingestion in its own service means a slow OCR job never competes with query traffic for the same process.
The only shared resources are the embedding replicas and Qdrant, and ingestion limits itself to
`INGEST_MAX_PARALLEL=2` documents at a time so it cannot flood them.

## 2. Offline pipeline

### 2.1 Parsing

`services/ingestion/parsing.py` reads each page with PyMuPDF. A page with fewer than 50 characters of text is treated
as scanned and sent to Tesseract OCR. Three of the five policies (home, motor, personal accident) are scanned, so OCR
is the slowest step: in the ingestion logs the home policy takes 69 to 81 s, while text PDFs take 21 to 44 s.

Cleaning removes lines that repeat on most pages (headers, footers) and bare page numbers. Short upper-case lines and
numbered clauses are detected as headings and stored as the `section` of the chunks that follow, so a citation can say
"Motor policy, page 1, SECTION I" and not only a page number.

### 2.2 Chunking

`services/ingestion/chunking.py` uses a token sliding window (tiktoken `cl100k_base`). Every token remembers the page
and section it came from, so a chunk's metadata is the page where it starts. The default is 512 tokens with 10%
overlap (51 tokens). Chunk size and overlap are request parameters, and any non-default setting is written to its own
collection (`policies_c{size}_o{pct}`), so experiments can never damage the production index.

| Collection | Chunk size | Overlap | Chunks |
|---|---|---|---|
| `policies_c256_o10` | 256 | 10% | 145 |
| `insurance_policies` (default) | 512 | 10% | 74 |
| `policies_c512_o0` | 512 | 0% | 67 |
| `policies_c512_o20` | 512 | 20% | 81 |
| `policies_c1024_o10` | 1024 | 10% | 38 |

### 2.3 Metadata

Every point stores `doc_id`, `doc_name`, `product` (motor, home, travel_domestic, travel_international,
personal_accident), `page`, `section`, `chunk_index`, `parser_version` and `indexed_at`. Keyword payload indexes on
`doc_id`, `doc_name` and `product` make the duplicate and version checks cheap filters instead of scans.

### 2.4 Duplicate prevention and incremental indexing

The document ID is the SHA 256 of the file bytes plus the parser version, and every point ID is a UUID5 of
`doc_id:chunk_index`. This gives three behaviors without any separate state store:

* **Same file again:** same ID. If all its chunks are already present, ingestion returns `duplicate` and writes nothing.
  Even if that check were bypassed, the deterministic point IDs would overwrite rather than duplicate.
* **Changed file with the same name:** new ID. The new chunks are written first, and only then are chunks with the
  same `doc_name` and a different `doc_id` deleted. Queries therefore always see either the old or the new version,
  never an empty document.
* **Parser improvement:** bumping `PARSER_VERSION` changes every ID, so running `/ingest/directory` re-indexes all
  documents with the new parser and cleans up the old chunks.

This is the "document versioning and incremental indexing" bonus feature.

### 2.5 Failure handling

`ingest_document` never raises. An invalid file, an OCR failure or an embedding outage is turned into a
`{"status": "failed", "reason": ...}` result, logged as JSON and counted in `rag_ingestion_failures_total{reason}`.
Calls to the embedding service are batched (32 chunks) with a timeout and bounded retries.

### 2.6 Online availability during ingestion (section 5.1)

`scripts/ingest_availability_test.py` checks that indexing new documents does not interrupt queries. It sends a
question through the gateway every 25 s, starts a full ingestion of all five PDFs into a fresh scratch collection
(real parsing, OCR, embedding and Qdrant writes on the same embedding replicas and Qdrant cluster the query service
uses), keeps asking until ingestion finishes, then deletes the scratch collection. Results:
`evaluation/results/ingestion_availability.txt`.

| Phase | Queries | Succeeded | Median latency | Max latency | Median embedding plus retrieval |
|---|---|---|---|---|---|
| Before ingestion | 3 | 3 | 1.05 s | 1.28 s | 106 ms |
| During ingestion (190 s, 77 chunks, 3 OCR documents) | 8 | 8 | 0.99 s | 1.48 s | 100 ms |
| After ingestion | 2 | 2 | 1.37 s | 1.41 s | 88 ms |

Every query during ingestion returned HTTP 200 with no measurable slowdown, including embedding and retrieval, the
two stages that share resources with ingestion. Three design choices make this work: ingestion is a separate
service, it processes at most two documents at a time, and it writes new chunks before deleting old ones, so a
document being re-indexed is never missing from search. One question (S08) abstained, as it also did in the baseline
run (section 5), so this is not caused by ingestion.

## 3. Vector store

Qdrant runs as a 3 node Raft cluster. Every collection is created with 3 shards and a replication factor of 2, so each
shard lives on two nodes and any single node can be lost without losing data. Each node has its own Docker volume, so
the index survives `docker compose down` and `up`.

**Failover evidence** (`evaluation/results/qdrant_failover_{before,during,after}.json`). We asked each node directly
for the top 5 chunks of 5 evaluation questions, stopped `qdrant-node2`, asked again, restarted it and asked a third
time. While node 2 was down, nodes 1 and 3 returned exactly the same top 5 chunk IDs as before for all 5 questions
(10 of 10 node answers identical), and after the restart all three nodes matched again. The query service kept
answering through the gateway during the outage (`fault_tests_serving.txt`).

## 4. Evaluation dataset

`evaluation/dataset/eval_questions.json` holds 50 questions: 15 simple factual, 10 complex and conditional, 10 cross
document, 5 exclusions and limitations, 5 unanswerable and 5 irrelevant. All 50 reference answers were checked by hand
against the PDFs (`verified: true`), and each answerable row lists its source document and pages. The 8 sample queries
from the brief are included and flagged. `scripts/validate_dataset.py` checks the counts, the schema and that every
cited page exists in the index. [evaluation_questions.md](evaluation_questions.md) shows the full set, and
`evaluation/dataset/CHANGELOG.md` records the corrections made during verification.

Known caveats in the source documents, which affect the scores:

* OCR text in the three scanned policies has recognition errors, and cited pages can be off by one.
* The motor policy contains no list of claim documents (question C01 is answered from the notice and cooperation duties).
* The domestic travel policy contradicts itself on proof of ownership limits (PKR 10,000 versus PKR 2,000).

## 5. Evaluation results (baseline)

**Setup.** `evaluation/run_eval.py` sends every question through the gateway with `include_retrieved=true`, so the
retrieved chunks are recorded even when the system abstains. `scripts/ragas_eval.py` scores the answerable rows with
Ragas 0.4.4 and Gemini 3.1 Flash Lite as the judge. The judge is a different model family from the generator
(Groq `openai/gpt-oss-20b`), which avoids a model grading its own output.

**Baseline configuration:** 512 tokens, 10% overlap, top k 5. 37 answerable rows were scored. S11, E05 and X04 were
skipped (S11 repeatedly made the judge produce runaway output; E05 got no answer during the run; X04 abstained with no
retrieved context to score). Raw answers: `evaluation/results/baseline_answers_50.json`. Scores:
`evaluation/results/ragas_scores.json`.

| Category | Rows | Faithfulness | Answer relevancy | Context precision | Context recall | Answer correctness |
|---|---|---|---|---|---|---|
| Simple factual | 14 | 0.81 | 0.75 | 0.47 | 0.76 | 0.65 |
| Complex and conditional | 10 | 0.82 | 0.78 | 0.44 | 0.79 | 0.66 |
| Cross document | 9 | 0.82 | 0.87 | 0.00 * | 0.54 | 0.57 |
| Exclusions and limitations | 4 | 0.83 ** | 0.86 | 0.00 * | 0.64 | 0.77 |
| **All scored rows** | **37** | **0.82** | **0.80** | **0.30** | **0.70** | **0.64** |

\* Context precision is exactly 0.00 on every cross document and exclusions row, while recall on the same rows is
0.54 to 0.64. Recall above zero means relevant evidence was retrieved, so a precision of exactly zero for all 13 rows
is not plausible. We treat the value as a scoring artifact, not a measurement, and have not yet found its cause. Without them, precision on the other 24 rows averages 0.46.
\** Faithfulness returned NaN for E01 and E02 (the judge extracted no statements), so this average covers 2 rows.

**Latency** (answered questions, baseline run): median 1.5 s end to end, P95 13.2 s. Embedding (median 37 ms) and
retrieval (median 23 ms) are negligible. The LLM call accounts for over 95% of the time, and the long P95 tail comes
from Groq rate limit retries, not from our services.

**Cost and tokens:** median 2,827 input and 320 output tokens per question. The whole 50 question run cost an
estimated USD 0.033 at Groq's list prices (we ran on the free tier).

### Abstention (evaluated separately, as section 7.1 requires)

Full table: `evaluation/results/abstention_results.md` (generated by `scripts/abstention_report.py`).

* Unanswerable questions: **5 of 5** correctly refused.
* Irrelevant questions: **5 of 5** correctly refused.
* Answerable questions: **36 of 39** answered; **3 wrongly refused** (S08, C01, X04).
* Overall answer or refuse decision correct: **46 of 49**.

The service has two abstention checks: a retrieval score floor (`MIN_RELEVANCE_SCORE = 0.5`) that skips the LLM, and
a `NO_ANSWER_IN_CONTEXT` sentinel the LLM emits when the excerpts don't answer the question. In practice the score
floor never fired. Even "What is the price of Bitcoin today?" retrieves chunks with a cosine score of 0.71, because
Jina embeddings put all English text in a fairly narrow similarity band. All 10 correct refusals came from the LLM.

All three wrong refusals came from the LLM sentinel, not the score floor: S08 and C01 retrieved chunks scoring 0.83
and 0.86. They are cases where the answer has to be assembled or inferred. C01 asks for a claim documents list that
the motor policy does not contain as a list (the reference answer is built from the notice and cooperation duties),
and X04 needs baggage clauses from two documents at once. The prompt tells the model to refuse rather than guess,
which is the right default for insurance, and these three refusals are its cost.

## 6. Experiments (section 7.2)

We varied three parameters, one at a time, from the baseline: chunk size, overlap and top k. Because of the free tier
limits (Groq 8,000 tokens per minute, Gemini 500 judge requests per day) each configuration was run on the same 5
answerable questions (S01, S04, S07, S10, C01), one minute apart. The table is generated by
`scripts/summarize_experiments.py` into `evaluation/results/experiments_7_2.md`.

| Config | Parameter changed | Faithfulness | Relevancy | Precision | Recall | Answer correctness | Avg latency | Median latency | Prompt tokens |
|---|---|---|---|---|---|---|---|---|---|
| A. Baseline: 512 tokens, 10% overlap, top k 5 | | 0.76 | 0.87 | 0.39 | 0.73 | 0.60 | 7.2 s | 4.1 s | 2,747 |
| B. 256 tokens, 10% overlap, top k 5 | chunk size | 0.74 | 0.85 | 0.29 | 0.70 | 0.56 | 1.7 s | 1.4 s | 1,557 |
| C. 512 tokens, 0% overlap, top k 5 | overlap | 0.99 | 0.92 | 0.37 | 0.73 | 0.74 | 1.4 s | 1.3 s | 2,835 |
| D. 512 tokens, 10% overlap, top k 3 | top k | 0.49 | 0.72 | 0.40 | 0.47 | 0.48 | 2.4 s | 1.9 s | 1,770 |

All four rows cover the same 5 questions (5 of 5 scored in every configuration).

**Interpreting a 5 question sample.** Five questions are enough to see direction, not to separate small differences:
one question moving from 0.2 to 0.8 shifts an average by 0.12. We therefore read differences under about 0.1 as no
difference.

**Top k (A versus D): the one clear effect.** Retrieving 3 chunks instead of 5 dropped context recall from 0.73 to
0.47 and answer correctness from 0.60 to 0.48. This matches the mechanism: insurance answers usually combine a cover
clause with a limit or a condition from another part of the policy, and with only 3 chunks one of them is often
missing. S07 (motor medical expenses) was answered at top k 5 but abstained at top k 3, and S10 scored 0 on
faithfulness: none of its claims could be traced to the 3 chunks it was given. The gain is 36% fewer prompt tokens (1,770 versus 2,747),
which is real money and real rate limit headroom, but not worth the recall loss for this domain.

**Chunk size (A versus B): a cost trade off, not a quality win.** 256 token chunks cut the prompt by 43% (1,557
versus 2,747 tokens) at the same top k, because each chunk carries half the text. Precision dropped (0.29 versus 0.39)
and correctness moved within noise (0.56 versus 0.60). Smaller chunks split long clauses, so the right clause is
retrieved in pieces next to unrelated fragments. Under Groq's 8,000 tokens per minute limit the smaller prompt fits
about five questions per minute instead of two or three, so 256 tokens is the better choice if throughput on the free
tier matters more than the last few points of quality.

**Overlap (A versus C): no effect we can claim.** The 0% overlap run scored highest on almost every metric, but its
retrieval quality is the same (recall 0.73 in both, precision 0.37 versus 0.39). The individual chunks differ, since
moving the boundaries changes what each chunk contains, yet with 512 token chunks the 10% overlap only shares 51
tokens between neighbours. The gain shows up only in the generated answers (faithfulness 0.99 versus 0.76,
correctness 0.74 versus 0.60), and the generator is not repeatable: gpt-oss-20b is a reasoning model, and its answers
to the same question change between runs even at temperature 0. We read this row as evidence that answer variance between
runs is about as large as the overlap effect, not as evidence that removing overlap helps. Overlap 0% does store 9%
fewer chunks (67 versus 74).

**Latency.** Embedding and retrieval together take a median of about 0.1 s across all 20 experiment queries (with
occasional spikes up to 2.8 s), so latency differences come from the LLM. The baseline's 7.2 s average is inflated
by two questions whose LLM call took 10.3 s and 18.5 s while Groq was rate limiting that run; its 4.1 s median is
affected too. The other three configurations sit at 1.3 to 1.9 s median. Smaller prompts are slightly faster, but at
this scale the provider's rate limit, not the configuration, decides latency.

**Choice.** We keep the baseline: 512 token chunks, 10% overlap and top k 5. Top k 5 protects recall, which matters
most for policy questions. 10% overlap costs almost nothing and protects clauses that cross a chunk boundary, which
the 5 question sample is too small to show. 256 token chunks are the documented fallback when LLM token budget is the
constraint.

**Resource use.** Smaller chunks mean more points (145 at 256 tokens versus 38 at 1024) and more embedding calls at
ingestion time, but the index stays tiny (well under 1 MB of vectors), so Qdrant memory and search time
(median 23 ms) are not a factor at this scale. Top k changes nothing at ingestion, but each extra chunk adds about 500
prompt tokens per question, which matters more than anything else here because Groq's per minute token limit, not
our hardware, caps throughput.

## 7. Fault tolerance (offline side and fixes we made)

| Scenario | Result | Evidence |
|---|---|---|
| Invalid document uploaded | Rejected with HTTP 422, logged with `reason: not_pdf`, service healthy afterwards | `fault_tests_ingestion.txt` |
| Duplicate document uploaded | Returned `duplicate`, no points written | `fault_tests_ingestion.txt` |
| Qdrant node fails | Remaining nodes returned identical results; queries kept working | section 3, `fault_tests_serving.txt` |
| Embedding replica fails | 5 of 5 queries succeeded with one replica stopped | `fault_tests_serving.txt` |
| LLM API unavailable | Bounded retries, then a clear 503 | `fault_tests_serving.txt` |
| High concurrent load (40 at once) | 2 answered, 38 got an immediate 429, no timeouts | `fault_tests_serving.txt` |
| Relevant context unavailable | Abstained | `fault_tests_serving.txt` |

Three of these failed the first time, and the fixes are part of the submission:

1. **Embedding replica down caused 504s.** The query service's embedding client waited too long on the dead replica
   before trying another. We cut the connect timeout to 1.5 s and the read timeout to 5 s and allowed 4 attempts, so
   Docker DNS rotates to the live replica well within the gateway's 30 s limit.
2. **High load caused 504s.** With 10 requests allowed per replica, queued requests waited on Groq past the gateway
   timeout. Lowering `QUERY_MAX_CONCURRENT` to 2 makes extra requests fail fast with 429, which is the honest answer
   when the upstream LLM is rate limited.
3. **Groq rate limits made experiment runs fail.** The LLM client retried a 429 after 1 s and 2 s, which is useless
   against a per minute window. It now honours Groq's `retry-after` header, capped at 10 s per wait so the request
   still fits inside the gateway timeout.

## 8. Bottlenecks

1. **The external LLM.** It is over 95% of latency and its free tier rate limit (8,000 tokens per minute, about two
   questions) is the real throughput ceiling. Adding query replicas cannot raise it.
2. **OCR during ingestion.** Scanned pages take seconds each. It only affects indexing time, not queries.
3. **Evaluation budget.** The Gemini free tier (500 judge calls per day, frequent 503 overloads) made the full Ragas run
   take several sessions and keys, and forced the 5 question experiment sample.

## 9. Limitations

* Experiment results rest on 5 questions per configuration, so only large differences are meaningful.
* Some Ragas scores are unreliable: context precision on the cross document and exclusion rows, and NaN faithfulness
  on E01 and E02.
* OCR errors in three of the five policies reduce retrieval quality and make some cited pages approximate.
* The relevance score floor is ineffective with this embedding model, so every off topic question still costs a full
  LLM call.
* Cross document questions are limited by a single top k list that one document can fill.

## 10. Improvements

1. **Calibrate the abstention threshold.** Irrelevant questions topped out at 0.72 while answered questions started at
   0.81, so a floor around 0.75 would refuse off topic questions without an LLM call while keeping every answered
   question in our set. It needs a larger off topic sample before going to production.
2. **Per document retrieval for comparisons.** Retrieve the top chunks per product (the `product` field is already
   indexed) and merge them, so a comparison question always sees both policies.
3. **Hybrid search and reranking.** Policy questions often hinge on exact terms (CNIC, deductible, Section II). Adding
   sparse BM25 vectors in Qdrant and a cross encoder reranker should lift context precision.
4. **Limit LLM output.** Set `max_tokens` and a low reasoning effort for gpt-oss-20b. Output ranged up to 1,541 tokens
   per answer, mostly hidden reasoning, which costs rate limit budget without improving short policy answers. This was
   left out of the experiments so all configurations stay comparable.
5. **Run the evaluation in CI.** Run a small fixed question set on every pull request and fail the build if answer
   correctness or abstention accuracy drops (the CI/CD regression bonus feature). The judge's free tier quota is the
   main obstacle.
