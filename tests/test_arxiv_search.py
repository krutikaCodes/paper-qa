import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from paperqa.agents.arxiv_search import (
    SearchArxiv,
    parse_arxiv_feed,
    search_arxiv,
)
from paperqa.settings import Settings
from paperqa.agents.tools import AVAILABLE_TOOL_NAME_TO_CLASS
from paperqa.agents.env import settings_to_tools


ARXIV_FEED = b"""\
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>12</opensearch:totalResults>
  <entry>
    <id>http://arxiv.org/abs/2401.12345v1</id>
    <title>  Related   Article  </title>
    <summary> This is a useful abstract. </summary>
    <published>2024-01-15T00:00:00Z</published>
    <author><name>Ada Lovelace</name></author>
    <author><name>Grace Hopper</name></author>
    <link rel="alternate" href="http://arxiv.org/abs/2401.12345v1"/>
  </entry>
</feed>
"""


@pytest.fixture(autouse=True)
def _no_arxiv_wait(monkeypatch):
    """Tests do not wait 3 s between fake arXiv requests (see test_arxiv_rate_limit)."""
    import paperqa.agents.tools as tools

    monkeypatch.setattr(tools, "ARXIV_REQUEST_INTERVAL_S", 0.0)
    monkeypatch.setattr(tools, "_next_arxiv_request_at", 0.0)


def test_parse_arxiv_feed() -> None:
    total, articles = parse_arxiv_feed(ARXIV_FEED)

    assert total == 12
    assert len(articles) == 1
    assert articles[0]["arxiv_id"] == "2401.12345v1"
    assert articles[0]["title"] == "Related Article"
    assert articles[0]["authors"] == ["Ada Lovelace", "Grace Hopper"]
    assert articles[0]["year"] == 2024


def test_search_arxiv_tool_registration() -> None:
    assert AVAILABLE_TOOL_NAME_TO_CLASS["search_arxiv"] is SearchArxiv


def test_enable_arxiv_search_defaults_false() -> None:
    assert Settings().agent.enable_arxiv_search is False


def test_enable_arxiv_search_adds_tool() -> None:
    settings = Settings()
    settings.agent.enable_arxiv_search = True
    settings.agent.tool_names = {"gather_evidence", "gen_answer", "complete"}

    tools = settings_to_tools(settings)

    assert "search_arxiv" in {tool.info.name for tool in tools}


@pytest.mark.asyncio
async def test_search_arxiv_applies_pagination() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["start"] == "8"
        assert request.url.params["max_results"] == "4"
        assert request.url.params["search_query"] == "all:retrieval"
        return httpx.Response(200, content=ARXIV_FEED)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        total, articles = await search_arxiv(
            "retrieval",
            limit=4,
            offset=8,
            client=client,
        )

    assert total == 12
    assert len(articles) == 1


def _articles(count: int) -> list[dict]:
    return [
        {
            "arxiv_id": f"2401.1234{i}",
            "title": f"Article {i}",
            "summary": "Abstract",
            "published": "2024-01-01T00:00:00Z",
            "year": 2024,
            "authors": ["Ada Lovelace"],
            "url": f"https://arxiv.org/abs/2401.1234{i}",
        }
        for i in range(count)
    ]


