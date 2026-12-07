"""Base classes for tools, implemented in a functional manner."""

import asyncio
import inspect
import logging
import os
import pathlib
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime
from itertools import chain
from typing import Any, ClassVar, Self, cast

import httpx
from aviary.core import Message, ToolRequestMessage
from lmi import Embeddable, EmbeddingModel, LiteLLMModel
from pydantic import BaseModel, ConfigDict, Field, computed_field

from paperqa.core import llm_parse_json
from paperqa.docs import Docs
from paperqa.settings import Settings
from paperqa.sources.clinical_trials import add_clinical_trials_to_docs
from paperqa.trust import (
    LOW_TRUST_THRESHOLD,
    context_rank_score,
    format_trust_score,
    get_trust_score,
    has_trust_metadata,
)
from paperqa.types import Context, DocDetails, PQASession, Text
from paperqa.utils import encode_id

from . import answer_reuse
from .search import (
    FAILED_DOCUMENT_ADD_ID,
    SearchDocumentStorage,
    SearchIndex,
    get_directory_index,
)

logger = logging.getLogger(__name__)


def make_status(
    total_paper_count: int, relevant_paper_count: int, evidence_count: int, cost: float
) -> str:
    return (
        f"Status: Paper Count={total_paper_count}"
        f" | Relevant Papers={relevant_paper_count} | Current Evidence={evidence_count}"
        f" | Current Cost=${cost:.4f}"
    )


def source_diversity_summary(
    contexts: list[Context], dominance_threshold: float = 2 / 3
) -> str:
    """Phase 2 enhancement 3: describe where the relevant evidence comes from.

    Args:
        contexts: Relevant contexts (evidence) gathered so far.
        dominance_threshold: Share of papers (with affiliation data) above which one
            institution counts as dominating the evidence.

    Returns:
        One line like 'Source diversity: Institutions=3 | Countries=2 (...)',
            with a hint to widen the search if one institution dominates.
    """
    papers = {c.text.doc.dockey: c.text.doc for c in contexts}.values()
    institutions: set[str] = set()
    countries: set[str] = set()
    papers_per_institution: dict[str, int] = {}
    known = 0
    for doc in papers:
        doc_institutions = getattr(doc, "institutions", None) or []
        doc_countries = getattr(doc, "countries", None) or []
        if doc_institutions or doc_countries:
            known += 1
        institutions.update(doc_institutions)
        countries.update(doc_countries)
        for inst in set(doc_institutions):
            papers_per_institution[inst] = papers_per_institution.get(inst, 0) + 1
    summary = (
        f"Source diversity: Institutions={len(institutions)}"
        f" | Countries={len(countries)} (from {len(papers)} relevant paper(s),"
        f" {len(papers) - known} without affiliation data)."
    )
    if papers_per_institution and known >= 2:  # noqa: PLR2004
        top, count = max(papers_per_institution.items(), key=lambda x: x[1])
        if count / known >= dominance_threshold:
            summary += (
                f" {count} of {known} papers come from {top}; consider searching"
                " for sources from other institutions before answering."
            )
    return summary


def low_trust_summary(ranked_contexts: list[Context], max_sources: int) -> str:
    """Phase 2 enhancement 2: warn about low-trust papers among the top sources.

    Args:
        ranked_contexts: Contexts in ranking order (best first).
        max_sources: How many distinct top papers to check, e.g. answer_max_sources.

    Returns:
        One line like 'Trust check: 2 of your top 5 sources are low-trust ...'.
    """
    top_docs = list({c.text.doc.dockey: c.text.doc for c in ranked_contexts}.values())
    top_docs = top_docs[:max_sources]
    if not top_docs:
        return "Trust check: no sources yet."
    # Phase 3: a paper without metadata has unknown trust, not low trust
    known = [doc for doc in top_docs if has_trust_metadata(doc)]
    unknown_note = (
        f" Trust of {len(top_docs) - len(known)} source(s) could not be checked: no"
        " metadata was found, so venue, citations and retraction status are unknown."
        " Prefer sources with known trust when they support the same claim."
        if len(known) < len(top_docs)
        else ""
    )
    if not known:
        return f"Trust check:{unknown_note}"
    low = [
        (doc, score)
        for doc in known
        if (score := get_trust_score(doc)) < LOW_TRUST_THRESHOLD
    ]
    if not low:
        return (
            f"Trust check: all top {len(known)} source(s) with known trust are"
            f" trusted (trust score {LOW_TRUST_THRESHOLD:.2f} or higher).{unknown_note}"
            if unknown_note
            else f"Trust check: all top {len(top_docs)} source(s) are trusted"
            f" (trust score {LOW_TRUST_THRESHOLD:.2f} or higher)."
        )
    listed = ", ".join(
        f"{doc.docname} ({score:.2f}"
        + (", RETRACTED, do not cite" if getattr(doc, "is_retracted", None) else "")
        + ")"
        for doc, score in low
    )
    return (
        f"Trust check: {len(low)} of your top {len(top_docs)} source(s) are"
        f" low-trust (trust score below {LOW_TRUST_THRESHOLD:.2f}): {listed}."
        " Prefer higher-trust evidence, or search for better-supported papers"
        f" before answering.{unknown_note}"
    )


def default_status(state: "EnvironmentState") -> str:
    relevant_contexts = state.get_relevant_contexts()
    return make_status(
        total_paper_count=len(state.docs.docs),
        relevant_paper_count=len({c.text.doc.dockey for c in relevant_contexts}),
        evidence_count=len(relevant_contexts),
        cost=state.session.cost,
    )


class EnvironmentState(BaseModel):
    """State here contains documents and answer being populated."""

    model_config = ConfigDict(extra="forbid")

    docs: Docs
    session: PQASession
    status_fn: Callable[[Self], str] | None = Field(
        default=None,
        description=(
            "Function used to generate status,"
            " uses `paperqa.agents.tools.default_status` "
            "if not provided."
        ),
    )

    # SEE: https://regex101.com/r/RmuVdC/1
    STATUS_SEARCH_REGEX_PATTERN: ClassVar[str] = (
        r"Status: Paper Count=(\d+) \| Relevant Papers=(\d+) \| Current Evidence=(\d+)"
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> str:
        if self.status_fn is not None:
            return self.status_fn(cast("Self", self))
        return default_status(self)

    def get_relevant_contexts(self, score_threshold: int | None = 0) -> list[Context]:
        """Get all contexts whose score is above (exclusive) of the input threshold."""
        return [
            c
            for c in self.session.contexts
            if score_threshold is None or c.score > score_threshold
        ]

    def record_action(self, action: Message | ToolRequestMessage) -> None:
        self.session.add_tokens(action)
        if isinstance(action, ToolRequestMessage):
            self.session.tool_history.append(
                [tc.function.name for tc in action.tool_calls]
            )

    def query_tool_history(self, tool_name: str) -> bool:
        """Return true if the tool is has been called in history."""
        return tool_name in set(chain.from_iterable(self.session.tool_history))


class NamedTool(BaseModel):
    """Base class to make looking up tools easier."""

    TOOL_FN_NAME: ClassVar[str] = (
        "# unpopulated"  # Comment symbol ensures no collisions
    )

    # Whether the tool can be called concurrently with other tools.
    # Be careful when enabling.
    CONCURRENCY_SAFE: ClassVar[bool] = False

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)


