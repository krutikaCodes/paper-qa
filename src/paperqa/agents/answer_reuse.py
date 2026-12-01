"""Phase 3 new feature N1: the agent reuses evidence from its saved past answers.

PaperQA2 saves every answer (with the evidence it used) in the "answers" search index,
but before N1 only a person could search it (pqa -i answers search ...). N1 lets the
agent look there first: when a past question is close enough to the current one, the
past answer's evidence is loaded into the current session, so the agent can generate
an answer without searching papers and gathering evidence again (the slow and costly
steps: each gather_evidence round makes several LLM calls).

Evidence is reused, not the old answer text: the new answer is still written by
gen_answer for the new question, with valid citations. If the reused evidence does not
cover the question, gen_answer says so and the agent searches papers as usual.

A past answer is reused only if all of these hold:
- it succeeded (status success, not "I cannot answer");
- it rests on strong evidence: at least MIN_STRONG_EVIDENCE pieces with relevance
  MIN_EVIDENCE_SCORE/10 or more (only those pieces are reused). In the Phase 3 runs the
  original agent once gave a speculative "successful" answer to an out-of-corpus
  question from one piece scoring 7 (others 3 and 2); real answers mostly use several
  pieces scoring 9-10;
- every paper it used is still in the current paper index (same file name);
- its question is similar to the current one (cosine similarity of the two questions'
  embeddings at least min_similarity), and
- every named term of the current question (e.g. "Toolformer", "PaperQA2", "BERT")
  also appears in the past question. Lexical embeddings score "Compare ReAct and
  Toolformer" and "Compare ReAct and PaperQA2" as similar (0.72); this check
  rejects such near misses.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import numpy as np

from paperqa.agents.models import AgentStatus
from paperqa.prompts import CANNOT_ANSWER_PHRASE
from paperqa.types import Context

if TYPE_CHECKING:
    from lmi import EmbeddingModel

    from paperqa.agents.search import SearchIndex

logger = logging.getLogger(__name__)

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*")
# Evidence strength needed for reuse (see the module docstring)
MIN_EVIDENCE_SCORE = 7
MIN_STRONG_EVIDENCE = 2


def named_terms(question: str) -> set[str]:
    """Words in a question that look like names, lowercased.

    A word counts as a name if it contains a digit (PaperQA2), has a capital letter
    after its first letter (PaperQA, BERT), or is capitalized and not the first word
    (Toolformer in "How does Toolformer ...").
    """
    names = set()
    for position, word in enumerate(_WORD.findall(question)):
        if (
            any(ch.isdigit() for ch in word)
            or any(ch.isupper() for ch in word[1:])
            or (position > 0 and word[0].isupper())
        ):
            names.add(word.lower())
    return names


def mentions_all_names(question: str, past_question: str) -> bool:
    """True if every named term of question also appears in past_question."""
    past_words = {w.lower() for w in _WORD.findall(past_question)}
    return named_terms(question) <= past_words


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    va, vb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    norm = float(np.linalg.norm(va) * np.linalg.norm(vb))
    return float(va @ vb) / norm if norm else 0.0


def reusable_evidence(
    saved: dict[str, Any], indexed_files: Collection[str]
) -> list[dict[str, Any]] | None:
    """The relevant evidence of a saved answer, or None if it must not be reused.

    Works on the saved JSON, without building PaperQA objects: building a paper's
    record re-runs its citation formatting (about 0.5 s per paper), so only the
    answer that is finally reused is built (see build_contexts).

    Args:
        saved: A saved answer from the answers index (AnswerResponse as JSON).
        indexed_files: File names in the current paper index.

    Returns:
        The strong evidence (JSON, relevance MIN_EVIDENCE_SCORE or more), or None if
            the answer failed, has too little strong evidence, or used a paper that is
            not in the current index.
    """
    session = saved.get("session") or saved.get("answer") or {}
    if saved.get("status") != AgentStatus.SUCCESS.value or CANNOT_ANSWER_PHRASE in (
        session.get("answer") or ""
    ):
        return None
    contexts = [
        c
        for c in session.get("contexts") or []
        if (c.get("score") or 0) >= MIN_EVIDENCE_SCORE
    ]
    papers = {c["text"]["doc"].get("file_location") for c in contexts}
    if len(contexts) < MIN_STRONG_EVIDENCE or not papers <= set(indexed_files):
        return None  # None in papers (unknown file) also fails this check
    return contexts


def build_contexts(raw_contexts: list[dict[str, Any]]) -> list[Context]:
    """Build Context objects from saved JSON, building each paper's record once."""
    docs: dict[str, Any] = {}
    contexts = []
    for raw in raw_contexts:
        raw_doc = raw["text"]["doc"]
        key = raw_doc.get("dockey") or raw_doc.get("docname")
        if key in docs:
            raw = {**raw, "text": {**raw["text"], "doc": docs[key]}}
        context = Context.model_validate(raw)
        docs.setdefault(key, context.text.doc)
        contexts.append(context)
    return contexts


