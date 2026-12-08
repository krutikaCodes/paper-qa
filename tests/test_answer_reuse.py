"""Phase 3 new feature N1: the agent reuses evidence from its saved past answers.

Everything here is offline: the answers index and the paper index are stand-ins, and
the sparse embedding model is computed locally, so there are no API calls.
"""

from typing import Any

import pytest
from lmi import SparseEmbeddingModel

from paperqa import Docs, Settings
from paperqa.agents import answer_reuse
from paperqa.agents.answer_reuse import (
    build_contexts,
    find_past_answer,
    load_evidence,
    mentions_all_names,
    named_terms,
    reusable_evidence,
)
from paperqa.agents.env import settings_to_tools
from paperqa.agents.models import AgentStatus, AnswerResponse
from paperqa.agents.tools import EnvironmentState, SearchPastAnswers
from paperqa.types import Context, DocDetails, PQASession, Text

INDEXED = {"react.pdf", "toolformer.pdf", "paperqa2.pdf"}


_DOCS: dict[str, DocDetails] = {}


def _context(paper: str, score: int = 8, pages: str = "1-2") -> Context:
    if paper not in _DOCS:  # One record per paper, as in a real saved answer
        _DOCS[paper] = DocDetails(
            docname=paper, dockey=paper, citation=f"{paper} citation",
            file_location=f"{paper}.pdf",
        )
    doc = _DOCS[paper]
    text = Text(text=f"{paper} text", name=f"{paper} pages {pages}", doc=doc)
    return Context(context=f"{paper} {pages} summary", text=text, score=score)


def _saved(
    question: str,
    papers: tuple[str, ...] = ("toolformer",),
    status: AgentStatus = AgentStatus.SUCCESS,
    answer: str = "Toolformer teaches itself to call APIs (toolformer pages 1-2).",
) -> AnswerResponse:
    # Two strong pieces of evidence per paper (pages 1-2 and 3-4)
    contexts = [_context(p, pages=pages) for p in papers for pages in ("1-2", "3-4")]
    session = PQASession(question=question, answer=answer, contexts=contexts)
    return AnswerResponse(session=session, status=status)


class FakeAnswersIndex:
    """Stand-in for the answers SearchIndex: returns saved answers as JSON dicts."""

    def __init__(self, saved: list[AnswerResponse]) -> None:
        self.saved = saved

    async def query(self, query: str, top_n: int = 10, **kwargs: Any) -> list[dict]:  # noqa: ARG002
        # The real index stores answers as JSON (SearchDocumentStorage.JSON_MODEL_DUMP)
        return [s.model_dump(mode="json") for s in self.saved][:top_n]

    @property
    async def count(self) -> int:
        return len(self.saved)


# --- Named terms --------------------------------------------------------------


def test_named_terms() -> None:
    assert named_terms("How does Toolformer use APIs?") == {"toolformer", "apis"}
    assert named_terms("What is PaperQA2?") == {"paperqa2"}
    assert named_terms("Compare BERT and ReAct.") == {"bert", "react"}
    assert named_terms("what do language models do?") == set()


def test_near_miss_is_rejected_by_names() -> None:
    assert mentions_all_names("What is the PaperQA2 system?", "What is PaperQA2?")
    assert not mentions_all_names("Compare ReAct and PaperQA2.", "Compare ReAct and Toolformer.")


# --- Which saved answers may be reused -----------------------------------------


def test_successful_answer_with_indexed_papers_is_reusable() -> None:
    contexts = reusable_evidence(_saved("q").model_dump(mode="json"), INDEXED)
    assert contexts is not None
    assert len(contexts) == 2


@pytest.mark.parametrize("scores", [[9], [7, 3, 2], [6, 6, 6]])
def test_weak_evidence_is_not_reused(scores: list[int]) -> None:
    """Fewer than 2 pieces scoring 7+ (e.g. the speculative out-of-corpus answer)."""
    saved = _saved("q")
    saved.session.contexts = [
        _context("toolformer", score=s, pages=str(i)) for i, s in enumerate(scores)
    ]
    assert reusable_evidence(saved.model_dump(mode="json"), INDEXED) is None