def year_in_range(
    year: int | None, min_year: int | None, max_year: int | None
) -> bool | None:
    """Check a paper's year against an inclusive range (either end may be open).

    Returns:
        True or False, or None if the paper's year is unknown.
    """
    if year is None:
        return None
    return (min_year is None or year >= min_year) and (
        max_year is None or year <= max_year
    )


def year_filter_note(year: str, kept: int, unknown: int, outside: int) -> str:
    """Phase 2 enhancement 1: tell the agent what the year filter did.

    Args:
        year: The range as shown to the agent, e.g. '2023-' or '2020-2024'.
        kept: Papers kept, including those with an unknown year.
        unknown: Kept papers whose year is unknown.
        outside: Papers skipped because they are outside the range.
    """
    note = (
        f"Year filter {year}: kept {kept - unknown} paper(s) from these years and"
        f" {unknown} with unknown year, skipped {outside} outside these years."
    )
    if kept == unknown:  # Nothing known to be from these years
        note += (
            " No papers from these years match this query; repeating it will not"
            " help, so try different keywords or answer with the evidence you have."
        )
    return note


class PaperSearch(NamedTool):
    TOOL_FN_NAME = "paper_search"

    # This tool is safe to run concurrently. The only stateful operation on the state
    # is docs.aadd_texts, which itself is concurrency safe.
    CONCURRENCY_SAFE = True
    # Phase 2 enhancement 1: how many pages of search_count results the year filter
    # may look through to fill one page of in-range papers
    YEAR_FILTER_MAX_PAGES: ClassVar[int] = 5
    # Phase 3 fix: added to the min_year/max_year descriptions if apply_year_filter.
    # The agent added year ranges to questions that named no years; each new range was
    # a new search that led to another round of evidence gathering on the same papers.
    YEAR_ARG_GUIDANCE: ClassVar[str] = (
        " Set this only when the question asks about a time period (e.g. 'since"
        " 2023', 'recent'); otherwise leave it None, since papers outside the range"
        " are skipped."
    )

    settings: Settings
    embedding_model: EmbeddingModel
    previous_searches: dict[tuple[str, str | None], int] = Field(default_factory=dict)

    async def _status_after_search(
        self, query: str, found_papers: bool, state: EnvironmentState
    ) -> str:
        """Status for the agent; searches arXiv instead when no paper was found."""
        if found_papers or not self.settings.agent.enable_arxiv_search:
            return state.status
        return await SearchArxiv(
            search_count=self.settings.agent.search_count,
            settings=self.settings,
        ).run_search(query, state)

    async def _search_within_years(
        self,
        index: Any,  # SearchIndex, or a stand-in with the same query() in tests
        query: str,
        offset: int,
        min_year: int | None,
        max_year: int | None,
        year: str,
    ) -> tuple[list[Docs], int, str]:
        """Phase 2 enhancement 1: search, keeping only papers within the years.

        Looks further down the ranking (up to YEAR_FILTER_MAX_PAGES pages) to fill one
        page. Papers whose year is unknown (e.g. the metadata lookup failed) are kept:
        a failed lookup must not hide a paper the original search would find.

        Returns:
            The kept results, how many ranked results were looked at (to continue the
                search later), and the note for the agent.
        """
        search_count = self.settings.agent.search_count
        results: list[Docs] = []
        searched = outside = unknown = 0
        for _ in range(self.YEAR_FILTER_MAX_PAGES):
            page: list[Docs] = await index.query(
                query,
                top_n=search_count,
                offset=offset + searched,
                field_subset=[f for f in index.fields if f != "year"],
            )
            searched += search_count
            for r in page:
                paper_year = getattr(next(iter(r.docs.values())), "year", None)
                in_range = year_in_range(paper_year, min_year, max_year)
                if in_range is False:
                    outside += 1
                    continue
                results.append(r)
                unknown += in_range is None
            if len(results) >= search_count or len(page) < search_count:
                break  # Page is full, or there are no more matches
        # NOTE: no truncation to search_count, otherwise in-range papers on the
        # last page would be skipped forever, as continuation starts after it
        note = year_filter_note(year, len(results), unknown, outside)
        logger.info(note)
        return results, searched, note

    async def paper_search(
        self,
        query: str,
        min_year: int | str | None,
        max_year: int | str | None,
        state: EnvironmentState,
    ) -> str:
        """
        Search for papers to increase the paper count.

        Repeat previous calls with the same query and years to continue a search. Only repeat a maximum of twice.
        This tool can be called concurrently.
        This tool introduces novel papers, so invoke this tool when just beginning or when unsatisfied with the current evidence.

        Args:
            query: A search query, which can be a specific phrase, complete sentence,
                or general keywords, e.g. 'machine learning for immunology'. Also can be
                given search operators.
            min_year: Filter for minimum publication year, or None for no minimum year.
                The current year is {current_year}.
            max_year: Filter for maximum publication year, or None for no maximum year.
                The current year is {current_year}.
            state: Current state.

        Returns:
            String describing searched papers and the current status.
        """  # noqa: E501,W505

        def clean(value: int | str | None) -> int | None:
            if isinstance(value, int | None):
                return value
            if value == "None":  # Claude Sonnet 4.5 has given "None" (str)
                return None
            return int(value)  # Confirm string year was an integer

        cleaned_min_year = clean(min_year)
        cleaned_max_year = clean(max_year)

        # Convert to date range (e.g. 2022-2022) if date is present
        year = (
            (
                f"{cleaned_min_year if cleaned_min_year is not None else ''}"
                f"-{cleaned_max_year if cleaned_max_year is not None else ''}"
            )
            if (cleaned_min_year is not None or cleaned_max_year is not None)
            else None
        )
        # get offset if we've done this search before (continuation of search)
        # or mark this search as new (so offset 0)
        search_key = query, year
        try:
            offset = self.previous_searches[search_key]
        except KeyError:
            offset = self.previous_searches[search_key] = 0

        logger.info(f"Starting paper search for {query!r}.")
        index = await get_directory_index(settings=self.settings, build=False)
        year_filter_note = ""
        if self.settings.agent.apply_year_filter and year is not None:
            results, searched, year_filter_note = await self._search_within_years(
                index, query, offset, cleaned_min_year, cleaned_max_year, year
            )
        else:
            searched = self.settings.agent.search_count
            results = await index.query(
                query,
                top_n=searched,
                offset=offset,
                field_subset=[f for f in index.fields if f != "year"],
            )
        logger.info(
            f"{self.TOOL_FN_NAME} for query {query!r} and offset {offset} returned"
            f" {len(results)} papers."
        )

        # combine all the resulting doc objects into one and update the state
        all_doc_details: list[DocDetails] = []
        for r in results:
            # there's only one doc per result, so just take the first one
            this_doc_details = cast("DocDetails", next(iter(r.docs.values())))
            all_doc_details.append(this_doc_details)
            await state.docs.aadd_texts(
                texts=r.texts,
                doc=this_doc_details,
                settings=self.settings,
                embedding_model=self.embedding_model,
            )

        status = await self._status_after_search(query, bool(results), state)
        logger.info(status)
        # mark how far we've searched so that continuation will start at the right place
        self.previous_searches[search_key] += searched
        if year_filter_note:
            status = f"{year_filter_note}\n{status}"
        if self.settings.agent.return_paper_metadata:
            retrieved_papers = "\n".join(
                [f"{x.title} ({x.year})" for x in all_doc_details]
            )
            return f"Retrieved Papers:\n{retrieved_papers}\n\n{status}"
        return status


class EmptyDocsError(RuntimeError):
    """Error to throw when we needed docs to be present."""


