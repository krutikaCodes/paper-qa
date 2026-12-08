"""Phase 2 enhancement 2: low-trust warning and retraction status.

Trust-score formula tests are in tests/test_phase2_metadata.py. Everything here is
offline: evidence gathering is faked, so there are no API calls.
"""

from datetime import datetime
from typing import Any

import httpx
import pytest
from lmi import SparseEmbeddingModel

from paperqa import Docs, Settings
from paperqa.agents.env import settings_to_tools
from paperqa.agents.tools import EnvironmentState, GatherEvidence, low_trust_summary
from paperqa.clients.exceptions import DOINotFoundError
from paperqa.clients.openalex import (
    get_doc_details_from_openalex,
    parse_openalex_to_doc_details,
    to_openalex_select_fields,
)
from paperqa.trust import (
    LOW_TRUST_THRESHOLD,
    UNKNOWN_TRUST_TEXT,
    format_trust_score,
    has_trust_metadata,
    trust_score_table,
)
from paperqa.types import Context, Doc, DocDetails, PQASession, Text


def _context(name: str, trust: float, retracted: bool = False, score: int = 8) -> Context:
    doc = DocDetails(
        docname=name,
        dockey=name,
        citation=f"{name} citation",
        trust_score=trust,
        is_retracted=retracted,
    )
    doc.docname = name  # Otherwise generated from (missing) authors, year and title
    text = Text(text=f"{name} text", name=f"{name} pages 1-2", doc=doc)
    return Context(context=f"{name} summary", text=text, score=score)


def test_threshold_is_plan_value() -> None:
    assert LOW_TRUST_THRESHOLD == 0.6


def test_warning_counts_low_trust_among_top_sources() -> None:
    contexts = [
        _context("attention", 0.80),
        _context("preprint", 0.38),
        _context("retracted", 0.0, retracted=True),
        _context("dpr", 0.82),
    ]
    summary = low_trust_summary(contexts, max_sources=5)
    assert summary.startswith(
        "Trust check: 2 of your top 4 source(s) are low-trust (trust score below 0.60):"
    )
    assert "preprint (0.38)" in summary
    assert "retracted (0.00, RETRACTED, do not cite)" in summary
    assert "search for better-supported papers" in summary


def test_warning_checks_only_top_distinct_papers() -> None:
    attention = _context("attention", 0.80)
    contexts = [
        attention,
        Context(context="more", text=attention.text, score=7),  # same paper again
        _context("dpr", 0.82),
        _context("preprint", 0.38),  # 3rd distinct paper, outside the top 2
    ]
    summary = low_trust_summary(contexts, max_sources=2)
    assert summary == (
        "Trust check: all top 2 source(s) are trusted (trust score 0.60 or higher)."
    )


def test_warning_without_sources() -> None:
    assert low_trust_summary([], max_sources=5) == "Trust check: no sources yet."


def _gather_tool(
    use_trust: bool, contexts: list[Context], monkeypatch: pytest.MonkeyPatch
) -> GatherEvidence:
    async def fake_aget_evidence(
        self: Docs, query: PQASession, **kwargs: Any  # noqa: ARG001
    ) -> PQASession:
        query.contexts = contexts
        return query

    monkeypatch.setattr(Docs, "aget_evidence", fake_aget_evidence)
    settings = Settings(embedding="sparse", answer={"use_trust_score": use_trust})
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
async def test_gather_evidence_warns_when_on(monkeypatch: pytest.MonkeyPatch) -> None:
    contexts = [
        _context("preprint", 0.38),
        _context("attention", 0.80),
        _context("irrelevant", 0.10, score=0),  # score 0 = not relevant, not checked
    ]
    result = await _gather_tool(True, contexts, monkeypatch).gather_evidence(
        "q", state=_state_with_a_paper()
    )
    assert "Status: Paper Count=1" in result, "Original status line kept"
    assert "Trust check: 1 of your top 2 source(s) are low-trust" in result
    assert "irrelevant" not in result.split("Trust check:")[1]


@pytest.mark.asyncio
async def test_gather_evidence_unchanged_when_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _gather_tool(
        False, [_context("preprint", 0.38)], monkeypatch
    ).gather_evidence("q", state=_state_with_a_paper())
    assert "Trust check" not in result
    assert "Trust score" not in result