def test_only_strong_pieces_are_reused() -> None:
    saved = _saved("q")
    saved.session.contexts.append(_context("react", score=4))
    contexts = reusable_evidence(saved.model_dump(mode="json"), INDEXED)
    assert contexts is not None
    assert {c["text"]["doc"]["file_location"] for c in contexts} == {"toolformer.pdf"}


@pytest.mark.parametrize(
    "saved",
    [
        _saved("q", status=AgentStatus.TRUNCATED),
        _saved("q", answer="I cannot answer this question."),
        _saved("q", papers=("planted-paper",)),  # paper not in the current collection
        _saved("q", papers=()),  # no evidence
    ],
)
def test_unusable_answers(saved: AnswerResponse) -> None:
    assert reusable_evidence(saved.model_dump(mode="json"), INDEXED) is None


def test_irrelevant_evidence_is_not_reused() -> None:
    saved = _saved("q", papers=("toolformer", "react"))
    for context in saved.session.contexts[2:]:  # Both react pieces
        context.score = 0
    contexts = reusable_evidence(saved.model_dump(mode="json"), INDEXED)
    assert contexts is not None
    assert [c["text"]["doc"]["file_location"] for c in contexts] == ["toolformer.pdf"] * 2


# --- Finding the best past answer -----------------------------------------------


@pytest.mark.asyncio
async def test_paraphrase_is_reused() -> None:
    index = FakeAnswersIndex([_saved("How does Toolformer teach a language model to use APIs?")])
    match = await find_past_answer(
        "How does Toolformer train language models to call APIs?",
        index, INDEXED, SparseEmbeddingModel(), min_similarity=0.6,
    )
    assert match is not None
    assert match.reusable, match.reason
    assert match.similarity >= 0.6


@pytest.mark.asyncio
async def test_different_question_is_not_reused() -> None:
    index = FakeAnswersIndex([_saved("How does Toolformer teach a language model to use APIs?")])
    match = await find_past_answer(
        "How does ReAct combine reasoning and acting?",
        index, INDEXED, SparseEmbeddingModel(), min_similarity=0.6,
    )
    assert match is not None
    assert not match.reusable
    assert "below" in match.reason


@pytest.mark.asyncio
async def test_reusable_match_beats_more_similar_failed_one() -> None:
    question = "How does Toolformer train language models to call APIs?"
    index = FakeAnswersIndex([
        _saved(question, status=AgentStatus.TRUNCATED),  # identical, but failed
        _saved("How does Toolformer teach a language model to use APIs?"),
    ])
    match = await find_past_answer(question, index, INDEXED, SparseEmbeddingModel(), 0.6)
    assert match is not None
    assert match.reusable
    assert match.question.startswith("How does Toolformer teach")


@pytest.mark.asyncio
async def test_no_saved_answers() -> None:
    match = await find_past_answer(
        "q", FakeAnswersIndex([]), INDEXED, SparseEmbeddingModel(), 0.6
    )
    assert match is None


def test_build_contexts_shares_one_record_per_paper() -> None:
    saved = _saved("q", papers=("toolformer", "react"))
    raw = saved.model_dump(mode="json")["session"]["contexts"]
    contexts = build_contexts(raw)
    assert len(contexts) == 4
    assert contexts[0].text.doc is contexts[1].text.doc  # Both toolformer pieces
    assert contexts[0].text.doc is not contexts[2].text.doc


def test_load_evidence_skips_duplicates() -> None:
    existing = [_context("react")]
    reused = [existing[0], _context("toolformer")]
    assert load_evidence(existing, reused) == 1
    assert len(existing) == 2


# --- The tool -------------------------------------------------------------------------