# Evidence relevance (0-10) that counts as the papers answering the question. Below
# it on all evidence, arXiv may be searched once (if agent.enable_arxiv_search is on)
ARXIV_MIN_EVIDENCE_SCORE = 3


class GatherEvidence(NamedTool):
    TOOL_FN_NAME = "gather_evidence"
    arxiv_fallback_attempted: bool = False
    ARXIV_FALLBACK_MIN_SCORE: ClassVar[int] = ARXIV_MIN_EVIDENCE_SCORE
    # Phase 2 enhancement 2: added to the tool description if use_trust_score
    TRUST_DESCRIPTION: ClassVar[str] = (
        "\n\nThe result also includes a trust check of the top sources (trust score"
        " 0-1 from venue quality, citations per year and retraction status). If it"
        " warns that sources are low-trust, prefer higher-trust evidence, search for"
        " better-supported papers, and never rely on a retracted paper."
    )
    # Phase 2 enhancement 3: added to the tool description if show_source_diversity
    SOURCE_DIVERSITY_DESCRIPTION: ClassVar[str] = (
        "\n\nThe result also shows how many distinct institutions and countries the"
        " relevant evidence comes from. If most evidence comes from one institution,"
        " search with different keywords for papers from other research groups,"
        " so the answer is not based on a single group's view."
    )

    settings: Settings
    summary_llm_model: LiteLLMModel
    embedding_model: EmbeddingModel
    partitioning_fn: Callable[[Embeddable], int] | None = None

    def _format_evidence(self, context: Context) -> str:
        """One piece of evidence for the agent, with its trust score if E2 is on."""
        if self.settings.answer.use_trust_score:
            trust = format_trust_score(context.text.doc)
            return f"- [Trust score: {trust}] {context.context}"
        return f"- {context.context}"

    def _evidence_notes(
        self, sorted_contexts: list[Context], state: EnvironmentState
    ) -> str:
        """Phase 2 enhancements 2 and 3: trust check and source diversity lines.

        Phase 3 fix: no line while there is no relevant evidence. With nothing to
        judge, the lines ("no sources yet", "Institutions=0") only nudged the agent to
        keep searching: on an out-of-corpus question it gathered evidence 17 times
        instead of 4 (Phase 2 regression check, 52 s -> 162 s).

        Returns:
            The lines to add to the status, each starting with a newline, or ''.
        """
        notes = ""
        relevant = [c for c in sorted_contexts if c.score > 0]
        if self.settings.answer.use_trust_score and relevant:
            trust_check = low_trust_summary(
                relevant, self.settings.answer.answer_max_sources
            )
            logger.info(trust_check)
            notes += "\n" + trust_check
        relevant_contexts = state.get_relevant_contexts()
        if self.settings.agent.show_source_diversity and relevant_contexts:
            diversity = source_diversity_summary(relevant_contexts)
            logger.info(diversity)
            notes += "\n" + diversity
        return notes

    async def _collect_evidence(self, question: str, state: EnvironmentState) -> None:
        """Run aget_evidence for a specific question, keeping the session's question."""
        original_question = state.session.question
        try:
            # Swap out the question with the more specific question
            # TODO: remove this swap, as it prevents us from supporting parallel calls
            state.session.question = question

            # TODO: refactor answer out of this...
            state.session = await state.docs.aget_evidence(
                query=state.session,
                settings=self.settings,
                embedding_model=self.embedding_model,
                summary_llm_model=self.summary_llm_model,
                partitioning_fn=self.partitioning_fn,
                callbacks=self.settings.agent.callbacks.get(
                    f"{self.TOOL_FN_NAME}_aget_evidence"
                ),
            )
        finally:
            state.session.question = original_question

    async def _arxiv_fallback(self, question: str, state: EnvironmentState) -> str:
        """Search arXiv once when a question found no well-supported evidence.

        That is, no evidence for the question scoring ARXIV_FALLBACK_MIN_SCORE or
        more: weakly relevant evidence (1-2/10) used to stop the fallback even
        when the papers did not really answer the question.

        Gathers evidence again only if arXiv added papers. Returns the arXiv
        status message, or an empty string if arXiv was not searched.
        """
        if (
            not self.settings.agent.enable_arxiv_search
            or self.arxiv_fallback_attempted
            or any(
                c.score >= self.ARXIV_FALLBACK_MIN_SCORE
                and (c.question is None or c.question == question)
                for c in state.session.contexts
            )
        ):
            return ""
        self.arxiv_fallback_attempted = True
        doc_count = len(state.docs.docs)
        message = await SearchArxiv(
            search_count=self.settings.agent.search_count,
            settings=self.settings,
        ).run_search(question, state)
        if len(state.docs.docs) > doc_count:
            await self._collect_evidence(question, state)
        return message

    async def gather_evidence(self, question: str, state: EnvironmentState) -> str:
        """
        Gather evidence from previous papers given a specific question to increase evidence and relevant paper counts.

        A valuable time to invoke this tool is right after another tool increases paper count.
        Feel free to invoke this tool in parallel with other tools, but do not call this tool in parallel with itself.
        Only invoke this tool when the paper count is above zero, or this tool will be useless.

        Args:
            question: Specific question to gather evidence for.
            state: Current state.

        Returns:
            String describing gathered evidence and the current status.
        """
        if not state.docs.docs:
            raise EmptyDocsError("Not gathering evidence due to having no papers.")

        if f"{self.TOOL_FN_NAME}_initialized" in self.settings.agent.callbacks:
            await asyncio.gather(
                *(
                    c(state)
                    for c in self.settings.agent.callbacks[
                        f"{self.TOOL_FN_NAME}_initialized"
                    ]
                )
            )

        logger.info(f"{self.TOOL_FN_NAME} starting for question {question!r}.")
        l0 = len(state.session.contexts)
        await self._collect_evidence(question, state)
        logger.info(state.status)
        arxiv_fallback_message = await self._arxiv_fallback(question, state)

        # only show top n contexts for this particular question to the agent
        sorted_contexts = sorted(
            (
                c
                for c in state.session.contexts
                if c.question is None or c.question == question
            ),
            key=lambda x: context_rank_score(x, self.settings.answer.use_trust_score),
            reverse=True,
        )

        top_contexts = "\n\n".join(
            self._format_evidence(sc)
            for sc in sorted_contexts[: self.settings.agent.agent_evidence_n]
        )

        best_evidence = (
            f" Best evidence(s) for the current question:\n\n{top_contexts}"
            if top_contexts
            else ""
        )
        l1 = len(state.session.contexts)
        status = state.status

        if f"{self.TOOL_FN_NAME}_completed" in self.settings.agent.callbacks:
            await asyncio.gather(
                *(
                    callback(state)
                    for callback in self.settings.agent.callbacks[
                        f"{self.TOOL_FN_NAME}_completed"
                    ]
                )
            )

        status += self._evidence_notes(sorted_contexts, state)

        fallback = (
            f"\n\nArXiv fallback: {arxiv_fallback_message}"
            if arxiv_fallback_message
            else ""
        )
        return f"Added {l1 - l0} pieces of evidence.{best_evidence}\n\n{status}{fallback}"


