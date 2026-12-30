import re
from functools import lru_cache
from pathlib import Path

import pdfplumber

DISPOSITION = re.compile(
    r"\b(?:we (?:affirm|reverse|vacate|remand|dismiss|deny|grant)"
    r"|(?:judgment|relief|petition|appeal|case|conviction|sentence) (?:is|are) "
    r"(?:affirmed|reversed|vacated|remanded|dismissed|denied|granted)"
    r"|(?:affirmed|reversed|vacated|remanded|dismissed)(?=[.!]))\b",
    re.IGNORECASE,
)
HEADER = re.compile(r"^Case: .*? Date Filed: [^\n]+\n", re.MULTILINE)
FOOTNOTE = re.compile(r"\n\s*_{4,}[^\n]*\n\s*\d+\s+")
OUTCOME_QUESTION = re.compile(
    r"\b(?:decide[ds]?|disposition|holding|outcome|rul(?:e|ed|ing)|held|"
    r"who won|dispose(?:d)? of|what happened to|appeal to proceed|"
    r"affirm(?:ed)?|revers(?:e|ed)|remand(?:ed)?|den(?:y|ied))\b",
    re.IGNORECASE,
)


def normalize_name(value: str) -> str:
    value = re.sub(r"\b(?:vs\.?|versus)\b", "v", value.casefold())
    return " ".join(re.findall(r"\w+", value))


def read_opinion(directory: Path, *, edges_only=False):
    text_file = directory / "opinion.txt"
    if text_file.is_file():
        full_text = text_file.read_text(encoding="utf-8").strip()
        if full_text:
            if edges_only and len(full_text) > 6000:
                return [(None, full_text[:3000]), (None, full_text[-3000:])]
            return [(None, full_text)]

    pdf_file = directory / "opinion.pdf"
    if not pdf_file.is_file():
        return []
    with pdfplumber.open(pdf_file) as pdf:
        indexes = range(len(pdf.pages))
        if edges_only and len(pdf.pages) > 3:
            indexes = (0, len(pdf.pages) - 2, len(pdf.pages) - 1)
        pages = []
        for index in indexes:
            text = pdf.pages[index].extract_text() or ""
            text = HEADER.sub("", text)
            footnote = FOOTNOTE.search(text)
            if edges_only and footnote:
                text = text[:footnote.start()]
            text = re.sub(r"\n\s*\d+\s*$", "", text)
            text = re.sub(r"(?<=\w)-\n(?=\w)", "", text).strip()
            if text:
                pages.append((index + 1, text))
    return pages


@lru_cache(maxsize=256)
def find_disposition(path: Path):
    for page, text in reversed(read_opinion(path, edges_only=True)):
        text = " ".join(text.split())
        hits = list(DISPOSITION.finditer(text))
        if hits:
            match = hits[-1]
            start = max(text.rfind(ending, 0, match.start()) for ending in (". ", "! ", "? ")) + 1
            end = re.search(r"[.!?](?:\s|$)", text[match.end():])
            end = match.end() + end.end() if end else len(text)
            return page, text[max(start, match.start() - 500):end].strip()
    return None