@pytest.fixture(name="arxiv_env")
def fixture_arxiv_env(monkeypatch, tmp_path):
    """A SearchArxiv tool with arXiv, PDF downloads and the paper index faked.

    The fake index holds every PDF in the paper folder, except the file names in
    make_tool's fail_indexing, which it marks as failed like the real index does.
    load_mock replaces Docs.aadd_texts, which loads a paper into the session.
    """
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import PQASession

    settings = Settings()
    paper_folder = tmp_path / "my_papers"
    settings.agent.index.paper_directory = paper_folder
    state = tools.EnvironmentState(
        docs=Docs(), session=PQASession(question="retrieval")
    )
    load_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(Docs, "aadd_texts", load_mock)
    fail_indexing: set[str] = set()

    class FakeIndex:
        def __init__(self) -> None:
            self.files = {
                p.name: "ERROR" if p.name in fail_indexing else "filehash"
                for p in paper_folder.glob("*.pdf")
            }

        @property
        async def index_files(self) -> dict[str, str]:
            return self.files

        async def get_saved_object(self, file_location: str) -> SimpleNamespace:
            doc = SimpleNamespace(file_location=file_location)
            return SimpleNamespace(texts=[], docs={file_location: doc})

    async def fake_get_directory_index(settings, build):
        assert build, "downloads must be indexed"
        return FakeIndex()

    monkeypatch.setattr(tools, "get_directory_index", fake_get_directory_index)

    downloads: list[str] = []
    real_async_client = httpx.AsyncClient  # keep before patching httpx globally

    pdf_responses: dict[str, httpx.Response] = {}  # by PDF file name

    def handler(request: httpx.Request) -> httpx.Response:
        downloads.append(str(request.url))
        name = str(request.url).rsplit("/", 1)[-1]
        return pdf_responses.get(name) or httpx.Response(200, content=b"%PDF-1.4 mock")

    def client_factory(*args, **kwargs):
        return real_async_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(tools.httpx, "AsyncClient", client_factory)

    def make_tool(
        articles: list[dict], scores: list[int] | None, fail: set[str] = frozenset()
    ):
        fail_indexing.update(fail)
        monkeypatch.setattr(
            tools, "search_arxiv", AsyncMock(return_value=(len(articles), articles))
        )
        tool = tools.SearchArxiv(search_count=8, settings=settings)
        monkeypatch.setattr(
            tools.SearchArxiv, "_score_abstracts", AsyncMock(return_value=scores)
        )
        monkeypatch.setattr(  # queries pass through unchanged, no LLM call
            tools.SearchArxiv, "_search_terms", AsyncMock(side_effect=lambda q, s: q)
        )
        return tool

    make_tool.pdf_responses = pdf_responses  # type: ignore[attr-defined]
    return make_tool, state, load_mock, downloads, tmp_path


@pytest.mark.asyncio
async def test_search_arxiv_download_limit_and_one_call(arxiv_env) -> None:
    make_tool, state, load_mock, downloads, tmp_path = arxiv_env
    tool = make_tool(_articles(4), scores=[8, 8, 8, 8])

    result = await tool.run_search("retrieval", state)

    assert "found 4" in result
    assert "downloaded 3 PDF(s) into the paper folder and added 3 to the index" in result
    assert "Status: Paper Count=" in result
    assert load_mock.await_count == 3

    second = await tool.run_search("different query", state)
    assert "already searched for this question; not searching again" in second
    assert "Continue with the papers you have" in second
    assert load_mock.await_count == 3  # no second search, no more papers


@pytest.mark.asyncio
async def test_search_arxiv_saves_in_paper_folder_and_loads_from_index(
    arxiv_env,
) -> None:
    make_tool, state, load_mock, _, tmp_path = arxiv_env
    tool = make_tool(_articles(1), scores=[9])

    await tool.run_search("retrieval", state)

    assert (tmp_path / "my_papers" / "2401.12340.pdf").exists()
    # loaded from the index, as paper_search loads papers
    assert load_mock.await_args.kwargs["doc"].file_location == "2401.12340.pdf"


@pytest.mark.asyncio
async def test_search_arxiv_reports_pdf_that_could_not_be_indexed(arxiv_env) -> None:
    make_tool, state, load_mock, _, tmp_path = arxiv_env
    tool = make_tool(_articles(2), scores=[9, 8], fail={"2401.12340.pdf"})

    result = await tool.run_search("retrieval", state)

    assert "downloaded 2 PDF(s) into the paper folder and added 1 to the index" in result
    assert "failed 1." in result
    assert load_mock.await_count == 1
    assert (tmp_path / "my_papers" / "2401.12340.pdf").exists()  # kept, not deleted