@pytest.mark.parametrize("use_trust", [True, False])
def test_gather_evidence_description_only_changes_when_on(use_trust: bool) -> None:
    settings = Settings(embedding="sparse", answer={"use_trust_score": use_trust})
    (gather,) = [
        t for t in settings_to_tools(settings) if t.info.name == "gather_evidence"
    ]
    assert (GatherEvidence.TRUST_DESCRIPTION in gather.info.description) is use_trust


@pytest.mark.parametrize("retracted", [True, False])
def test_openalex_reads_retraction_status(retracted: bool) -> None:
    details = parse_openalex_to_doc_details(
        {"title": "A paper", "publication_year": 2019, "is_retracted": retracted}
    )
    assert details.is_retracted is retracted


def test_openalex_retraction_unknown_when_not_returned() -> None:
    assert parse_openalex_to_doc_details({"title": "A paper"}).is_retracted is None


def test_openalex_selects_retraction_and_all_venues() -> None:
    # The index builder asks for these fields (see test_phase2_metadata.py)
    selected = to_openalex_select_fields(["title", "author", "journal", "year"])
    assert "is_retracted" in selected
    assert "locations" in selected, "All venues, for the venue quality"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_evidence", [True, False])
async def test_trust_note_only_added_with_evidence(with_evidence: bool) -> None:
    # Regression check: with no evidence the note was the whole context, and the
    # out-of-corpus answer described the note instead of just "I cannot answer"
    contexts = [_context("attention", 0.80)] if with_evidence else []
    context_str = await Settings(
        embedding="sparse", answer={"use_trust_score": True}
    ).context_serializer(contexts, question="q", pre_str=None)
    assert ("weigh each source's trust score" in context_str) is with_evidence


def test_trust_table_has_one_row_per_paper() -> None:
    # Regression check: the table listed ReAct twice, once per cited page range
    doc = DocDetails(
        docname="react", dockey="react", citation="c", title="ReAct", trust_score=0.82
    )
    session = PQASession(
        question="q",
        raw_answer="A (pqac-aaaaaaaa) and B (pqac-bbbbbbbb).",
        contexts=[
            Context(
                id=f"pqac-{key * 8}",
                context="evidence",
                text=Text(text="t", name=f"react pages {pages}", doc=doc),
                score=8,
            )
            for key, pages in (("a", "2-3"), ("b", "5-7"))
        ],
    )
    session.populate_formatted_answers_and_bib_from_raw_answer(use_trust_score=True)
    table = session.formatted_answer.split("ranked by trust score", maxsplit=1)[1]
    assert table.count("| ReAct |") == 1
    assert session.references.count("react pages") == 2, "References unchanged"


# Phase 3: papers without metadata have unknown trust, not low trust


def _bare_context(name: str, score: int = 8) -> Context:
    """Evidence from a paper indexed without metadata (use_doc_details off)."""
    doc = Doc(docname=name, dockey=name, citation=f"{name} citation")
    text = Text(text=f"{name} text", name=f"{name} pages 1-2", doc=doc)
    return Context(context=f"{name} summary", text=text, score=score)


def test_trust_metadata_detection() -> None:
    assert not has_trust_metadata(Doc(docname="a", dockey="a", citation="a"))
    bare = DocDetails(docname="b", dockey="b", citation="b")
    assert not has_trust_metadata(bare)
    # -1 is DocDetails' "unknown venue" marker, so it counts as missing
    assert not has_trust_metadata({"source_quality": -1})
    assert has_trust_metadata({"source_quality": 2})
    assert format_trust_score(bare) == UNKNOWN_TRUST_TEXT
    assert has_trust_metadata(DocDetails(docname="c", citation="c", year=2023))
    known = DocDetails(docname="d", citation="d", trust_score=0.73, is_retracted=False)
    assert format_trust_score(known) == "0.73/1.00"


def test_warning_skips_papers_without_metadata() -> None:
    summary = low_trust_summary(
        [_bare_context("react"), _bare_context("bose")], max_sources=5
    )
    assert "low-trust" not in summary
    assert "Trust of 2 source(s) could not be checked" in summary
    assert "retraction status are unknown" in summary