class GenerateAnswer(NamedTool):
    TOOL_FN_NAME = "gen_answer"

    settings: Settings
    llm_model: LiteLLMModel
    summary_llm_model: LiteLLMModel
    embedding_model: EmbeddingModel
    partitioning_fn: Callable[[Embeddable], int] | None = None

    async def gen_answer(self, state: EnvironmentState) -> str:
        """
        Generate an answer using current evidence.

        The tool may fail, indicating that better or different evidence should be found.
        Aim for at least five pieces of evidence from multiple sources before invoking this tool.
        Feel free to invoke this tool in parallel with other tools, but do not call this tool in parallel with itself.

        Args:
            state: Current state.
        """
        logger.info(f"Generating answer for '{state.session.question}'.")

        if f"{self.TOOL_FN_NAME}_initialized" in self.settings.agent.callbacks:
            await asyncio.gather(
                *(
                    callback(state)
                    for callback in self.settings.agent.callbacks[
                        f"{self.TOOL_FN_NAME}_initialized"
                    ]
                )
            )

        state.session = await state.docs.aquery(
            query=state.session,
            settings=self.settings,
            llm_model=self.llm_model,
            summary_llm_model=self.summary_llm_model,
            embedding_model=self.embedding_model,
            partitioning_fn=self.partitioning_fn,
            callbacks=self.settings.agent.callbacks.get(
                f"{self.TOOL_FN_NAME}_aget_query"
            ),
        )

        answer = state.session.answer
        status = state.status
        logger.info(status)

        if f"{self.TOOL_FN_NAME}_completed" in self.settings.agent.callbacks:
            await asyncio.gather(
                *(
                    callback(state)
                    for callback in self.settings.agent.callbacks[
                        f"{self.TOOL_FN_NAME}_completed"
                    ]
                )
            )

        return f"{answer} | {status}"

    # Use to separate answer from status
    # NOTE: can match failure to answer or an actual answer
    ANSWER_SPLIT_REGEX_PATTERN: ClassVar[str] = (
        r" \| " + EnvironmentState.STATUS_SEARCH_REGEX_PATTERN
    )

    @classmethod
    def extract_answer_from_message(cls, content: str) -> str:
        """Extract the answer from a message content."""
        answer, *rest = re.split(
            pattern=cls.ANSWER_SPLIT_REGEX_PATTERN, string=content, maxsplit=1
        )
        return answer if len(rest) == 4 else ""  # noqa: PLR2004


class Reset(NamedTool):
    TOOL_FN_NAME = "reset"

    # Phase 3 stability fix: limit on resets per question (None = no limit). Tools are
    # made fresh for each question (env.reset -> make_tools), so the count is per question.
    max_resets: int | None = None
    resets_done: int = 0

    async def reset(self, state: EnvironmentState) -> str | None:
        """
        Reset by clearing all current evidence from the system.

        This tool is useful when repeatedly failing to answer because the existing evidence may unsuitable for the question.
        It does not make sense to call this tool in parallel with other tools, as its resetting all state.
        Only invoke this tool when the current evidence is above zero, or this tool will be useless.
        """  # noqa: E501,W505
        if self.max_resets is not None and self.resets_done >= self.max_resets:
            # Found in the Phase 2 regression check: the agent reset 10 times and timed out
            message = (
                f"Reset limit reached ({self.max_resets}): the evidence was kept."
                " Resetting again will not find different evidence. Generate the best"
                " answer you can with the current evidence, then complete."
            )
            logger.info(message)
            return message
        self.resets_done += 1
        logger.info(f"Resetting '{state.session.question}'.")
        state.session.contexts = []
        state.session.context = ""
        return None


class Complete(NamedTool):
    TOOL_FN_NAME = "complete"

    # Use to separate certainty from status
    CERTAINTY_SPLIT_REGEX_PATTERN: ClassVar[str] = (
        r" \| " + EnvironmentState.STATUS_SEARCH_REGEX_PATTERN
    )

    NO_ANSWER_PHRASE: ClassVar[str] = "No answer generated."

    async def complete(
        self, has_successful_answer: bool, state: EnvironmentState
    ) -> str:
        """
        Terminate using the last proposed answer.

        Do not invoke this tool in parallel with other tools or itself.

        Args:
            has_successful_answer: Set True if an answer that addresses all parts of the
                task has been generated, otherwise set False to indicate unsureness.
            state: Current state.
        """
        # TODO: eliminate race condition here if agent calls 2+ times in parallel
        # with opposite has_successful_answer values
        state.session.has_successful_answer = has_successful_answer

        if not state.session.answer:
            state.session.answer = self.NO_ANSWER_PHRASE

        logger.info(
            f"Completing '{state.session.question}' as"
            f" '{'certain' if has_successful_answer else 'unsure'}'."
        )
        # Return answer and status to simplify postprocessing of tool response
        return f"{'Certain' if has_successful_answer else 'Unsure'} | {state.status}"