@pytest.mark.asyncio
async def test_search_arxiv_downloads_only_relevant_best_first(arxiv_env) -> None:
    make_tool, state, load_mock, downloads, _ = arxiv_env
    tool = make_tool(_articles(5), scores=[2, 9, 4, 6, 0])

    result = await tool.run_search("retrieval", state)

    assert "2 relevant enough" in result
    assert "downloaded 2" in result
    assert [url.rsplit("/", 1)[-1] for url in downloads] == [
        "2401.12341.pdf",
        "2401.12343.pdf",
    ]
    assert load_mock.await_count == 2


@pytest.mark.asyncio
async def test_search_arxiv_keeps_first_results_when_scoring_fails(arxiv_env) -> None:
    make_tool, state, load_mock, _, _ = arxiv_env
    tool = make_tool(_articles(5), scores=None)

    result = await tool.run_search("retrieval", state)

    assert "downloaded 3" in result
    assert load_mock.await_count == 3


@pytest.mark.asyncio
async def test_score_abstracts_parses_llm_reply(monkeypatch) -> None:
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import PQASession

    reply = SimpleNamespace(text='```json\n{"1": 7, "2": "0"}\n```')
    llm = SimpleNamespace(call_single=AsyncMock(return_value=reply))
    monkeypatch.setattr(Settings, "get_summary_llm", lambda self: llm)
    monkeypatch.setattr(PQASession, "add_tokens", lambda self, result: None)
    state = tools.EnvironmentState(
        docs=Docs(), session=PQASession(question="Why is the sky blue?")
    )

    scores = await tools.SearchArxiv()._score_abstracts(_articles(3), state)

    assert scores == [7, 0, 0]  # a result missing from the reply scores 0
    prompt = llm.call_single.await_args.kwargs["messages"][0].content
    assert "Why is the sky blue?" in prompt
    assert "3. Article 2" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("adds_paper", "expected_regathers"), [(False, 0), (True, 1)])
async def test_gather_evidence_arxiv_fallback_regathers_only_when_papers_added(
    monkeypatch, adds_paper: bool, expected_regathers: int
) -> None:
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import PQASession

    settings = Settings()
    settings.agent.enable_arxiv_search = True
    state = tools.EnvironmentState(docs=Docs(), session=PQASession(question="q"))

    async def fake_search(self, query, state):
        if adds_paper:
            state.docs.docs["arxiv:2401.12340"] = SimpleNamespace()
        return "arXiv message"

    monkeypatch.setattr(tools.SearchArxiv, "run_search", fake_search)
    collect = AsyncMock()
    monkeypatch.setattr(tools.GatherEvidence, "_collect_evidence", collect)
    tool = tools.GatherEvidence.model_construct(settings=settings)

    assert await tool._arxiv_fallback("q", state) == "arXiv message"
    assert collect.await_count == expected_regathers
    assert await tool._arxiv_fallback("q", state) == ""  # arXiv is tried only once


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("2210.03629.pdf", True),
        ("2210.03629v1.pdf", True),
        ("arxiv:2210.03629v3", True),
        ("10.48550/arXiv.2210.03629", True),
        ("2004.04906_dense_passage_retrieval.pdf", False),
        ("2210.036291.pdf", False),
        ("12210.03629.pdf", False),
    ],
)
def test_arxiv_id_pattern_ignores_version(text: str, matches: bool) -> None:
    from paperqa.agents.tools import arxiv_id_pattern

    assert bool(arxiv_id_pattern("2210.03629v3").search(text)) is matches


def test_arxiv_id_pattern_old_style_id() -> None:
    from paperqa.agents.tools import arxiv_id_pattern

    pattern = arxiv_id_pattern("hep-ex/0412016v2")
    assert pattern.search("hep-ex_0412016v2.pdf")
    assert pattern.search("arxiv:hep-ex/0412016")


def _versioned_article(arxiv_id: str) -> dict:
    return _articles(1)[0] | {"arxiv_id": arxiv_id}


