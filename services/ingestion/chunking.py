"""
Step 2 of ingestion: split the paragraphs into fixed-size chunks.

How it works (a "sliding window"):
  1. Turn all the text into one long list of tokens (a token is roughly 3/4 of a word).
  2. Remember, for every token, which page and section it came from.
  3. Cut the list into windows of `chunk_size` tokens.
  4. Start each new window a little before the previous one ended (the "overlap"),
     so a sentence cut at a boundary still appears whole in one of the chunks.

Example with chunk_size=512 and overlap=0.10:
  overlap tokens = 51, so the windows start at 0, 461, 922, ...
"""
import tiktoken

# The same tokenizer OpenAI models use. We only use it to count and cut tokens.
tokenizer = tiktoken.get_encoding("cl100k_base")


def count_tokens(text):
    return len(tokenizer.encode(text))


def make_chunks(paragraphs, chunk_size=512, overlap=0.10):
    """
    paragraphs: list of {"text", "page", "section"} from parsing.py
    chunk_size: tokens per chunk (we test 256, 512 and 1024)
    overlap:    fraction of chunk_size shared with the previous chunk (0, 0.1, 0.2)

    Returns a list of chunks: {"index", "text", "page", "section", "n_tokens"}
    """
    if overlap < 0 or overlap >= 0.5:
        raise ValueError("overlap must be between 0 and 0.5")

    # --- 1 & 2: one long token list + page/section of every token -----------
    all_tokens = []
    token_pages = []
    token_sections = []

    for paragraph in paragraphs:
        # "\n\n" keeps paragraphs separated when we turn tokens back into text
        tokens = tokenizer.encode(paragraph["text"] + "\n\n")
        all_tokens.extend(tokens)
        token_pages.extend([paragraph["page"]] * len(tokens))
        token_sections.extend([paragraph["section"]] * len(tokens))

    # --- 3 & 4: slide the window ---------------------------------------------
    overlap_tokens = int(chunk_size * overlap)
    step = chunk_size - overlap_tokens     # how far the window moves each time

    chunks = []
    start = 0
    while start < len(all_tokens):
        end = start + chunk_size
        window = all_tokens[start:end]

        chunks.append({
            "index": len(chunks),
            "text": tokenizer.decode(window).strip(),
            "page": token_pages[start],        # page where this chunk begins
            "section": token_sections[start],  # section where this chunk begins
            "n_tokens": len(window),
        })

        if end >= len(all_tokens):   # this window reached the end of the document
            break
        start += step

    return chunks
