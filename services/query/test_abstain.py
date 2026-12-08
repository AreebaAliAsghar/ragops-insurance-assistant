"""
Tests for the sources rule in abstain.py. No Docker, no network.

    python services/query/test_abstain.py

Prints "all tests passed" if every check holds.
"""
from abstain import visible_sources

CHUNKS = [
    {"doc_id": "a", "doc_name": "x.pdf", "page": 1, "section": "S", "score": 0.8, "text": "t"},
    {"doc_id": "b", "doc_name": "y.pdf", "page": 2, "section": "S", "score": 0.7, "text": "u"},
]


def test_default_answer_returns_sources():
    # Unchanged behaviour: an answered question always shows its sources
    assert visible_sources(CHUNKS, abstained=False) == CHUNKS


def test_default_abstention_hides_sources():
    # Unchanged behaviour: a refusal never shows citations
    assert visible_sources(CHUNKS, abstained=True) == []


def test_flag_on_abstention_returns_sources():
    # Evaluation: the retrieved chunks come back so Ragas can score them
    assert visible_sources(CHUNKS, abstained=True, include_retrieved=True) == CHUNKS


def test_flag_on_answer_returns_sources():
    assert visible_sources(CHUNKS, abstained=False, include_retrieved=True) == CHUNKS


def test_empty_sources_stay_empty():
    assert visible_sources([], abstained=True, include_retrieved=True) == []
    assert visible_sources([], abstained=False) == []


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"PASS {name}")
    print("all tests passed")
