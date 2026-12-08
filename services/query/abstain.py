"""
Step 5 of the query pipeline: decide when to abstain instead of returning
an answer, so the system never makes up facts it has no support for.

Two separate checks, used at different points in app.py:
  - no_relevant_context(sources): nothing retrieved is relevant enough to
    even bother asking the LLM (e.g. the Bitcoin / spacecraft questions).
  - llm_declined(answer_text): the LLM itself said it couldn't find the
    answer in the given excerpts.

llm_declined() used to keyword-match free-form phrases like "does not
contain" in the LLM's answer. That broke in practice: the model said "do
not contain" (different conjugation) and "any information" instead of "no
information", so the keyword list missed it and the system returned an
answer it had just said was unsupported. Free-form text is too variable to
pattern-match reliably, so instead prompt.py asks the LLM to emit this
exact sentinel when it can't answer, and we just check for that string.
"""

MIN_RELEVANCE_SCORE = 0.5

NO_ANSWER_SENTINEL = "NO_ANSWER_IN_CONTEXT"

ABSTAIN_MESSAGE = (
    "I don't have enough information in the policy documents to answer this "
    "question confidently, so I'm not going to guess."
)


def no_relevant_context(sources):
    return not sources or sources[0]["score"] < MIN_RELEVANCE_SCORE


def visible_sources(sources, abstained, include_retrieved=False):
    """
    Which chunks go back in the response.

    Normal users: when the answer abstains, no sources are shown, so a refusal
    never looks supported by citations it did not use.
    Evaluation (include_retrieved=True): the retrieved chunks are returned even
    on an abstention, so Ragas can score context precision and recall for it.
    """
    if abstained and not include_retrieved:
        return []
    return sources


def llm_declined(answer_text):
    return NO_ANSWER_SENTINEL in answer_text
