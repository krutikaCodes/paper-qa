from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from datetime import datetime
from typing import Any

from paperqa.university_rankings import top_university_matches

# Phase 2 plan: missing data counts as neutral, not as bad. Not knowing a paper's
# venue (e.g. an arXiv-only paper) is not evidence that the paper is weak.
NEUTRAL_SCORE = 0.5
# Matches DocDetails.UNDEFINED_JOURNAL_QUALITY: the venue's quality is unknown
UNKNOWN_SOURCE_QUALITY = -1
# Papers scoring below this are called low-trust in the gather_evidence warning
LOW_TRUST_THRESHOLD = 0.6
# Citations per year that give the full citation score, on a log scale. Phase 3:
# was 20, so every established paper got the full score and only venue and
# university separated them (17 papers had just 7 distinct trust scores).
# 1000 was tried next, but it pushed respected papers below LOW_TRUST_THRESHOLD
# (PaperQA2 0.54, REALM 0.55, WebGPT 0.59 on the E1 papers), and more low-trust
# warnings make the agent search more. 200 still separates the scores (E2 papers: 7
# distinct instead of 5) with no well-known paper flagged; the planted low-trust
# papers stay flagged at every value from 20 to 1000.
CITATIONS_PER_YEAR_FOR_FULL_SCORE = 200.0


def _get_value(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return default

    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default


def _set_field(obj: Any, name: str, value: Any) -> None:
    """Set a field on a record without re-validating the whole record.

    Phase 3 fix: DocDetails has validate_assignment=True, so a plain setattr re-runs
    all its validators, which rebuild the BibTeX citation; pybtex then scans every
    installed package for plugins (about 1.2 s per assignment on Windows). Three
    assignments per paper added about 13 s after every gather_evidence call with the
    trust score on. These fields do not affect any other field, so validation is
    skipped.
    """
    model_fields = getattr(type(obj), "model_fields", None)
    if model_fields is not None and name in model_fields:
        obj.__dict__[name] = value
        obj.__pydantic_fields_set__.add(name)
    else:
        setattr(obj, name, value)


def _store_trust_score(obj: Any, score: float) -> float:
    if isinstance(obj, MutableMapping):
        obj["trust_score"] = score
    elif hasattr(obj, "trust_score"):
        _set_field(obj, "trust_score", score)
    return score


def _store_university_matches(
    obj: Any, institutions: Any, matches: list[tuple[str, int]]
) -> None:
    if isinstance(obj, MutableMapping):
        obj["top_university_affiliations"] = (
            [name for name, _ in matches] if institutions is not None else None
        )
        obj["top_university_rank"] = matches[0][1] if matches else None
    else:
        if hasattr(obj, "top_university_affiliations"):
            _set_field(
                obj,
                "top_university_affiliations",
                [name for name, _ in matches] if institutions is not None else None,
            )
        if hasattr(obj, "top_university_rank"):
            _set_field(obj, "top_university_rank", matches[0][1] if matches else None)


def _normalize_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"true", "yes", "y", "1"}:
            return True
        if cleaned in {"false", "no", "n", "0"}:
            return False
    return bool(value)


def _normalize_source_quality(value: Any) -> float:
    if value is None or value == UNKNOWN_SOURCE_QUALITY:
        return NEUTRAL_SCORE

    if isinstance(value, str):
        cleaned = " ".join(
            value.strip().lower().replace("-", " ").replace("_", " ").split()
        )
        mapping = {
            "0": 0.0,
            "poor": 0.0,
            "poor quality": 0.0,
            "predatory": 0.0,
            "low": 0.0,
            "low quality": 0.0,
            "1": 0.5,
            "fair": 0.5,
            "medium": 0.5,
            "moderate": 0.5,
            "peer reviewed": 0.5,
            "reviewed": 0.5,
            "2": 0.8,
            "good": 0.8,
            "high": 0.8,
            "high quality": 0.8,
            "domain leading": 0.8,
            "domain leading peer reviewed": 0.8,
            "3": 1.0,
            "excellent": 1.0,
            "excellent quality": 1.0,
            "very high": 1.0,
            "highest quality": 1.0,
            "highest quality peer reviewed": 1.0,
        }
        if cleaned in mapping:
            return mapping[cleaned]

        try:
            value = float(cleaned)
        except ValueError:
            return 0.0

    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0

    if numeric <= 0:
        return 0.0
    if numeric >= 3:
        return 1.0
    return {0: 0.0, 1: 0.5, 2: 0.8, 3: 1.0}.get(int(round(numeric)), 0.0)