def test_warning_mixes_known_and_unknown_trust() -> None:
    trusted = low_trust_summary(
        [_context("attention", 0.80), _bare_context("react")], max_sources=5
    )
    assert trusted.startswith(
        "Trust check: all top 1 source(s) with known trust are trusted"
    )
    assert "Trust of 1 source(s) could not be checked" in trusted

    low = low_trust_summary(
        [_context("preprint", 0.38), _bare_context("react")], max_sources=5
    )
    assert "1 of your top 2 source(s) are low-trust" in low
    assert "preprint (0.38)" in low
    assert "react (" not in low
    assert "Trust of 1 source(s) could not be checked" in low


def test_trust_table_lists_unknown_last() -> None:
    known = _context("attention", 0.30).text.doc
    unknown = _bare_context("react").text.doc
    table = trust_score_table([unknown, known], "Papers cited, ranked by trust score")
    rows = table.splitlines()[-2:]
    assert rows[0].endswith("| 0.30 |")
    assert rows[1].endswith("| unknown |")


# Phase 3: OpenAlex leaves retracted works out of title searches unless asked


RETRACTED_TITLE = (
    "Exploring the MIT Mathematics and EECS Curriculum Using Large Language Models"
)
RETRACTED_WORK = {
    "title": RETRACTED_TITLE,
    "doi": "https://doi.org/10.48550/arxiv.2306.08997",
    "is_retracted": True,
    "cited_by_count": 50,
    "publication_year": 2023,
}


async def _openalex_title_lookup(
    plain_results: list[dict[str, Any]], retracted_results: list[dict[str, Any]]
) -> tuple[DocDetails | None, list[str]]:
    """Look up RETRACTED_TITLE against a fake OpenAlex; returns details and filters."""
    filters: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query_filter = request.url.params["filter"]
        filters.append(query_filter)
        results = (
            retracted_results
            if query_filter.startswith("is_retracted:true,")
            else plain_results
        )
        return httpx.Response(200, json={"results": results})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        details = await get_doc_details_from_openalex(client, title=RETRACTED_TITLE)
    return details, filters


@pytest.mark.asyncio
async def test_openalex_title_lookup_finds_hidden_retracted_work() -> None:
    details, filters = await _openalex_title_lookup([], [RETRACTED_WORK])
    assert filters == [
        f"title.search:{RETRACTED_TITLE}",
        f"is_retracted:true,title.search:{RETRACTED_TITLE}",
    ]
    assert details is not None
    assert details.is_retracted is True
    assert details.doi == "10.48550/arxiv.2306.08997"


@pytest.mark.asyncio
async def test_openalex_title_lookup_retries_when_top_result_is_another_paper() -> None:
    other = RETRACTED_WORK | {"title": "Large Language Models: A Survey"}
    details, filters = await _openalex_title_lookup([other], [RETRACTED_WORK])
    assert len(filters) == 2
    assert details is not None
    assert details.title == RETRACTED_TITLE


@pytest.mark.asyncio
async def test_openalex_title_lookup_needs_one_request_when_found() -> None:
    work = RETRACTED_WORK | {"is_retracted": False}
    details, filters = await _openalex_title_lookup([work], [])
    assert filters == [f"title.search:{RETRACTED_TITLE}"]
    assert details is not None
    assert details.is_retracted is False


@pytest.mark.asyncio
async def test_openalex_title_lookup_not_found_anywhere() -> None:
    with pytest.raises(DOINotFoundError):
        await _openalex_title_lookup([], [])


# Phase 3: trust scores that separate established papers


def test_citation_score_separates_well_cited_papers() -> None:
    from paperqa.trust import CITATIONS_PER_YEAR_FOR_FULL_SCORE, _citation_score

    year = datetime.now().year - 2  # 2 years old
    assert CITATIONS_PER_YEAR_FOR_FULL_SCORE == 200
    scores = [_citation_score(per_year * 2, year) for per_year in (1, 20, 100, 200)]
    assert scores == sorted(scores)
    assert len(set(scores)) == 4  # 20 per year no longer gives the full score
    assert scores[-1] == 1.0
    assert _citation_score(0, year) == 0.0