class ClinicalTrialsSearch(NamedTool):
    TOOL_FN_NAME = "clinical_trials_search"

    # See PaperSearch for rationale.
    CONCURRENCY_SAFE = True

    model_config = ConfigDict(extra="forbid")

    search_count: int = 8
    previous_searches: dict[str, int] = Field(default_factory=dict)
    settings: Settings = Field(default_factory=Settings)

    # Gather evidence tool must be modified to understand the new evidence
    GATHER_EVIDENCE_TOOL_PROMPT_OVERRIDE: ClassVar[str] = (
        """Gather evidence from previous papers and clinical trials given a specific question.

        Will increase evidence, relevant paper counts, and relevant clinical trial counts.
        A valuable time to invoke this tool is right after another tool increases paper or clinical trials count.
        Feel free to invoke this tool in parallel with other tools, but do not call this tool in parallel with itself.
        Only invoke this tool when the paper count or clinical trial count is above zero, or this tool will be useless.

        Args:
            question: Specific question to gather evidence for.
            state: Current state.

        Returns:
            String describing gathered evidence and the current status.
        """
    )

    async def clinical_trials_search(self, query: str, state: EnvironmentState) -> str:
        r"""Search for clinical trials, with support for repeated calls and concurrent execution.

        Will add new clinical trials to the state, and return metadata about the number of trials found.

        Args:
            query: The search query string. Supports complex boolean expressions, field-specific
                searches, and query modifiers through operators. All configuration is done through
                operators in the query string.
                Query Syntax:
                    Basic Search:
                        Simple text automatically uses default EXPANSION[Relaxation] and COVERAGE[Contains]
                        >>> "heart attack"

                    Modified Search:
                        Use operators to modify search behavior:
                        >>> 'EXPANSION[None]COVERAGE[FullMatch]"exact phrase"'
                        >>> 'EXPANSION[Concept]heart attack'

                    Field Search:
                        Specify fields using AREA operator:
                        >>> 'AREA[InterventionName]aspirin'
                        >>> 'AREA[Phase]PHASE3'

                    Location Search:
                        Use SEARCH operator for compound location queries:
                        >>> 'cancer AND SEARCH[Location](AREA[LocationCity]Boston AND AREA[LocationState]Massachusetts)'

                    Complex Boolean:
                        Combine terms with AND, OR, NOT and parentheses:
                        >>> '(cancer OR tumor) AND NOT (EXPANSION[None]pediatric OR AREA[StdAge]CHILD)'

                    Date Ranges:
                        Use RANGE to specify date ranges with formats like "yyyy-MM" or "yyyy-MM-dd".
                        Note that MIN and MAX can be used for open-ended ranges:
                        >>> AREA[ResultsFirstPostDate]RANGE[2015-01-01, MAX]

                Operators:
                    EXPANSION[type]: Controls term expansion
                        - None: Exact match only, case and accent sensitive
                        - Term: Includes lexical variants (plurals, spellings)
                        - Concept: Includes UMLS synonyms
                        - Relaxation: Relaxes adjacency requirements (default)
                        - Lossy: Allows missing partial terms

                    COVERAGE[type]: Controls text matching
                        - FullMatch: Must match entire field
                        - StartsWith: Must match beginning of field
                        - EndsWith: Must match end of field
                        - Contains: Must match part of field (default)

                    AREA[field]: Specifies field to search
                        - See Field Reference for available fields

                    SEARCH[type]: Groups field searches
                        - Location: Groups location-related fields
                        - Study: Groups study-related fields

                Usage Notes:
                    - All search expressions are implicitly OR expressions
                    - Operator precedence (highest to lowest): terms/source operators, NOT/context operators, AND, OR
                    - Use quotes for exact phrase matching: "heart attack"
                    - Use parentheses for grouping: (heart OR cardiac) AND attack
                    - Use backslash to escape operators: \AND
                    - Default expansion is EXPANSION[Relaxation]
                    - Default coverage is COVERAGE[Contains]

                Field Reference:
                    High Priority Fields (weight >= 0.8):
                        - NCTId (1.0): Trial identifier
                        - Acronym (1.0): Study acronym
                        - BriefTitle (0.89): Short title
                        - OfficialTitle (0.85): Full official title
                        - Condition (0.81): Medical condition
                        - InterventionName (0.8): Primary intervention name
                        - OverallStatus: Trial status

                    Medium Priority Fields (0.5-0.79):
                        - InterventionOtherName (0.75): Alternative intervention names
                        - Phase (0.65): Trial phase
                        - StdAge (0.65): Standard age groups
                        - Keyword (0.6): Study keywords
                        - BriefSummary (0.6): Short description
                        - SecondaryOutcomeMeasure (0.5): Secondary outcomes

                    Low Priority Fields (< 0.5):
                        - DesignPrimaryPurpose (0.3): Primary purpose of study
                        - StudyType (0.3)
                        - Various descriptive, location, and administrative fields

                Supported Enums:
                    Phase:
                        - EARLY_PHASE1: Early Phase 1
                        - PHASE1: Phase 1
                        - PHASE2: Phase 2
                        - PHASE3: Phase 3
                        - PHASE4: Phase 4
                        - NA: Not Applicable

                    StandardAge:
                        - CHILD: Child
                        - ADULT: Adult
                        - OLDER_ADULT: Older Adult

                    Status:
                        - RECRUITING: Currently recruiting participants
                        - ACTIVE_NOT_RECRUITING: Active but not recruiting
                        - COMPLETED: Study completed
                        - ENROLLING_BY_INVITATION: Enrolling by invitation only
                        - NOT_YET_RECRUITING: Not yet recruiting
                        - SUSPENDED: Study suspended
                        - TERMINATED: Study terminated
                        - WITHDRAWN: Study withdrawn
                        - AVAILABLE: Available
                        - NO_LONGER_AVAILABLE: No longer available
                        - TEMPORARILY_NOT_AVAILABLE: Temporarily not available
                        - APPROVED_FOR_MARKETING: Approved for marketing
                        - WITHHELD: Withheld
                        - UNKNOWN: Unknown status

                    StudyType:
                        - INTERVENTIONAL: Interventional studies
                        - OBSERVATIONAL: Observational studies
                        - EXPANDED_ACCESS: Expanded access studies

                    PrimaryPurpose:
                        - TREATMENT: Treatment
                        - PREVENTION: Prevention
                        - DIAGNOSTIC: Diagnostic
                        - ECT: Educational/Counseling/Training
                        - SUPPORTIVE_CARE: Supportive Care
                        - SCREENING: Screening
                        - HEALTH_SERVICES_RESEARCH: Health Services Research
                        - BASIC_SCIENCE: Basic Science
                        - DEVICE_FEASIBILITY: Device Feasibility
                        - OTHER: Other

                    InterventionType:
                        - BEHAVIORAL: Behavioral interventions
                        - BIOLOGICAL: Biological interventions
                        - COMBINATION_PRODUCT: Combination product interventions
                        - DEVICE: Device interventions
                        - DIAGNOSTIC_TEST: Diagnostic test interventions
                        - DIETARY_SUPPLEMENT: Dietary supplement interventions
                        - DRUG: Drug interventions
                        - GENETIC: Genetic interventions
                        - PROCEDURE: Procedure interventions
                        - RADIATION: Radiation interventions
                        - OTHER: Other interventions

                    DesignAllocation:
                        - RANDOMIZED: Randomized allocation
                        - NON_RANDOMIZED: Non-randomized allocation
                        - NA: Not applicable

                    InterventionalAssignment:
                        - SINGLE_GROUP: Single group assignment
                        - PARALLEL: Parallel assignment
                        - CROSSOVER: Crossover assignment
                        - FACTORIAL: Factorial assignment
                        - SEQUENTIAL: Sequential assignment

                    ObservationalModel:
                        - COHORT: Cohort
                        - CASE_CONTROL: Case-Control
                        - CASE_ONLY: Case-Only
                        - CASE_CROSSOVER: Case-Crossover
                        - ECOLOGIC_OR_COMMUNITY: Ecologic or Community
                        - FAMILY_BASED: Family-Based
                        - DEFINED_POPULATION: Defined Population
                        - NATURAL_HISTORY: Natural History
                        - OTHER: Other

                    DesignMasking:
                        - NONE: None (Open Label)
                        - SINGLE: Single
                        - DOUBLE: Double
                        - TRIPLE: Triple
                        - QUADRUPLE: Quadruple

                    WhoMasked:
                        - PARTICIPANT: Participant
                        - CARE_PROVIDER: Care Provider
                        - INVESTIGATOR: Investigator
                        - OUTCOMES_ASSESSOR: Outcomes Assessor

            state: Current state

        Returns:
            String describing current status
        """
        # get offset if we've done this search before (continuation of search)
        # or mark this search as new (so offset 0)
        try:
            offset = self.previous_searches[query]
        except KeyError:
            offset = self.previous_searches[query] = 0

        total_result_count, new_result_count, error_message = (
            await add_clinical_trials_to_docs(
                query,
                state.docs,
                self.settings,
                limit=self.search_count,
                offset=offset,
            )
        )
        # mark how far we've searched so that continuation will start at the right place
        self.previous_searches[query] += self.search_count
        if error_message is None:
            return (
                f"Found clinical trial search results from search {offset} to"
                f" {offset + new_result_count} among {total_result_count} total"
                f" results. {state.status}"
            )
        return f"Error in clinical trial query syntax: {error_message}"


ARXIV_API_URL = "https://export.arxiv.org/api/query"
ARXIV_BASE = "https://arxiv.org"
ATOM_NS = "{http://www.w3.org/2005/Atom}"
OPENSEARCH_NS = "{http://a9.com/-/spec/opensearch/1.1/}"
# arXiv asks automated clients to wait at least 3 seconds between requests
ARXIV_REQUEST_INTERVAL_S = 3.0
ARXIV_MAX_PDF_BYTES = 20 * 1024 * 1024
_next_arxiv_request_at = 0.0


async def wait_for_arxiv_turn() -> None:
    """Space arXiv requests (searches and PDF downloads) ARXIV_REQUEST_INTERVAL_S apart.

    The slot is taken before sleeping, with no await in between, so concurrent
    callers queue up instead of all waking at once.
    """
    global _next_arxiv_request_at  # noqa: PLW0603
    now = time.monotonic()
    start = max(now, _next_arxiv_request_at)
    _next_arxiv_request_at = start + ARXIV_REQUEST_INTERVAL_S
    if start > now:
        await asyncio.sleep(start - now)