def _citation_score(citation_count: Any, year: Any) -> float:
    try:
        citations = int(citation_count)
    except (TypeError, ValueError):
        return NEUTRAL_SCORE  # Citation count unknown

    if citations <= 0:
        return 0.0  # Known to have no citations

    try:
        publication_year = int(year)
    except (TypeError, ValueError):
        return NEUTRAL_SCORE  # Can't compute citations per year

    if publication_year <= 0:
        return 0.0

    age_years = max(1, datetime.now().year - publication_year)
    citations_per_year = citations / age_years
    return min(
        1.0,
        math.log1p(citations_per_year) / math.log1p(CITATIONS_PER_YEAR_FOR_FULL_SCORE),
    )


def _paper_year(value: Any, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    if isinstance(value, datetime):
        return value.year
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit() and len(stripped) == 4:
            return int(stripped)
        try:
            return datetime.fromisoformat(stripped).year
        except ValueError:
            return fallback
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def score_trust(file: Any) -> float:
    """Score a paper-like record on a 0.0 to 1.0 trust scale.

    The score combines source quality, citations per year, retraction status,
    metadata completeness, and whether an author is affiliated with a top-100
    research university. Store the score on mutable mappings and records with a
    trust_score field.
    """
    source_quality = _get_value(
        file,
        "source_quality",
        "sourceQuality",
        "journal_quality",
        "journalQuality",
        "quality",
    )
    citations = _get_value(file, "citation_count", "citationCount", "cited_by_count")
    year = _paper_year(
        _get_value(file, "year", "publication_year", "publicationYear"),
        _paper_year(_get_value(file, "publication_date", "publicationDate")),
    )
    retracted = _normalize_bool(
        _get_value(file, "is_retracted", "retracted", "isRetracted")
    )
    institutions = _get_value(
        file, "institutions", "affiliations", "author_affiliations"
    )
    university_matches = top_university_matches(institutions)
    _store_university_matches(file, institutions, university_matches)

    if retracted is True:
        return _store_trust_score(file, 0.0)

    source_score = _normalize_source_quality(source_quality)
    citation_score = _citation_score(citations, year)
    retraction_score = 1.0 if retracted is False else NEUTRAL_SCORE
    university_score = 1.0 if university_matches else 0.0

    required_fields = [
        source_quality,
        citations,
        year,
        retracted,
    ]
    missing_count = sum(1 for value in required_fields if value is None)
    missing_score = 1.0 - (missing_count / len(required_fields))

    trust_score = (
        0.36 * source_score
        + 0.315 * citation_score
        + 0.135 * retraction_score
        + 0.09 * missing_score
        + 0.10 * university_score
    )
    return _store_trust_score(file, max(0.0, min(1.0, trust_score)))


def get_trust_score(file: Any) -> float:
    """Return a stored trust score or compute one from the available metadata."""
    trust = _get_value(file, "trust_score")
    return float(trust) if trust is not None else score_trust(file)


# Shown instead of a number when nothing the score is built from is known
UNKNOWN_TRUST_TEXT = (
    "unknown (no metadata found; venue, citations and retraction status unchecked)"
)


def has_trust_metadata(file: Any) -> bool:
    """Whether any trust score input is known.

    The inputs are source quality, citation count, year and retraction status.
    Phase 3: a paper indexed without metadata (parsing.use_doc_details off, or an
    arXiv download) would otherwise score 0.405 from neutral defaults alone, which is
    below LOW_TRUST_THRESHOLD, so every such paper was flagged as low-trust.
    """
    source_quality = _get_value(
        file,
        "source_quality",
        "sourceQuality",
        "journal_quality",
        "journalQuality",
        "quality",
    )
    known = [
        source_quality not in {None, UNKNOWN_SOURCE_QUALITY},
        _get_value(file, "citation_count", "citationCount", "cited_by_count")
        is not None,
        _get_value(
            file,
            "year",
            "publication_year",
            "publicationYear",
            "publication_date",
            "publicationDate",
        )
        is not None,
        _get_value(file, "is_retracted", "retracted", "isRetracted") is not None,
    ]
    return any(known)


def format_trust_score(file: Any) -> str:
    """A paper's trust score for display, e.g. '0.73/1.00', or that it is unknown."""
    if not has_trust_metadata(file):
        return UNKNOWN_TRUST_TEXT
    return f"{get_trust_score(file):.2f}/1.00"


def context_rank_score(context: Any, use_trust_score: bool = False) -> float:
    """Return a context's relevance, optionally weighted by its document trust."""
    relevance_score = context.score
    if not use_trust_score:
        return relevance_score

    return relevance_score * get_trust_score(context.text.doc)


def citation_with_trust(doc: Any) -> str:
    """Phase 2 enhancement 2: a paper's citation plus its trust score.

    Adds the THE 2027 top-100 affiliation when the paper has one, since it is part of
    the score.
    """
    citation = f"{doc.formatted_citation} Trust score: {format_trust_score(doc)}."
    if affiliations := getattr(doc, "top_university_affiliations", None):
        citation += f" THE 2027 top-100 affiliation: {', '.join(affiliations)}."
    return citation


def trust_score_table(docs: Iterable[Any], heading: str) -> str:
    """Phase 2 enhancement 2: a Markdown table of papers ranked by trust score.

    Args:
        docs: The papers, one entry per paper.
        heading: Line shown above the table.

    Returns:
        The heading and table, or '' when there are no papers.
    """

    def title(doc: Any) -> str:
        return getattr(doc, "title", None) or doc.formatted_citation

    # Papers whose trust is unknown are listed after all scored papers
    scored = sorted(
        (
            (doc, get_trust_score(doc) if has_trust_metadata(doc) else None)
            for doc in docs
        ),
        key=lambda item: (
            item[1] is None,
            -(item[1] or 0.0),
            title(item[0]).casefold(),
            item[0].docname,
        ),
    )
    if not scored:
        return ""
    rows = [heading, "", "| Rank | Paper | Trust score |", "| ---: | --- | ---: |"]
    for rank, (doc, score) in enumerate(scored, start=1):
        paper = " ".join(title(doc).split()).replace("|", r"\|")
        shown = "unknown" if score is None else f"{score:.2f}"
        rows.append(f"| {rank} | {paper} | {shown} |")
    return "\n".join(rows)


def select_answer_contexts(
    contexts: Sequence[Any], max_sources: int, use_trust_score: bool = False
) -> list[Any]:
    """Pick the evidence the answer step receives, best first.

    Without trust scoring this is the original behavior: the top max_sources by
    relevance (ties broken by name). With trust scoring, every paper first gets one
    slot (its best piece), and only then may a paper get a second slot.

    Why (Phase 3, answer to the Phase 2 feedback): the trust score is one number per
    paper, so relevance x trust puts all pieces of the most trusted paper ahead of
    equally relevant pieces of other papers. With max_sources = 3, one paper could fill
    two slots and push a needed paper out; a 3-paper comparison then failed, and the
    agent reset and retried until the 500 s timeout.

    Also with trust scoring, evidence from retracted papers is left out (Phase 3): in
    Phase 2 a retracted paper was only ranked last, so the answer could still cite it
    when it was the only relevant source.

    Args:
        contexts: Candidate evidence (relevance cutoff already applied).
        max_sources: How many pieces of evidence the answer step receives.
        use_trust_score: Rank by relevance x trust, leave out retracted papers, and
            give each paper a slot first.

    Returns:
        At most max_sources contexts, ordered by rank.
    """

    def rank(c: Any) -> tuple[float, str]:
        return -context_rank_score(c, use_trust_score), c.text.name

    if not use_trust_score:
        return sorted(contexts, key=rank)[:max_sources]
    ranked = sorted(
        (c for c in contexts if not getattr(c.text.doc, "is_retracted", None)),
        key=rank,
    )
    best_per_paper: list[Any] = []
    others: list[Any] = []
    seen: set[str] = set()
    for c in ranked:
        paper = c.text.doc.dockey
        (others if paper in seen else best_per_paper).append(c)
        seen.add(paper)
    return sorted((best_per_paper + others)[:max_sources], key=rank)


calculate_trust = score_trust
trust_score = score_trust

__all__ = [
    "calculate_trust",
    "citation_with_trust",
    "context_rank_score",
    "format_trust_score",
    "get_trust_score",
    "has_trust_metadata",
    "select_answer_contexts",
    "score_trust",
    "trust_score",
    "trust_score_table",
]