@pytest.mark.asyncio
async def test_search_arxiv_skips_paper_in_paper_folder(arxiv_env) -> None:
    make_tool, state, load_mock, downloads, tmp_path = arxiv_env
    (tmp_path / "my_papers" / "sub").mkdir(parents=True)
    (tmp_path / "my_papers" / "sub" / "2401.12340.pdf").write_bytes(b"%PDF-1.4")
    tool = make_tool([_versioned_article("2401.12340v2")], scores=[9])

    result = await tool.run_search("retrieval", state)

    assert "skipped 1 already in the collection" in result
    assert not downloads
    assert load_mock.await_count == 0


@pytest.mark.asyncio
async def test_search_arxiv_skips_paper_loaded_in_session(arxiv_env) -> None:
    from paperqa.types import DocDetails

    make_tool, state, load_mock, downloads, _ = arxiv_env
    doc = DocDetails(docname="lovelace2024", citation="c", file_location="2401.12340.pdf")
    state.docs.docs[doc.dockey] = doc
    tool = make_tool([_versioned_article("2401.12340v3")], scores=[9])

    result = await tool.run_search("retrieval", state)

    assert "skipped 1 already in the collection" in result
    assert not downloads


@pytest.mark.asyncio
async def test_search_arxiv_skips_earlier_download_of_other_version(
    arxiv_env,
) -> None:
    make_tool, state, load_mock, downloads, tmp_path = arxiv_env
    earlier = tmp_path / "my_papers" / "2401.12340v1.pdf"
    earlier.parent.mkdir()
    earlier.write_bytes(b"%PDF-1.4 earlier")
    tool = make_tool([_versioned_article("2401.12340v2")], scores=[9])

    result = await tool.run_search("retrieval", state)

    assert "skipped 1 already in the collection" in result
    assert not downloads
    assert load_mock.await_count == 0
    assert earlier.read_bytes() == b"%PDF-1.4 earlier"


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (httpx.ConnectError("offline"), "offline"),
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (ET.ParseError("bad feed"), "bad feed"),
    ],
)
@pytest.mark.asyncio
async def test_search_arxiv_failure_tells_agent_to_answer(
    monkeypatch, error: Exception, shown: str
) -> None:
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import PQASession

    monkeypatch.setattr(tools, "search_arxiv", AsyncMock(side_effect=error))
    monkeypatch.setattr(
        tools.SearchArxiv, "_search_terms", AsyncMock(side_effect=lambda q, s: q)
    )
    state = tools.EnvironmentState(docs=Docs(), session=PQASession(question="q"))

    result = await tools.SearchArxiv().run_search("q", state)

    assert result.startswith(
        f"arXiv search failed ({shown}), answer with the evidence you have."
    )
    assert "Status: Paper Count=0" in result


@pytest.mark.asyncio
async def test_search_arxiv_no_results_tells_agent_to_continue(arxiv_env) -> None:
    make_tool, state, load_mock, downloads, _ = arxiv_env
    tool = make_tool([], scores=[])

    result = await tool.run_search("retrieval", state)

    assert result.startswith("No arXiv articles found for 'retrieval'.")
    assert "answer with the evidence you have" in result
    assert "Status: Paper Count=" in result
    assert not downloads


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(
            httpx.Response(200, headers={"Content-Length": str(25 * 1024 * 1024)}),
            id="size-header-over-20MB",
        ),
        pytest.param(
            httpx.Response(200, content=b"%PDF" + b"0" * (20 * 1024 * 1024)),
            id="body-over-20MB",
        ),
        pytest.param(
            httpx.Response(200, content=b"<html>not a pdf</html>"), id="not-a-pdf"
        ),
    ],
)
@pytest.mark.asyncio
async def test_search_arxiv_skips_bad_pdf_and_continues(arxiv_env, response) -> None:
    make_tool, state, load_mock, downloads, tmp_path = arxiv_env
    tool = make_tool(_articles(2), scores=[9, 8])
    make_tool.pdf_responses["2401.12340.pdf"] = response

    result = await tool.run_search("retrieval", state)

    assert "skipped 1 too large (over 20 MB) or not a valid PDF" in result
    assert "downloaded 1 PDF(s)" in result
    assert "failed 0." in result
    assert not (tmp_path / "my_papers" / "2401.12340.pdf").exists()
    assert (tmp_path / "my_papers" / "2401.12341.pdf").exists()
    assert load_mock.await_count == 1