@dataclass
class PastAnswerMatch:
    """The closest saved answer found for a question."""

    question: str
    similarity: float
    reusable: bool
    reason: str
    answer: str = ""
    contexts: list[Context] | None = None


def _reject_reason(
    similarity: float, min_similarity: float, names_ok: bool, usable: bool
) -> str:
    if similarity < min_similarity:
        return f"similarity {similarity:.2f} is below {min_similarity:.2f}"
    if not names_ok:
        return "it does not mention every name in the current question"
    if not usable:
        return (
            "it failed, has too little strong evidence, or used papers that are not"
            " in the current collection"
        )
    return ""


async def find_past_answer(
    question: str,
    answers_index: SearchIndex,
    indexed_files: Collection[str],
    embedding_model: EmbeddingModel,
    min_similarity: float,
    top_n: int = 5,
) -> PastAnswerMatch | None:
    """Find the closest saved answer to question, and whether it can be reused.

    Args:
        question: The current question.
        answers_index: The index of saved answers.
        indexed_files: File names in the current paper index.
        embedding_model: Used to compare the questions.
        min_similarity: Lowest question similarity (0-1) for reuse.
        top_n: How many saved answers (by keyword match) to compare.

    Returns:
        The best reusable match (with its evidence) if there is one, else the
            closest rejected match (with the reason), or None if no saved answer
            matches any keyword.
    """
    found: list[dict[str, Any]] = await answers_index.query(question, top_n=top_n)
    if not found:
        return None
    sessions = [s.get("session") or s.get("answer") or {} for s in found]
    past_questions = [str(s.get("question", "")) for s in sessions]
    embeddings = await embedding_model.embed_documents([question, *past_questions])
    best: tuple[PastAnswerMatch, list[dict[str, Any]] | None] | None = None
    for saved, session, past_question, embedding in zip(
        found, sessions, past_questions, embeddings[1:], strict=True
    ):
        similarity = cosine_similarity(embeddings[0], embedding)
        evidence = reusable_evidence(saved, indexed_files)
        reason = _reject_reason(
            similarity,
            min_similarity,
            mentions_all_names(question, past_question),
            evidence is not None,
        )
        match = PastAnswerMatch(
            question=past_question,
            similarity=similarity,
            reusable=not reason,
            reason=reason,
            answer=str(session.get("answer") or ""),
        )
        # Reusable first, then the most similar
        if best is None or (match.reusable, similarity) > (
            best[0].reusable,
            best[0].similarity,
        ):
            best = match, evidence
    match, evidence = cast("tuple[PastAnswerMatch, Any]", best)  # found is not empty
    if match.reusable and evidence:
        match.contexts = build_contexts(evidence)
    return match


def load_evidence(session_contexts: list[Context], reused: list[Context]) -> int:
    """Add reused evidence to the session's evidence, skipping duplicates.

    Returns:
        How many pieces of evidence were added.
    """
    known = {c.id for c in session_contexts}
    new = [c for c in reused if c.id not in known]
    session_contexts.extend(new)
    return len(new)
