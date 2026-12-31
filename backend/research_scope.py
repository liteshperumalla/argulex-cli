"""Conservative, local corpus-coverage checks; not a legal relevance classifier."""
import re
from datetime import date

# Deliberately limit checks to explicit requests; do not reject an issue search
# simply because its vocabulary is absent from metadata.
_DATE = re.compile(
    r"\b(?:filed|decided|issued|published|opinions?|decisions?|rulings?|judgments?)"
    r"\s+(?:in|during|after|since|from)\s+(?:the year\s+)?(\d{4})\b", re.I,
)
_FICTION = re.compile(
    r"\b(?:fictional|invented|made[- ]up|nonexistent)\s+(?:[\w'-]+\s+){0,7}"
    r"(?:case|statute|act|law|opinion|decision)\b", re.I,
)
_DOCUMENT = re.compile(r"\b(?:transcript|testimony|document|exhibit|deposition|contract|brief|file)\b", re.I)
_ABSENT = re.compile(
    r"\b(?:never (?:been )?|not (?:been )?)(?:added|uploaded|provided|supplied|included|indexed|shared)"
    r"\b|\b(?:not in|absent from|outside) (?:this|the|your) (?:corpus|collection|knowledge base)\b",
    re.I,
)
_CASE = re.compile(r"\b[\w'’.-]+\s+(?:v\.|vs\.?|versus)\s+[\w'’.-]+\b", re.I)
_IN_RE = re.compile(r"\bIn [Rr]e\s*:?\s+[A-Z][\w'’-]+")
_REPORTER = re.compile(
    r"\b\d{1,4}\s+(?:U\.?\s*S\.?|S\.?\s*Ct\.?|"
    r"F\.?\s*(?:2d|3d|4th|App['’]?x|Supp\.?\s*(?:2d|3d)?))\s+\d{1,6}\b",
    re.I,
)
_AUTHORITY_REQUEST = re.compile(
    r"\b(?:case|opinion|decision|holding|disposition|outcome|ruling|decid(?:e|ed)|"
    r"held|court|summari[sz]e|judgment|precedent|appeal|cite|explain)\b", re.I,
)

MESSAGES = {
    "outside_date": "The requested filing or decision year is beyond the coverage of this opinion collection. No ruling for that period can be established here.",
    "fictional_authority": "The question identifies a fictional or invented authority. This collection cannot establish a real ruling or legal interpretation for it.",
    "unavailable_document": "The requested document is described as unavailable in this collection. Provide the relevant public document or excerpts separately; no contents can be established here.",
    "unmatched_authority": "The requested case name or reporter citation could not be matched to the indexed case catalog. Check the exact title or citation. This does not establish whether the case exists elsewhere.",
    "no_sources": "No relevant passages were found in the active opinion collection. The available evidence is insufficient to answer.",
}


def scope_reason(question, cases, matching_ids, *, current_year=None):
    """Return a known abstention reason or None (retrieve; not proof of answerability).

    A known alias preserves normal retrieval, including questions comparing cases.
    A missing alias only means no catalog match, never that a case does not exist.
    """
    current_year = current_year if current_year is not None else date.today().year
    years = [
        int(value[:4]) for case in cases.values()
        if isinstance(value := case.get("dateFiled"), str)
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
    ]
    newest = min(current_year, max(years, default=current_year))
    if any(int(match[1]) > newest for match in _DATE.finditer(question)):
        return "outside_date"
    if _FICTION.search(question):
        return "fictional_authority"
    if _DOCUMENT.search(question) and _ABSENT.search(question):
        return "unavailable_document"
    if not matching_ids and _AUTHORITY_REQUEST.search(question) and (
        _CASE.search(question) or _IN_RE.search(question) or _REPORTER.search(question)
    ):
        return "unmatched_authority"
    return None