@pytest.mark.asyncio
async def test_search_arxiv_skips_duplicate_result_in_same_search(arxiv_env) -> None:
    make_tool, state, load_mock, downloads, _ = arxiv_env
    same = [_versioned_article("2401.12340v1"), _versioned_article("2401.12340v2")]
    tool = make_tool(same, scores=[9, 9])

    result = await tool.run_search("retrieval", state)

    assert "downloaded 1 PDF(s)" in result
    assert "skipped 1 already in the collection" in result
    assert len(downloads) == 1


@pytest.mark.asyncio
async def test_arxiv_rate_limit(monkeypatch) -> None:
    import paperqa.agents.tools as tools

    monkeypatch.setattr(tools, "ARXIV_REQUEST_INTERVAL_S", 3.0)
    clock = [100.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(tools.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(tools.asyncio, "sleep", fake_sleep)

    await tools.wait_for_arxiv_turn()  # first request: no wait
    await tools.wait_for_arxiv_turn()  # at once after: waits 3 s
    await tools.wait_for_arxiv_turn()  # queued behind it: waits 6 s
    clock[0] = 120.0
    await tools.wait_for_arxiv_turn()  # long after: no wait

    assert sleeps == [3.0, 6.0]


# The arXiv query is written as keywords, not the agent's whole question


def _search_terms_state(monkeypatch, reply=None, error=None):
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import PQASession

    call = AsyncMock(
        side_effect=error, return_value=SimpleNamespace(text=reply)
    )
    monkeypatch.setattr(
        Settings, "get_summary_llm", lambda self: SimpleNamespace(call_single=call)
    )
    monkeypatch.setattr(PQASession, "add_tokens", lambda self, result: None)
    state = tools.EnvironmentState(docs=Docs(), session=PQASession(question="q"))
    return tools.SearchArxiv(), state, call


@pytest.mark.asyncio
async def test_search_terms_uses_llm_keywords(monkeypatch) -> None:
    tool, state, call = _search_terms_state(
        monkeypatch, reply='"carbon atomic structure isotopes"\n'
    )

    terms = await tool._search_terms("What are the components of carbon?", state)

    assert terms == "carbon atomic structure isotopes"
    prompt = call.await_args.kwargs["messages"][0].content
    assert "What are the components of carbon?" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (None, RuntimeError("LLM down")),
        ("Here are some good keywords you could use for searching arXiv", None),
        ("", None),
    ],
)
async def test_search_terms_falls_back_to_dropping_filler(
    monkeypatch, reply, error
) -> None:
    tool, state, _ = _search_terms_state(monkeypatch, reply=reply, error=error)

    terms = await tool._search_terms("What are the components of carbon?", state)

    assert terms == "components carbon"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("What are the components of carbon?", "components carbon"),
        ("Why is the sky blue?", "sky blue"),
        ("ReAct reasoning acting", "react reasoning acting"),
        ("What is it?", "what is it"),  # only filler: keep the words
    ],
)
def test_keywords_without_filler(text: str, expected: str) -> None:
    from paperqa.agents.tools import keywords_without_filler

    assert keywords_without_filler(text) == expected


