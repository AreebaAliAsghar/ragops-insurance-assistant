"""
Step 1 of ingestion: read a PDF and turn it into clean paragraphs.

Each paragraph remembers:
  - which page it came from
  - which section heading it is under (e.g. "EXCLUSIONS")
so answers can later cite "Motor policy, page 4, EXCLUSIONS".
"""
import re
from collections import Counter

import pymupdf  # the PDF reading library (also called "fitz")

# Pages with fewer characters than this are treated as scanned images and OCR'd.
MIN_CHARS_FOR_TEXT_PAGE = 50

# Increase this number whenever you change how text is parsed, cleaned or chunked.
# It is part of every document's ID, so after a change all files get new IDs and
# are re-indexed automatically (and their old chunks are deleted).
# History:  v1 = first version   v2 = OCR noise cleanup
PARSER_VERSION = "v2"


class InvalidDocumentError(Exception):
    """Raised when a file can't be ingested (not a PDF, corrupt, scanned image...).

    `reason` is a short label like "not_pdf" that we use in metrics and logs.
    """

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def guess_product(filename):
    """Work out the insurance product from the file name."""
    name = filename.lower()
    if "motor" in name:
        return "motor"
    if "home" in name:
        return "home"
    if "domestic" in name:
        return "travel_domestic"
    if "countries" in name or "travel" in name:
        return "travel_international"
    if "accident" in name:
        return "personal_accident"
    return "other"


def ocr_page(page):
    """
    Read text from a scanned page using Tesseract OCR.
    (Some of the UBL PDFs - Home, Motor, Personal Accident - are scanned images.)
    """
    try:
        ocr_result = page.get_textpage_ocr(language="eng", dpi=300, full=True)
        return page.get_text("text", textpage=ocr_result, sort=True)
    except Exception as error:
        raise InvalidDocumentError("ocr_failed", f"OCR failed (is Tesseract installed?): {error}")


def read_pdf_pages(file_bytes):
    """Open the PDF and return a list with the text of each page."""
    # A real PDF file always starts with "%PDF".
    if not file_bytes.startswith(b"%PDF"):
        raise InvalidDocumentError("not_pdf", "file is not a PDF")

    try:
        pdf = pymupdf.open(stream=file_bytes, filetype="pdf")
    except Exception as error:
        raise InvalidDocumentError("corrupt_pdf", f"could not open PDF: {error}")

    if pdf.needs_pass:
        raise InvalidDocumentError("encrypted_pdf", "PDF is password protected")

    pages = []
    for page in pdf:
        text = page.get_text("text", sort=True)
        if len(text.strip()) < MIN_CHARS_FOR_TEXT_PAGE:
            text = ocr_page(page)   # no text layer -> it's a scanned image
        pages.append(text)
    pdf.close()

    total_characters = sum(len(page.strip()) for page in pages)
    if total_characters < 200:
        raise InvalidDocumentError("no_text", "PDF has no readable text (maybe a scanned image)")

    return pages


def clean_line(line):
    """Remove odd characters and extra spaces from one line."""
    line = line.replace("­", "")      # invisible soft hyphen
    line = line.replace(" ", " ")     # non-breaking space

    # OCR noise from scanned pages:
    line = re.sub(r"\bSECTION Il\b", "SECTION II", line)   # OCR reads "II" as "Il"
    line = re.sub(r"\s_\s", " ", line)                     # stray underscores
    line = re.sub(r"(\s+[.:;|_]){2,}\s*$", "", line)       # junk like " . : :" at line end

    line = re.sub(r"\s+", " ", line)       # many spaces -> one space
    return line.strip()


def find_repeated_lines(pages):
    """
    Find header/footer lines, such as the company name printed on every page.
    A line counts as a header/footer if it appears on at least half of the pages.
    """
    counts = Counter()
    for page in pages:
        unique_lines_on_page = {clean_line(line) for line in page.splitlines()}
        counts.update(unique_lines_on_page)

    min_pages = max(3, len(pages) // 2)
    return {line for line, count in counts.items() if count >= min_pages and line}


def is_page_number(line):
    """True for lines like '3', 'Page 3' or 'Page 3 of 10'."""
    return re.fullmatch(r"(page\s*)?\d+(\s*of\s*\d+)?", line, re.IGNORECASE) is not None


def is_heading(line):
    """
    Guess whether a line is a section heading.

    Examples that count as headings:
      "SECTION 2 - EXCLUSIONS"      (starts with Section/Part/Chapter/Clause)
      "GENERAL CONDITIONS"          (mostly capital letters)
      "4.2 Claims Procedure"        (short line starting with a number)

    Examples that do NOT count:
      "1. Accidental Death 100%"    (a row of a benefits table)
      "(1) FEDERAL INSURANCE OMBUDSMAN"  (an item in a list)
    """
    if len(line) < 3 or len(line) > 90:
        return False
    if line.endswith((".", ",", ";")):   # headings don't end like sentences
        return False
    if "%" in line or line.startswith("("):   # table rows and list items
        return False

    first_word = line.split()[0].lower()
    if first_word in ("section", "part", "chapter", "clause", "article"):
        return True

    letters = [ch for ch in line if ch.isalpha()]
    if len(letters) >= 4:
        uppercase_share = sum(ch.isupper() for ch in letters) / len(letters)
        if uppercase_share > 0.85:
            return True

    starts_with_number = re.match(r"^\d{1,2}(\.\d{1,2})*\.?\s+[A-Z]", line) is not None
    if starts_with_number and len(line.split()) <= 8:
        return True

    return False


def parse_pdf(file_bytes):
    """
    Main function: PDF bytes -> list of paragraphs.

    Each paragraph is a dict: {"text": ..., "page": ..., "section": ...}
    """
    pages = read_pdf_pages(file_bytes)
    repeated_lines = find_repeated_lines(pages)

    paragraphs = []
    current_section = "GENERAL"

    for page_number, page_text in enumerate(pages, start=1):
        current_lines = []   # lines of the paragraph we are building

        for raw_line in page_text.splitlines():
            line = clean_line(raw_line)

            # Skip empty lines, headers/footers and page numbers.
            # An empty line also means "the current paragraph has ended".
            skip = (line == "" or line in repeated_lines or is_page_number(line))
            if skip:
                if current_lines:
                    paragraphs.append({"text": " ".join(current_lines),
                                       "page": page_number, "section": current_section})
                    current_lines = []
                continue

            # A heading ends the previous paragraph and starts a new section.
            if is_heading(line):
                if current_lines:
                    paragraphs.append({"text": " ".join(current_lines),
                                       "page": page_number, "section": current_section})
                current_section = line
                current_lines = [line]   # keep the heading text inside the chunk too
                continue

            current_lines.append(line)

        # Save the last paragraph on the page.
        if current_lines:
            paragraphs.append({"text": " ".join(current_lines),
                               "page": page_number, "section": current_section})

    return paragraphs
