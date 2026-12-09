# Section 7.2: experiment results

Rows compared (same for every configuration): S01, S04, S07, S10, C01.
Judge: gemini-3.1-flash-lite (Ragas). Answers: Groq openai/gpt-oss-20b via the query service.
Latency is the end-to-end /query time for those rows, from the logged latency_ms. The mean is
sensitive to Groq rate-limit retries on single rows, so the median is shown as well.
Prompt tokens is the mean LLM input size, which drives both cost and the Groq per-minute budget.

| Config | Parameter changed | Faithfulness | Relevancy | Precision | Recall | Answer correctness | Avg latency | Median latency | Prompt tokens | Rows |
|---|---|---|---|---|---|---|---|---|---|---|
| Baseline: 512 tokens, 10% overlap, top-k 5 | - | 0.76 | 0.87 | 0.39 | 0.73 | 0.60 | 7.2 s | 4.1 s | 2747 | 5/5 |
| 256 tokens, 10% overlap, top-k 5 | chunk size | 0.74 | 0.85 | 0.29 | 0.70 | 0.56 | 1.7 s | 1.4 s | 1557 | 5/5 |
| 512 tokens, 0% overlap, top-k 5 | overlap | 0.99 | 0.92 | 0.37 | 0.73 | 0.74 | 1.4 s | 1.3 s | 2835 | 5/5 |
| 512 tokens, 10% overlap, top-k 3 | top-k | 0.49 | 0.72 | 0.40 | 0.47 | 0.48 | 2.4 s | 1.9 s | 1770 | 5/5 |