ARXIV_CONTINUE_HINT = (
    "Continue with the papers you have: gather evidence or answer with the"
    " evidence you have."
)


class ArxivPdfRejectedError(ValueError):
    """The download is too large or not a valid PDF: skip it and go on."""


def _arxiv_text(element: ET.Element | None, name: str) -> str:
    if element is None:
        return ""
    child = element.find(f"{ATOM_NS}{name}")
    return (child.text or "").strip() if child is not None else ""


def parse_arxiv_feed(feed: bytes) -> tuple[int, list[dict[str, Any]]]:
    """Parse an arXiv Atom feed into article metadata."""
    root = ET.fromstring(feed)
    total_element = root.find(f"{OPENSEARCH_NS}totalResults")
    try:
        total = int(total_element.text or "0") if total_element is not None else 0
    except (TypeError, ValueError):
        total = 0

    articles: list[dict[str, Any]] = []
    for entry in root.findall(f"{ATOM_NS}entry"):
        arxiv_id = _arxiv_text(entry, "id").rsplit("/abs/", maxsplit=1)[-1]
        if not arxiv_id:
            continue
        title = " ".join(_arxiv_text(entry, "title").split())
        summary = " ".join(_arxiv_text(entry, "summary").split())
        published = _arxiv_text(entry, "published")
        year: int | None = None
        if published:
            try:
                year = datetime.fromisoformat(published.replace("Z", "+00:00")).year
            except ValueError:
                year = None

        authors = [
            " ".join((author.findtext(f"{ATOM_NS}name") or "").split())
            for author in entry.findall(f"{ATOM_NS}author")
            if (author.findtext(f"{ATOM_NS}name") or "").strip()
        ]
        abstract_url = f"{ARXIV_BASE}/abs/{arxiv_id}"
        for link in entry.findall(f"{ATOM_NS}link"):
            if link.attrib.get("rel") == "alternate":
                abstract_url = link.attrib.get("href", abstract_url)
                break

        articles.append(
            {
                "arxiv_id": arxiv_id,
                "title": title,
                "summary": summary,
                "published": published,
                "year": year,
                "authors": authors,
                "url": abstract_url,
            }
        )
    return total, articles


