import logging
import re
from functools import lru_cache
from pathlib import Path

from backend.opinions import find_disposition, normalize_name, read_opinion

logger = logging.getLogger(__name__)
POSTURE = re.compile(
    r"\b(?:appeals? (?:from|the|his|her)|appeal from|petition(?:er)? (?:seeks|for)|"
    r"filed a petition|granted certiorari)\b", re.I,
)
HOLDING = re.compile(
    r"^(?:We (?:(?:therefore|accordingly) )?(?:hold|conclude) that |"
    r"For these reasons, we (?:hold|conclude) that )|"
    r"\b(?:the relief he seeks|the relief she seeks|this claim|this petition) "
    r"(?:is properly brought|is procedurally barred|is timely|is untimely)\b", re.I,
)
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def matching_cases(prompt, cases):
    normalized = f" {normalize_name(prompt)} "
    matches = []
    for case_id, case in cases.items():
        aliases = [case.get("caseName"), case.get("caseNameFull"), *(case.get("citation") or [])]
        if any(isinstance(alias, str) and alias.strip() and
               f" {normalize_name(alias)} " in normalized for alias in aliases):
            matches.append(case_id)
    return matches


def opinion_url(case):
    path = case.get("absolute_url") or ""
    if path.startswith("/opinion/"):
        return f"https://www.courtlistener.com{path}"
    return None


@lru_cache(maxsize=128)
def authority_evidence(directory: Path):
    disposition = find_disposition(directory)
    posture = None
    holding = None
    for position, (page, original) in enumerate(read_opinion(directory)):
        text = " ".join(original.split())
        if position == 0:
            opening = SENTENCE_BREAK.split(text[:1800])
            posture = next(((page, sentence) for sentence in opening[:-1] if POSTURE.search(sentence)), None)
        for sentence in SENTENCE_BREAK.split(text):
            if len(sentence) > 900:
                continue
            if holding is None and HOLDING.search(sentence):
                holding = (page, sentence)
                break
        if holding:
            break
    return {
        name: {"passage": match[1], "page": match[0]} if match else None
        for name, match in (("disposition", disposition), ("posture", posture), ("holding", holding))
    }


def authority_card(case_id, case):
    directory = case.get("_opinion_directory")
    if not directory:
        return None
    try:
        evidence = authority_evidence(directory)
    except (OSError, ValueError):
        logger.warning("Could not extract opinion passages for case %s", case_id)
        return None
    return {
        "case_id": case_id,
        "case_name": case.get("caseName"),
        "court": case.get("court"),
        "date_filed": case.get("dateFiled"),
        "docket_number": case.get("docketNumber"),
        "publication_status": case.get("status"),
        "citations": case.get("citation") or [],
        "url": opinion_url(case),
        "passages": evidence,
    }