def _tool(monkeypatch: pytest.MonkeyPatch, saved: list[AnswerResponse]) -> SearchPastAnswers:
    async def fake_find(self: SearchPastAnswers, question: str) -> Any:
        return await find_past_answer(
            question, FakeAnswersIndex(saved), INDEXED, self.embedding_model,
            self.settings.agent.past_answer_min_similarity,
        )

    monkeypatch.setattr(SearchPastAnswers, "_find", fake_find)
    settings = Settings(embedding="sparse", agent={"reuse_past_answers": True})
    return SearchPastAnswers(settings=settings, embedding_model=SparseEmbeddingModel())


def _state(question: str) -> EnvironmentState:
    return EnvironmentState(docs=Docs(), session=PQASession(question=question))


@pytest.mark.asyncio
async def test_tool_loads_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch, [_saved("How does Toolformer teach a language model to use APIs?")])
    state = _state("How does Toolformer train language models to call APIs?")
    result = await tool.search_past_answers(state)
    assert result.startswith("Reused evidence from a past answer: 2 piece(s)")
    assert "Status: Paper Count=0 | Relevant Papers=1 | Current Evidence=2" in result
    assert len(state.session.contexts) == 2
    assert not state.docs.docs, "Papers are not added: paper_search must add full texts"


@pytest.mark.asyncio
async def test_tool_explains_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch, [_saved("How does Toolformer teach a language model to use APIs?")])
    state = _state("How does ReAct combine reasoning and acting?")
    result = await tool.search_past_answers(state)
    assert "not reused because similarity" in result
    assert not state.session.contexts


@pytest.mark.asyncio
async def test_tool_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _tool(monkeypatch, [])
    state = _state("q")
    assert "No past answers match" in await tool.search_past_answers(state)
    assert "already searched" in await tool.search_past_answers(state)


@pytest.mark.asyncio
async def test_tool_survives_broken_index(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(self: SearchPastAnswers, question: str) -> Any:  # noqa: ARG001
        raise OSError("index missing")

    monkeypatch.setattr(SearchPastAnswers, "_find", broken)
    tool = SearchPastAnswers(
        settings=Settings(embedding="sparse"), embedding_model=SparseEmbeddingModel()
    )
    result = await tool.search_past_answers(_state("q"))
    assert result.startswith("Past answers could not be searched")


@pytest.mark.parametrize("on", [True, False])
def test_tool_only_offered_when_on(on: bool) -> None:
    settings = Settings(embedding="sparse", agent={"reuse_past_answers": on})
    names = [t.info.name for t in settings_to_tools(settings)]
    assert ("search_past_answers" in names) is on
    assert names[-1] == "complete"


def test_module_documents_the_rules() -> None:
    assert "every paper it used is still in the current paper index" in (
        answer_reuse.__doc__ or ""
    )


@pytest.mark.parametrize("name", ["answers", "custom_answers"])
@pytest.mark.asyncio
async def test_cli_search_reads_answers_index_with_any_name(tmp_path: Any, name: str) -> None:
    """`pqa -i <name> search` reads an answers index saved under agent.answers_index_name."""
    from paperqa.agents import search_query
    from paperqa.agents.search import SearchDocumentStorage, SearchIndex

    saved = _saved("How does Toolformer call APIs?")
    index = SearchIndex(
        fields=[*SearchIndex.REQUIRED_FIELDS, "question"],
        index_name=name,
        index_directory=tmp_path,
        storage=SearchDocumentStorage.JSON_MODEL_DUMP,
    )
    await index.add_document(
        {
            "file_location": str(saved.session.id),
            "body": saved.session.answer,
            "question": saved.session.question,
        },
        document=saved,
    )
    await index.save_index()

    settings = Settings()
    settings.agent.index.index_directory = tmp_path
    settings.agent.answers_index_name = name
    results = await search_query("Toolformer", name, settings)
    assert len(results) == 1
    assert isinstance(results[0][0], AnswerResponse)
    assert results[0][0].session.question == "How does Toolformer call APIs?"