@pytest.mark.parametrize(
    "venue",
    [
        "international conference on learning representations",
        # OpenAlex names of the main ACL, EMNLP and NAACL tracks
        "proceedings of the conference - association for computational linguistics."
        " meeting",
        "association for computational linguistics",
        "conference on empirical methods in natural language processing (emnlp)",
        "conference of the north american chapter of the association for"
        " computational linguistics: human language technologies (naacl-hlt)",
        "north american chapter of the association for computational linguistics",
    ],
)
def test_top_ml_and_nlp_venues_rated_like_neurips(venue: str) -> None:
    from paperqa.clients.journal_quality import JournalQualityPostProcessor

    processor = JournalQualityPostProcessor()
    processor.load_data()
    assert processor.data is not None
    neurips = processor.data["advances in neural information processing systems"]
    assert processor.data[venue] == neurips == 3


PREPRINT_WORK = {
    "title": "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks",
    "doi": "https://doi.org/10.48550/arxiv.2005.11401",
    "cited_by_count": 10290,
    "publication_year": 2020,
    "is_retracted": False,
    "primary_location": {"source": {"display_name": "arXiv", "type": "repository"}},
    "locations": [],
}
PUBLISHED_WORK = {
    "title": "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks",
    "cited_by_count": 21787,
    "primary_location": {
        "source": {
            "display_name": "Neural Information Processing Systems",
            "type": "conference",
            "is_core": True,
        }
    },
    "locations": [],
}


async def _doi_lookup(
    work: dict[str, Any], published: list[dict[str, Any]], fields=("journal",)
) -> tuple[DocDetails | None, list[str]]:
    """Look up the arXiv DOI against a fake OpenAlex; returns details and filters."""
    filters: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "filter" not in request.url.params:  # the DOI lookup
            return httpx.Response(200, json=work)
        filters.append(request.url.params["filter"])
        return httpx.Response(200, json={"results": published})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        details = await get_doc_details_from_openalex(
            client, doi="10.48550/arxiv.2005.11401", fields=fields
        )
    return details, filters


@pytest.mark.asyncio
async def test_preprint_gets_venue_of_published_version() -> None:
    details, filters = await _doi_lookup(PREPRINT_WORK, [PUBLISHED_WORK])

    assert filters == [
        f"title.search:{PREPRINT_WORK['title']},"
        "primary_location.source.type:conference|journal"
    ]
    assert details is not None
    assert details.source_quality == 3
    assert details.journal == "Neural Information Processing Systems"
    assert details.citation_count == 21787  # the higher count, not the sum
    assert details.doi == "10.48550/arxiv.2005.11401"  # still the work looked up


@pytest.mark.asyncio
async def test_preprint_without_published_version_is_unchanged() -> None:
    other = PUBLISHED_WORK | {"title": "A different paper about retrieval"}
    details, filters = await _doi_lookup(PREPRINT_WORK, [other])

    assert len(filters) == 1
    assert details is not None
    assert details.source_quality in {None, DocDetails.UNDEFINED_JOURNAL_QUALITY}
    assert details.citation_count == 10290


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("work", "fields"),
    [
        (PREPRINT_WORK | {"primary_location": PUBLISHED_WORK["primary_location"]},
         ("journal",)),  # already has a rated venue
        ({k: v for k, v in PREPRINT_WORK.items() if k not in {"primary_location", "locations"}},
         ("citation_count",)),  # venue not requested
    ],
)
async def test_no_published_version_lookup_when_not_needed(work, fields) -> None:
    _, filters = await _doi_lookup(work, [PUBLISHED_WORK], fields=fields)
    assert filters == []


def test_storing_trust_does_not_revalidate_doc_details(monkeypatch) -> None:
    """Phase 3 fix: saving the trust score must not rebuild the BibTeX citation.

    DocDetails re-runs its validators on every assignment; rebuilding the citation
    through pybtex took about 1.2 s each time, about 13 s per gather_evidence call.
    """
    from paperqa import types
    from paperqa.trust import score_trust
    from paperqa.types import DocDetails

    doc = DocDetails(
        docname="react", dockey="react", citation="ReAct citation",
        title="ReAct", authors=["Shunyu Yao"], year=2023, citation_count=500,
        source_quality=2, is_retracted=False, institutions=["Princeton University"],
    )
    rebuilt: list[object] = []
    monkeypatch.setattr(types, "format_bibtex", lambda *a, **k: rebuilt.append(a) or "x")

    score = score_trust(doc)

    assert not rebuilt
    assert doc.trust_score == score
    assert doc.top_university_affiliations == ["Princeton University"]
    assert doc.model_dump()["trust_score"] == score
