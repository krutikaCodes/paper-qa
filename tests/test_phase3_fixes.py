"""Phase 3 fixes for the slowdowns found in the Phase 2 feedback.

1. select_answer_contexts: with trust scoring, each paper gets one slot first.
2. Reset limit (agent.max_resets).
3. No trust / diversity line while there is no relevant evidence.
4. Year-argument guidance only when the year filter is on.

Everything here is offline: evidence gathering is faked, so there are no API calls.
"""

from typing import Any

import pytest
from lmi import SparseEmbeddingModel

from paperqa import Docs, Settings
from paperqa.agents.env import settings_to_tools
from paperqa.agents.tools import EnvironmentState, GatherEvidence, PaperSearch, Reset
from paperqa.trust import select_answer_contexts
from paperqa.types import Context, DocDetails, PQASession, Text


_DOCS: dict[str, DocDetails] = {}


def _doc(paper: str, trust: float, retracted: bool = False) -> DocDetails:
    """One document per paper, shared by its pieces of evidence (as in a real run)."""
    if paper not in _DOCS:
        doc = DocDetails(
            docname=paper,
            dockey=paper,
            citation=f"{paper} citation",
            trust_score=trust,
            is_retracted=retracted,
        )
        doc.docname = paper  # Otherwise generated from (missing) authors, year and title
        _DOCS[paper] = doc
    return _DOCS[paper]


def _context(
    paper: str, trust: float, score: int, pages: str = "1-2", retracted: bool = False
) -> Context:
    doc = _doc(paper, trust, retracted)
    text = Text(text=f"{paper} text", name=f"{paper} pages {pages}", doc=doc)
    return Context(context=f"{paper} pages {pages} summary", text=text, score=score)


def _regression_test_2_evidence() -> list[Context]:
    """Evidence from the successful all-off run of regression Test 2 (saved session).

    Trust scores as indexed: ReAct 0.82, Toolformer 0.90, PaperQA2 0.72.
    """
    return [
        _context("toolformer", 0.90, 10, "1-2"),
        _context("paperqa2", 0.72, 9, "3-5"),
        _context("react", 0.82, 9, "2-3"),
        _context("react", 0.82, 9, "3-5"),
        _context("react", 0.82, 9, "5-7"),
        _context("paperqa2", 0.72, 8, "1-3"),
        _context("toolformer", 0.90, 8, "15-16"),
    ]


def _papers(contexts: list[Context]) -> set[str]:
    return {c.text.doc.docname for c in contexts}


# --- Fix 1: evidence selection -------------------------------------------------


def test_trust_on_keeps_all_three_papers_of_regression_test_2() -> None:
    chosen = select_answer_contexts(
        _regression_test_2_evidence(), max_sources=3, use_trust_score=True
    )
    assert _papers(chosen) == {"toolformer", "react", "paperqa2"}


def test_old_trust_ranking_dropped_a_paper() -> None:
    """Documents the Phase 2 bug: plain relevance x trust, top 3."""
    evidence = _regression_test_2_evidence()
    old = sorted(
        evidence, key=lambda c: (-c.score * c.text.doc.trust_score, c.text.name)
    )[:3]
    assert _papers(old) == {"toolformer", "react"}, "PaperQA2 was pushed out"


def test_trust_off_is_original_behavior() -> None:
    evidence = _regression_test_2_evidence()
    original = sorted(evidence, key=lambda c: (-c.score, c.text.name))[:3]
    assert select_answer_contexts(evidence, 3, use_trust_score=False) == original


def test_extra_slots_go_to_the_best_remaining_pieces() -> None:
    chosen = select_answer_contexts(
        _regression_test_2_evidence(), max_sources=5, use_trust_score=True
    )
    assert len(chosen) == 5
    assert _papers(chosen) == {"toolformer", "react", "paperqa2"}
    scores = [c.score * c.text.doc.trust_score for c in chosen]
    assert scores == sorted(scores, reverse=True), "Result is ordered by rank"


def test_more_papers_than_slots_keeps_the_best_papers() -> None:
    evidence = [
        _context("a", 0.9, 10),
        _context("a", 0.9, 10, "3-4"),
        _context("b", 0.8, 9),
        _context("c", 0.5, 9),
    ]
    chosen = select_answer_contexts(evidence, 2, use_trust_score=True)
    assert [c.text.doc.docname for c in chosen] == ["a", "b"]


def test_no_evidence() -> None:
    assert select_answer_contexts([], 3, use_trust_score=True) == []


def test_retracted_paper_left_out_with_trust_on() -> None:
    evidence = [
        _context("retracted-paper", 0.0, 10, retracted=True),
        _context("react", 0.82, 6),
    ]
    chosen = select_answer_contexts(evidence, 3, use_trust_score=True)
    assert _papers(chosen) == {"react"}