async def search_arxiv(
    query: str,
    limit: int = 8,
    offset: int = 0,
    client: httpx.AsyncClient | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Search arXiv and return the total and parsed article metadata."""
    params = {
        "search_query": f"all:{query}",
        "start": str(max(offset, 0)),
        "max_results": str(max(limit, 0)),
        "sortBy": "relevance",
        "sortOrder": "descending",
    }
    owns_client = client is None
    http_client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(20.0),
        headers={"User-Agent": "paper-qa/2.x"},
    )
    try:
        await wait_for_arxiv_turn()
        response = await http_client.get(
            ARXIV_API_URL,
            params=params,
            follow_redirects=True,
        )
        response.raise_for_status()
        return parse_arxiv_feed(response.content)
    finally:
        if owns_client:
            await http_client.aclose()


ARXIV_RELEVANCE_PROMPT = (
    "Question: {question}\n\n"
    "These are arXiv search results. For each one, rate from 0 to 10 how likely"
    " the full paper is to contain evidence that helps answer the question."
    " A paper that only shares words with the question but is about a different"
    " topic scores 0.\n\n{abstracts}\n\n"
    "Reply with only a JSON object mapping each result number to its score,"
    ' for example {{"1": 7, "2": 0}}.'
)
ARXIV_ABSTRACT_CHARS = 1500
ARXIV_QUERY_PROMPT = (
    "Write an arXiv search query for the text below: 3 to 6 keywords that name"
    " its scientific topic, without question words or filler words. Reply with"
    " only the keywords, separated by spaces.\n\nText: {text}"
)
ARXIV_QUERY_MAX_WORDS = 8
# Dropped when the LLM cannot write the query; arXiv matches every word, so
# 'what', 'are' and 'the' pulled in unrelated papers
ARXIV_FILLER_WORDS = frozenset(
    "a an and are as at be by can do does for from how in is it its of on or"
    " that the their this to was were what when where which who why with"
    " you your".split()
)


def keywords_without_filler(text: str) -> str:
    """'What are the components of carbon?' -> 'components carbon'."""
    words = re.findall(r"[\w-]+", text.lower())
    kept = [w for w in words if w not in ARXIV_FILLER_WORDS]
    return " ".join(kept or words)


def arxiv_id_pattern(arxiv_id: str) -> re.Pattern[str]:
    """Match an arXiv ID in any version, e.g. '2210.03629v3' in '2210.03629.pdf'.

    The version suffix is dropped, and an old-style ID's '/' may be saved as '_'
    in a file name ('hep-ex/0412016v2' matches 'hep-ex_0412016v2.pdf').
    """
    base = re.sub(r"v\d+$", "", arxiv_id.strip())
    variants = "|".join(re.escape(v) for v in sorted({base, base.replace("/", "_")}))
    return re.compile(rf"(?<!\d)(?:{variants})(?!\d)", re.IGNORECASE)


def _arxiv_id_in_docs(pattern: re.Pattern[str], docs: Docs) -> bool:
    """Whether a paper of the session has this arXiv ID, by key, name, DOI or file."""
    return any(
        pattern.search(
            " ".join(
                str(value)
                for value in (
                    doc.dockey,
                    doc.docname,
                    doc.citation,
                    getattr(doc, "doi", None),
                    getattr(doc, "file_location", None),
                    getattr(doc, "other", None),
                )
                if value
            )
        )
        for doc in docs.docs.values()
    )


class SearchArxiv(NamedTool):
    """Search arXiv and add related articles to the session."""

    TOOL_FN_NAME = "search_arxiv"
    CONCURRENCY_SAFE = True
    MAX_PDFS_PER_CALL: ClassVar[int] = 3
    # Lowest abstract relevance score (0-10) for a PDF to be downloaded
    MIN_ABSTRACT_RELEVANCE: ClassVar[int] = 5
    _searched_questions: ClassVar[set[tuple[str, str]]] = set()

    model_config = ConfigDict(extra="forbid")

    search_count: int = 8
    previous_searches: dict[str, int] = Field(default_factory=dict)
    settings: Settings = Field(default_factory=Settings)

    def paper_directory(self) -> pathlib.Path:
        """Downloads go into the paper folder, so they are indexed like any paper."""
        return pathlib.Path(self.settings.agent.index.paper_directory)

    async def _search_terms(self, text: str, state: EnvironmentState) -> str:
        """Turn a question or query into a short arXiv keyword query.

        The fallbacks pass the agent's whole question, and arXiv matches every word
        of it, so 'What are the components of carbon?' found papers about 'what'.
        """
        try:
            result = await self.settings.get_summary_llm().call_single(
                messages=[Message(content=ARXIV_QUERY_PROMPT.format(text=text))]
            )
            state.session.add_tokens(result)
            lines = cast("str", result.text or "").strip().splitlines()
            keywords = " ".join(re.findall(r"[\w-]+", lines[0] if lines else ""))
            if 0 < len(keywords.split()) <= ARXIV_QUERY_MAX_WORDS:
                return keywords
            logger.info(f"arXiv: unusable query from the LLM: {result.text!r}")
        except Exception as exc:  # A failed rewrite must not stop the search
            logger.warning(f"Could not write an arXiv query: {exc!r}")
        return keywords_without_filler(text)

    async def _score_abstracts(
        self, articles: list[dict[str, Any]], state: EnvironmentState
    ) -> list[int] | None:
        """Score each abstract's relevance to the question in one LLM call."""
        abstracts = "\n\n".join(
            f"{i}. {a['title']}\n{str(a['summary'])[:ARXIV_ABSTRACT_CHARS]}"
            for i, a in enumerate(articles, start=1)
        )
        prompt = ARXIV_RELEVANCE_PROMPT.format(
            question=state.session.question, abstracts=abstracts
        )
        try:
            result = await self.settings.get_summary_llm().call_single(
                messages=[Message(content=prompt)]
            )
            state.session.add_tokens(result)
            scores = llm_parse_json(cast("str", result.text))
            return [
                int(cast("Any", scores.get(str(i), 0)))
                for i in range(1, len(articles) + 1)
            ]
        except Exception as exc:  # A failed check must not stop the search
            logger.warning(f"Could not score arXiv abstracts: {exc!r}")
            return None

    def _select_relevant(
        self, articles: list[dict[str, Any]], scores: list[int] | None
    ) -> list[dict[str, Any]]:
        """Keep the best-scoring articles above the relevance cutoff."""
        if scores is None:
            logger.info("arXiv: relevance unknown, keeping the first results.")
            return articles[: self.MAX_PDFS_PER_CALL]
        for score, article in zip(scores, articles, strict=True):
            decision = "keep" if score >= self.MIN_ABSTRACT_RELEVANCE else "skip"
            logger.info(
                f"arXiv: {decision} {article['arxiv_id']} (relevance {score}/10):"
                f" {article['title']!r}"
            )
        ranked = sorted(
            zip(scores, articles, strict=True), key=lambda p: p[0], reverse=True
        )
        return [
            article
            for score, article in ranked
            if score >= self.MIN_ABSTRACT_RELEVANCE
        ][: self.MAX_PDFS_PER_CALL]

    async def _fetch_pdf(self, arxiv_id: str, pdf_path: pathlib.Path) -> None:
        """Save the PDF, or raise ArxivPdfRejectedError if too large or not a PDF.

        The size is checked as the bytes arrive, so a large file is not fully
        downloaded, and nothing is written unless the whole PDF is accepted.
        """
        pdf_url = f"https://export.arxiv.org/pdf/{arxiv_id}.pdf"
        too_large = ArxivPdfRejectedError(
            f"larger than {ARXIV_MAX_PDF_BYTES // (1024 * 1024)} MB"
        )
        await wait_for_arxiv_turn()
        async with (
            httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                follow_redirects=True,
                headers={"User-Agent": "paper-qa/2.x"},
            ) as client,
            client.stream("GET", pdf_url) as response,
        ):
            response.raise_for_status()
            if int(response.headers.get("content-length") or 0) > ARXIV_MAX_PDF_BYTES:
                raise too_large
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content += chunk
                if len(content) > ARXIV_MAX_PDF_BYTES:
                    raise too_large
        if not content.startswith(b"%PDF"):
            raise ArxivPdfRejectedError("not a valid PDF")
        pdf_path.write_bytes(content)
        logger.info(f"arXiv: saved {arxiv_id} to {pdf_path}.")

    def _collection_file_names(self) -> list[str]:
        """File names in the paper folder, i.e. the papers of the collection."""
        paper_directory = self.paper_directory()
        if not paper_directory.is_dir():
            return []
        return [p.name for p in paper_directory.rglob("*") if p.is_file()]

    async def _download_article(
        self,
        article: dict[str, Any],
        collection_files: list[str],
        state: EnvironmentState,
    ) -> pathlib.Path | str:
        """Save one article's PDF in the paper folder.

        Returns the PDF's path, or 'skipped' (already in the collection),
        'rejected' (too large or not a valid PDF) or 'failed' (download error).
        A saved file is added to collection_files, so a repeat is skipped too.
        """
        arxiv_id = str(article["arxiv_id"])
        pattern = arxiv_id_pattern(arxiv_id)
        if _arxiv_id_in_docs(pattern, state.docs) or any(
            pattern.search(name) for name in collection_files
        ):
            logger.info(f"arXiv: skip {arxiv_id}, already in the collection.")
            return "skipped"

        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", arxiv_id).strip("._")
        pdf_path = self.paper_directory() / f"{safe_id}.pdf"
        try:
            await self._fetch_pdf(arxiv_id, pdf_path)
        except ArxivPdfRejectedError as exc:
            logger.warning(f"arXiv: skip {arxiv_id}, {exc}.")
            return "rejected"
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.warning(f"Failed to download arXiv PDF {arxiv_id}: {exc!r}")
            return "failed"
        collection_files.append(pdf_path.name)
        return pdf_path

    async def _index_and_load(
        self, pdf_paths: list[pathlib.Path], state: EnvironmentState
    ) -> int:
        """Index the downloaded PDFs like any paper of the folder, then load them.

        The papers come into the session from the index, as paper_search loads
        them, so they have the same metadata and trust score as the other papers.
        Returns how many PDFs could not be indexed.
        """
        if not pdf_paths:
            return 0
        try:
            index = await get_directory_index(settings=self.settings, build=True)
            index_files = await index.index_files
        except Exception as exc:
            logger.warning(f"arXiv: could not update the paper index: {exc!r}")
            return len(pdf_paths)
        not_indexed = 0
        for pdf_path in pdf_paths:
            saved = (
                await index.get_saved_object(pdf_path.name)
                if index_files.get(pdf_path.name)
                not in {None, FAILED_DOCUMENT_ADD_ID}
                else None
            )
            if saved is None:
                logger.warning(f"arXiv: {pdf_path.name} could not be indexed.")
                not_indexed += 1
                continue
            await state.docs.aadd_texts(
                texts=saved.texts,
                doc=next(iter(saved.docs.values())),
                settings=self.settings,
            )
            logger.info(f"arXiv: indexed {pdf_path.name} and added it to the session.")
        return not_indexed

    def _not_needed_reason(self, state: EnvironmentState) -> str | None:
        """Why the agent should not search arXiv now, or None if it may.

        Phase 3: the agent called this tool at its first step, before looking at
        the papers it had, and downloaded papers it did not need. arXiv is for
        when the existing papers do not answer the question.
        """
        earlier_tools = set(chain.from_iterable(state.session.tool_history[:-1]))
        if PaperSearch.TOOL_FN_NAME not in earlier_tools:
            return (
                "Not searching arXiv yet: first search the existing papers with"
                f" {PaperSearch.TOOL_FN_NAME}."
            )
        if state.docs.docs and GatherEvidence.TOOL_FN_NAME not in earlier_tools:
            return (
                "Not searching arXiv yet: your papers may already answer this."
                f" First call {GatherEvidence.TOOL_FN_NAME} on the papers found;"
                " search arXiv only if that finds no relevant evidence."
            )
        relevant = [
            c for c in state.session.contexts if c.score >= ARXIV_MIN_EVIDENCE_SCORE
        ]
        if relevant:
            return (
                f"Not searching arXiv: your papers already gave {len(relevant)}"
                f" piece(s) of relevant evidence (relevance {ARXIV_MIN_EVIDENCE_SCORE}"
                "/10 or higher). Answer from them."
            )
        return None

    async def search_arxiv(self, query: str, state: EnvironmentState) -> str:
        """Search arXiv for papers on the question's topic and add relevant ones to the collection.

        Use this only when the existing papers do not answer the question: first
        search them with paper_search and gather evidence with gather_evidence,
        and call this tool only if no evidence of relevance 3/10 or higher was found.
        It searches arXiv at most once per question; a call made too early does not
        count, and says what to do first.

        Args:
            query: A few keywords naming the question's topic.
            state: Current agent state.

        Returns:
            A status string describing how many articles were found and added.
        """  # noqa: E501,W505
        if (reason := self._not_needed_reason(state)) is not None:
            logger.info(f"arXiv: {reason}")
            return f"{reason} {state.status}"
        return await self.run_search(query, state)

    async def run_search(self, query: str, state: EnvironmentState) -> str:
        """Search arXiv once per question; the fallbacks call this directly."""
        question_key = (str(state.session.id), state.session.question.strip())
        if question_key in self._searched_questions:
            return (
                "ArXiv was already searched for this question; not searching again."
                f" {ARXIV_CONTINUE_HINT} {state.status}"
            )
        self._searched_questions.add(question_key)

        text, query = query, await self._search_terms(query, state)
        logger.info(f"Starting arXiv search for {query!r} (from {text!r}).")
        try:
            total, articles = await search_arxiv(query, limit=self.search_count)
        except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
            logger.warning(f"Failed to search arXiv for {query!r}: {exc!r}")
            return (
                f"arXiv search failed ({str(exc) or type(exc).__name__}),"
                f" answer with the evidence you have. {state.status}"
            )
        logger.info(
            f"arXiv search for {query!r} returned {len(articles)} of {total} results."
        )
        if not articles:
            return (
                f"No arXiv articles found for {query!r}. {ARXIV_CONTINUE_HINT}"
                f" {state.status}"
            )

        selected = self._select_relevant(
            articles, await self._score_abstracts(articles, state)
        )
        self.paper_directory().mkdir(parents=True, exist_ok=True)
        collection_files = self._collection_file_names()
        outcomes = [
            await self._download_article(a, collection_files, state) for a in selected
        ]
        downloaded = [o for o in outcomes if isinstance(o, pathlib.Path)]
        not_indexed = await self._index_and_load(downloaded, state)

        message = self._report(query, total, articles, selected, outcomes, not_indexed)
        logger.info(message)
        return f"{message} {state.status}"

    def _report(
        self,
        query: str,
        total: int,
        articles: list[dict[str, Any]],
        selected: list[dict[str, Any]],
        outcomes: list[pathlib.Path | str],
        not_indexed: int,
    ) -> str:
        downloaded = sum(isinstance(o, pathlib.Path) for o in outcomes)
        added = downloaded - not_indexed
        message = (
            f"ArXiv search for {query!r}: found {len(articles)} of {total} total"
            f" result(s); {len(selected)} relevant enough to add (abstract relevance"
            f" {self.MIN_ABSTRACT_RELEVANCE}/10 or higher); downloaded"
            f" {downloaded} PDF(s) into the paper folder and added"
            f" {added} to the index; skipped"
            f" {outcomes.count('skipped')} already in the collection; skipped"
            f" {outcomes.count('rejected')} too large (over"
            f" {ARXIV_MAX_PDF_BYTES // (1024 * 1024)} MB) or not a valid PDF;"
            f" failed {outcomes.count('failed') + not_indexed}."
        )
        if not added:
            message += f" No new papers were added. {ARXIV_CONTINUE_HINT}"
        return message