@pytest.mark.asyncio
async def test_search_arxiv_sends_keywords_to_arxiv(arxiv_env, monkeypatch) -> None:
    import paperqa.agents.tools as tools

    make_tool, state, _, _, _ = arxiv_env
    tool = make_tool(_articles(1), scores=[0])
    monkeypatch.setattr(
        tools.SearchArxiv, "_search_terms", AsyncMock(return_value="carbon isotopes")
    )

    result = await tool.run_search("What are the components of carbon?", state)

    assert tools.search_arxiv.await_args.args[0] == "carbon isotopes"
    assert result.startswith("ArXiv search for 'carbon isotopes': found 1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scores", "searches_arxiv"),
    [
        ([], True),  # no evidence
        ([1, 2], True),  # only weakly relevant evidence
        ([2, 3], False),  # evidence at the bar answers the question
        ([9], False),
    ],
)
async def test_arxiv_fallback_bar_is_relevance_3(
    monkeypatch, scores: list[int], searches_arxiv: bool
) -> None:
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import Context, PQASession, Text

    settings = Settings()
    settings.agent.enable_arxiv_search = True
    state = tools.EnvironmentState(docs=Docs(), session=PQASession(question="q"))
    text = Text(text="t", name="paper pages 1-2", doc=tools.DocDetails(docname="p"))
    state.session.contexts = [
        Context(context=f"evidence {s}", text=text, score=s, question="q")
        for s in scores
    ]
    search = AsyncMock(return_value="arXiv message")
    monkeypatch.setattr(tools.SearchArxiv, "run_search", search)
    tool = tools.GatherEvidence.model_construct(settings=settings)

    message = await tool._arxiv_fallback("q", state)

    assert (search.await_count == 1) is searches_arxiv
    assert (message == "arXiv message") is searches_arxiv


# The agent may search arXiv only when its papers do not answer the question


def _agent_state(
    earlier_steps: list[list[str]],
    current_step: list[str],
    scores: list[int],
    with_papers: bool,
):
    import paperqa.agents.tools as tools
    from paperqa.docs import Docs
    from paperqa.types import Context, PQASession, Text

    state = tools.EnvironmentState(docs=Docs(), session=PQASession(question="q"))
    doc = tools.DocDetails(docname="p")
    if with_papers:
        state.docs.docs[doc.dockey] = doc
    text = Text(text="t", name="p pages 1-2", doc=doc)
    state.session.contexts = [
        Context(context=f"evidence {s}", text=text, score=s) for s in scores
    ]
    # The env records the current step's tool calls before running them
    state.session.tool_history = [*earlier_steps, current_step]
    return state


ARXIV_ONLY = ["search_arxiv"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("earlier_steps", "current_step", "scores", "with_papers", "expected"),
    [
        ([], ARXIV_ONLY, [], False, "first search the existing papers with"),
        # the sky run: arXiv called at the first step, next to paper_search
        ([], ["paper_search", "search_arxiv"], [], True, "first search the existing"),
        ([["paper_search"]], ARXIV_ONLY, [], True, "First call gather_evidence"),
        # gather_evidence in the same step has not gathered anything yet
        (
            [["paper_search"]],
            ["gather_evidence", "search_arxiv"],
            [],
            True,
            "First call gather_evidence",
        ),
        ([["paper_search"], ["gather_evidence"]], ARXIV_ONLY, [5, 2], True, "gave 1"),
        ([["paper_search"], ["gather_evidence"]], ARXIV_ONLY, [1, 2], True, None),
        ([["paper_search"]], ARXIV_ONLY, [], False, None),  # no papers to gather from
    ],
)
async def test_agent_searches_arxiv_only_when_papers_do_not_answer(
    monkeypatch, earlier_steps, current_step, scores, with_papers, expected
) -> None:
    import paperqa.agents.tools as tools

    state = _agent_state(earlier_steps, current_step, scores, with_papers)
    run = AsyncMock(return_value="searched")
    monkeypatch.setattr(tools.SearchArxiv, "run_search", run)

    result = await tools.SearchArxiv().search_arxiv("sky", state)

    if expected is None:
        assert result == "searched"
    else:
        assert result.startswith("Not searching arXiv")
        assert expected in result
        assert "Status: Paper Count=" in result
        assert run.await_count == 0  # an early call does not use up the search


def test_search_arxiv_tool_description_says_when_to_use_it() -> None:
    settings = Settings()
    settings.agent.enable_arxiv_search = True
    settings.agent.tool_names = {"paper_search", "gather_evidence", "gen_answer", "complete"}

    (tool,) = [t for t in settings_to_tools(settings) if t.info.name == "search_arxiv"]

    assert "only when the existing papers do not answer the question" in (
        tool.info.description
    )