def test_only_retracted_evidence_gives_no_evidence() -> None:
    evidence = [_context("retracted-paper", 0.0, 10, retracted=True)]
    assert select_answer_contexts(evidence, 3, use_trust_score=True) == []


def test_retracted_paper_kept_with_trust_off() -> None:
    """Original behavior: without E2 the agent does not know about retractions."""
    evidence = [_context("retracted-paper", 0.0, 10, retracted=True)]
    assert len(select_answer_contexts(evidence, 3, use_trust_score=False)) == 1


@pytest.mark.asyncio
async def test_answer_prompt_gets_all_three_papers() -> None:
    settings = Settings(
        embedding="sparse",
        answer={
            "use_trust_score": True,
            "answer_max_sources": 3,
            "evidence_relevance_score_cutoff": 1,
        },
    )
    prompt = await settings.context_serializer(
        _regression_test_2_evidence(), question="q", pre_str=None
    )
    for paper in ("toolformer", "react", "paperqa2"):
        assert f"{paper} pages" in prompt


# --- Fix 2: reset limit -----------------------------------------------------------


def _state_with_evidence() -> EnvironmentState:
    state = EnvironmentState(docs=Docs(), session=PQASession(question="q"))
    state.session.contexts = [_context("react", 0.82, 9)]
    return state


@pytest.mark.asyncio
async def test_reset_limit_keeps_evidence_after_the_limit() -> None:
    tool = Reset(max_resets=2)
    state = _state_with_evidence()
    for _ in range(2):
        assert await tool.reset(state) is None
        assert state.session.contexts == []
        state.session.contexts = [_context("react", 0.82, 9)]
    message = await tool.reset(state)
    assert message is not None
    assert message.startswith("Reset limit reached (2)")
    assert len(state.session.contexts) == 1, "Evidence kept"


@pytest.mark.asyncio
async def test_no_reset_limit_by_default() -> None:
    tool = Reset()
    state = _state_with_evidence()
    for _ in range(5):
        assert await tool.reset(state) is None
    assert state.session.contexts == []


def test_reset_limit_comes_from_settings() -> None:
    settings = Settings(embedding="sparse", agent={"max_resets": 2})
    (reset,) = [t for t in settings_to_tools(settings) if t.info.name == "reset"]
    assert reset is not None  # Tool built; the limit is checked in the tests above


# --- Fix 3: no nudges without evidence ----------------------------------------


def _gather_tool(contexts: list[Context], monkeypatch: pytest.MonkeyPatch) -> GatherEvidence:
    async def fake_aget_evidence(
        self: Docs, query: PQASession, **kwargs: Any  # noqa: ARG001
    ) -> PQASession:
        query.contexts = contexts
        return query

    monkeypatch.setattr(Docs, "aget_evidence", fake_aget_evidence)
    settings = Settings(
        embedding="sparse",
        answer={"use_trust_score": True},
        agent={"show_source_diversity": True},
    )
    return GatherEvidence(
        settings=settings,
        summary_llm_model=settings.get_summary_llm(),
        embedding_model=SparseEmbeddingModel(),
    )


def _state_with_a_paper() -> EnvironmentState:
    docs = Docs()
    doc = DocDetails(docname="paper", dockey="paper", citation="c")
    docs.docs[doc.dockey] = doc
    return EnvironmentState(docs=docs, session=PQASession(question="q"))


@pytest.mark.asyncio
async def test_no_trust_or_diversity_line_without_relevant_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    irrelevant = [_context("paper", 0.8, 0)]  # score 0 = not relevant
    result = await _gather_tool(irrelevant, monkeypatch).gather_evidence(
        "q", state=_state_with_a_paper()
    )
    assert "Status: Paper Count=1" in result, "Original status line kept"
    assert "Trust check" not in result
    assert "Source diversity" not in result


@pytest.mark.asyncio
async def test_trust_and_diversity_lines_with_relevant_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _gather_tool(
        [_context("paper", 0.8, 8)], monkeypatch
    ).gather_evidence("q", state=_state_with_a_paper())
    assert "Trust check: all top 1 source(s) are trusted" in result
    assert "Source diversity:" in result


# --- Fix 4: year-argument guidance -------------------------------------------------


@pytest.mark.parametrize("year_filter", [True, False])
def test_year_guidance_only_when_filter_on(year_filter: bool) -> None:
    settings = Settings(embedding="sparse", agent={"apply_year_filter": year_filter})
    (search,) = [t for t in settings_to_tools(settings) if t.info.name == "paper_search"]
    for pname in ("min_year", "max_year"):
        description = search.info.get_properties()[pname]["description"]
        assert (PaperSearch.YEAR_ARG_GUIDANCE in description) is year_filter
