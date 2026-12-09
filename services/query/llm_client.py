"""
Step 4 of the query pipeline: generate an answer with the Groq LLM API.

Same reliability pattern as embed_client.py: timeout + bounded retries
with backoff. Raises LLMServiceDown after exhausting retries so app.py
can turn that into a clear error response instead of crashing.

LLM_MODE=stub swaps the real Groq call for a fixed, fast, fake answer.
Why this exists: Groq's free tier caps openai/gpt-oss-20b at 8000 tokens
PER MINUTE, and a typical prompt here runs ~2800-3300 tokens -- so the
real API sustains only ~2-3 queries/minute system-wide, no matter how many
query replicas are running. A real load test sweep (assignment section 8)
mostly measures Groq's rate limit, not our own infrastructure's scaling.
Running the same sweep with LLM_MODE=stub isolates embedding/retrieval/
query-service scaling behavior instead, with a fixed simulated LLM delay
standing in for generation time. Report these results separately from the
real end-to-end numbers, per the assignment's explicit allowance for this.
"""
import os
import time

import groq
from groq import Groq

from ragcommon.observability import log_event

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
# Override only for fault-injection testing (section 9: "LLM API
# unavailable" -- point this at an unreachable address to verify the
# retry + graceful-error path without needing to actually take Groq down).
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL") or None
MAX_ATTEMPTS = 3
TIMEOUT_SECONDS = 30

LLM_MODE = os.getenv("LLM_MODE", "real")  # "real" or "stub" -- see module docstring
STUB_LATENCY_SECONDS = float(os.getenv("STUB_LLM_LATENCY_SECONDS", "1.0"))
STUB_ANSWER = (
    "[SIMULATED ANSWER -- LLM_MODE=stub] This response did not come from a real "
    "LLM call. It exists only to load-test the infrastructure (embedding, "
    "retrieval, the query service itself) without being bottlenecked by Groq's "
    "free-tier rate limit. Do not use this for answer-quality evaluation."
)

# Groq's published per-token price for this model (USD per token, from
# https://api.groq.com/openai/v1/models). Used only to estimate cost for
# the monitoring dashboards, not for billing. Update these if GROQ_MODEL
# changes -- Groq periodically retires and renames models, so re-check
# that model id against that endpoint if generation starts failing with
# an HTTP 404.
INPUT_COST_PER_TOKEN = 0.00000017
OUTPUT_COST_PER_TOKEN = 0.00000036

client = Groq(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL, timeout=TIMEOUT_SECONDS)


class LLMServiceDown(Exception):
    """Raised when the LLM API still fails after all retries."""


# Two waits of at most 10 s keep the whole request under the gateway's 30 s read timeout.
MAX_RATE_LIMIT_WAIT_SECONDS = 10


def _retry_after_seconds(error):
    """Seconds Groq asks us to wait after a 429, capped at MAX_RATE_LIMIT_WAIT_SECONDS."""
    try:
        value = float(error.response.headers.get("retry-after", 5))
    except (AttributeError, TypeError, ValueError):
        value = 5.0
    return min(max(value, 1.0), MAX_RATE_LIMIT_WAIT_SECONDS)


def generate_answer(prompt):
    """
    Call the LLM with the prompt. Returns (answer_text, usage) where usage
    is {"input_tokens", "output_tokens", "cost_usd"}.
    """
    if LLM_MODE == "stub":
        time.sleep(STUB_LATENCY_SECONDS)
        # Rough 4-chars-per-token estimate -- good enough for load-test
        # reporting, not meant to be billing-accurate (nothing was billed).
        return STUB_ANSWER, {
            "input_tokens": len(prompt) // 4,
            "output_tokens": len(STUB_ANSWER) // 4,
            "cost_usd": 0.0,
        }

    wait_seconds = 1
    rate_limit_wait = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
            )
            answer = response.choices[0].message.content
            input_tokens = response.usage.prompt_tokens
            output_tokens = response.usage.completion_tokens
            cost_usd = round(
                input_tokens * INPUT_COST_PER_TOKEN + output_tokens * OUTPUT_COST_PER_TOKEN, 6
            )
            return answer, {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
            }

        except groq.APIStatusError as error:
            problem = f"HTTP {error.status_code}"
            if error.status_code < 500 and error.status_code != 429:
                # 4xx (other than rate-limit) = our request is wrong; retrying won't help.
                raise LLMServiceDown(f"LLM API rejected request: {problem}") from error
            if error.status_code == 429:
                # Groq's limit is per minute, so a 1-2 s backoff just hits it again.
                # Wait as long as Groq asks (retry-after), capped so a request never hangs.
                rate_limit_wait = _retry_after_seconds(error)
        except groq.APIConnectionError as error:
            problem = type(error).__name__
        except Exception as error:
            problem = type(error).__name__

        log_event("llm_retry", level="WARNING", attempt=attempt, problem=problem)
        if attempt < MAX_ATTEMPTS:
            if rate_limit_wait is not None:
                time.sleep(rate_limit_wait)
                rate_limit_wait = None
            else:
                time.sleep(wait_seconds)
                wait_seconds = wait_seconds * 2

    raise LLMServiceDown(f"LLM API failed {MAX_ATTEMPTS} times")