class SearchPastAnswers(NamedTool):
    """Phase 3 new feature N1: reuse evidence from a saved answer to a close question.

    The matching rules are in paperqa.agents.answer_reuse. Registered only when
    agent.reuse_past_answers is on.
    """

    TOOL_FN_NAME = "search_past_answers"

    settings: Settings
    embedding_model: EmbeddingModel
    searched: bool = False

    async def search_past_answers(self, state: EnvironmentState) -> str:
        """
        Search the answers saved from earlier questions for one close to the current question.

        Call this tool once, first, before searching for papers.
        If a close past answer is found, its evidence is loaded and you can generate an answer right away.
        If that answer fails, or the question asks for more than the past answer covered, search for papers as usual.

        Args:
            state: Current state.

        Returns:
            String describing the closest past answer, whether its evidence was loaded, and the current status.
        """  # noqa: E501,W505
        if self.searched:
            return (
                "Past answers were already searched for this question; continue with"
                f" the other tools.\n\n{state.status}"
            )
        self.searched = True
        question = state.session.question
        logger.info(f"Searching past answers for {question!r}.")
        try:
            match = await self._find(question)
        except Exception as exc:  # A missing or broken answers index must not stop the agent
            logger.warning(f"Past answer search failed: {exc!r}")
            return (
                "Past answers could not be searched; search for papers instead."
                f"\n\n{state.status}"
            )
        message = self._describe(match, state)
        logger.info(message.split("\n", 1)[0])
        return f"{message}\n\n{state.status}"

    async def _find(self, question: str) -> answer_reuse.PastAnswerMatch | None:
        answers_index = SearchIndex(
            fields=[*SearchIndex.REQUIRED_FIELDS, "question"],
            index_name=self.settings.agent.answers_index_name,
            index_directory=self.settings.agent.index.index_directory,
            storage=SearchDocumentStorage.JSON_MODEL_DUMP,
        )
        if not await answers_index.count:
            return None
        paper_index = await get_directory_index(settings=self.settings, build=False)
        return await answer_reuse.find_past_answer(
            question,
            answers_index,
            set((await paper_index.index_files).keys()),
            self.embedding_model,
            self.settings.agent.past_answer_min_similarity,
        )

    @staticmethod
    def _describe(
        match: answer_reuse.PastAnswerMatch | None, state: EnvironmentState
    ) -> str:
        if match is None:
            return "No past answers match this question; search for papers as usual."
        if not match.reusable or not match.contexts:
            return (
                f"Closest past question: {match.question!r} (similarity"
                f" {match.similarity:.2f}), not reused because {match.reason}."
                " Search for papers as usual."
            )
        added = answer_reuse.load_evidence(state.session.contexts, match.contexts)
        papers = len({c.text.doc.dockey for c in match.contexts})
        return (
            f"Reused evidence from a past answer: {added} piece(s) of evidence from"
            f" {papers} paper(s), from the past question {match.question!r}"
            f" (similarity {match.similarity:.2f}). The past answer began:"
            f" {match.answer[:300]!r}. Generate an answer now from this evidence;"
            " search for papers only if the answer fails or the question asks for"
            " something the past answer did not cover."
        )


AVAILABLE_TOOL_NAME_TO_CLASS: dict[str, type[NamedTool]] = {
    cls.TOOL_FN_NAME: cls
    for _, cls in inspect.getmembers(
        sys.modules[__name__],
        predicate=lambda v: inspect.isclass(v)
        and issubclass(v, NamedTool)
        and v is not NamedTool,
    )
}


DEFAULT_TOOL_NAMES: list[str] = [
    name.strip()
    for name in os.environ.get("PAPERQA_DEFAULT_TOOL_NAMES", "").split(",")
    if name.strip()
] or [
    PaperSearch.TOOL_FN_NAME,
    GatherEvidence.TOOL_FN_NAME,
    GenerateAnswer.TOOL_FN_NAME,
    Reset.TOOL_FN_NAME,
    Complete.TOOL_FN_NAME,
]
