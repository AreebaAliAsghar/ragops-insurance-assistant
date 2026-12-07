"""
Step 3 of the query pipeline: turn the question + retrieved chunks into a
prompt for the LLM.

Pure function, no I/O -- easy to unit test and to tune during the
chunk-size / top-k experiments (assignment section 7.2) without touching
any other file.
"""

from abstain import NO_ANSWER_SENTINEL

SYSTEM_INSTRUCTIONS = (
    "You are an assistant answering questions about insurance policies, "
    "using ONLY the numbered excerpts below. Cite the excerpt number in "
    "square brackets, e.g. [1], right after each claim you make. "
    "If the excerpts do not contain enough information to answer the "
    f"question, respond with exactly the single word {NO_ANSWER_SENTINEL} "
    "and nothing else -- do not explain why, just that word."
)


def build_prompt(question, sources):
    excerpts = []
    for i, source in enumerate(sources, start=1):
        excerpts.append(
            f"[{i}] ({source['doc_name']}, page {source['page']}, {source['section']})\n"
            f"{source['text']}"
        )
    context = "\n\n".join(excerpts) if excerpts else "(no relevant excerpts found)"

    return (
        f"{SYSTEM_INSTRUCTIONS}\n\n"
        f"Excerpts:\n{context}\n\n"
        f"Question: {question}\n"
        f"Answer:"
    )
