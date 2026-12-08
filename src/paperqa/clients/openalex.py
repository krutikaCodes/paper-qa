from __future__ import annotations

import logging
import os
from collections.abc import Collection, Iterable
from datetime import datetime
from functools import cache
from typing import Any, cast
from urllib.parse import quote

import httpx
from tenacity import (
    AsyncRetrying,
    before_sleep_log,
    retry_if_exception,
    stop_after_attempt,
)

from paperqa.types import DocDetails
from paperqa.utils import BIBTEX_MAPPING, mutate_acute_accents, strings_similarity

from .client_models import DOIOrTitleBasedProvider, DOIQuery, TitleAuthorQuery
from .exceptions import DOINotFoundError

OPENALEX_HOST = "api.openalex.org"
OPENALEX_BASE_URL = f"https://{OPENALEX_HOST}"
OPENALEX_API_REQUEST_TIMEOUT = float(
    os.environ.get("OPENALEX_API_REQUEST_TIMEOUT", "10.0")
)  # seconds

logger = logging.getLogger(__name__)


# author_name will be FamilyName, GivenName Middle initial. (if available)
# there is no standalone "FamilyName" or "GivenName" fields
# this manually constructs the name into the format the other clients use
def reformat_name(name: str) -> str:
    if "," not in name:
        return name
    family, given_names = (x.strip() for x in name.split(",", maxsplit=1))
    # Return the reformatted name
    return f"{given_names} {family}"


@cache
def get_openalex_mailto() -> str | None:
    """Get the OpenAlex mailto address, if available."""
    mailto_address = os.getenv("OPENALEX_MAILTO")
    if mailto_address is None:
        logger.warning(
            "OPENALEX_MAILTO environment variable not set."
            " your request may be deprioritized by OpenAlex."
        )
    return mailto_address


@cache
def get_openalex_api_key() -> str | None:
    """
    Get the OpenAlex API key from 'OPENALEX_API_KEY' if available, for premium features.

    SEE: https://github.com/ourresearch/openalex-api-tutorials/blob/main/notebooks/getting-started/premium.ipynb
    """
    return os.getenv("OPENALEX_API_KEY")


# PaperQA's field names (as used for Crossref/Semantic Scholar, e.g. by the index
# builder's fields=["title", "author", "journal", "year"]) -> OpenAlex "select" names.
# OpenAlex answers HTTP 400 to any name it doesn't know, e.g. "author" or "journal".
OPENALEX_FIELD_MAPPING: dict[str, tuple[str, ...]] = {
    "author": ("authorships",),
    "authors": ("authorships",),
    # "locations": all venues of the work, used for its source quality (E2)
    "journal": ("primary_location", "locations"),
    "publisher": ("primary_location",),
    "issn": ("primary_location",),
    "year": ("publication_year", "publication_date"),
    "publication_date": ("publication_year", "publication_date"),
    "citation_count": ("cited_by_count",),
    "volume": ("biblio",),
    "issue": ("biblio",),
    "pages": ("biblio",),
    "url": ("doi",),
    "pdf_url": ("best_oa_location",),
    "license": ("best_oa_location",),
    "bibtex_type": ("type",),
    "institutions": ("authorships",),
    "countries": ("authorships",),
}
# Always selected: cheap, and needed to match the paper and for its citation count
# is_retracted: Phase 2 enhancement 2 (retracted papers get trust score 0)
OPENALEX_BASE_SELECT_FIELDS = ("doi", "title", "cited_by_count", "type", "is_retracted")


def to_openalex_select_fields(fields: Collection[str]) -> list[str]:
    """Translate requested field names into OpenAlex 'select' field names.

    Names without a mapping (e.g. 'open_access') are assumed to be OpenAlex names,
    and if every name is an OpenAlex name the request is left unchanged.
    """
    if not any(field in OPENALEX_FIELD_MAPPING for field in fields):
        return list(fields)
    selected = dict.fromkeys(OPENALEX_BASE_SELECT_FIELDS)
    for field in fields:
        for name in OPENALEX_FIELD_MAPPING.get(field, (field,)):
            selected[name] = None
    return list(selected)


async def _get_openalex_json(
    client: httpx.AsyncClient, url: str, params: dict[str, str]
) -> dict[str, Any]:
    """One OpenAlex request, retried on timeouts and server errors."""
    api_key = get_openalex_api_key()
    headers = {"api_key": api_key} if api_key else {}
    try:
        # Seen on 11/4/2025 with OpenAlex and both a client-level timeout of 15-sec
        # and API request timeout of 15-sec, we repeatedly saw httpx.ConnectTimeout
        # being thrown for DOIs 10.1046/j.1365-2699.2003.00795 and 10.2147/cia.s3785,
        # even with up to 3 retries
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(
                lambda exc: (
                    isinstance(exc, httpx.ReadTimeout)
                    or (
                        isinstance(exc, httpx.HTTPStatusError)
                        and exc.response.status_code
                        == httpx.codes.INTERNAL_SERVER_ERROR
                    )
                )
            ),
            before_sleep=before_sleep_log(logger, logging.WARNING),
            stop=stop_after_attempt(3),
        ):
            with attempt:
                response = await client.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=OPENALEX_API_REQUEST_TIMEOUT,
                )
                response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if response.status_code == httpx.codes.NOT_FOUND:
            raise DOINotFoundError(
                f"Could not find paper given DOI/title,"
                f" response text was {response.text!r}."
            ) from exc
        raise  # Can get 429'd by OpenAlex

    response_data = response.json()
    if response_data.get("status") == "failed":
        raise DOINotFoundError("OpenAlex API returned a failed status for the query.")
    return response_data


async def _search_openalex_title(
    client: httpx.AsyncClient,
    title: str,
    params: dict[str, str],
    title_similarity_threshold: float,
) -> dict[str, Any]:
    """Find a work by title, including a retracted one.

    Phase 3: OpenAlex leaves retracted works out of a search unless the filter asks
    for them (seen 2026-12-06: "title.search:<exact title>" returned 0 results for
    the retracted arXiv 2306.08997). So when the plain search finds no work with a
    matching title, search again among retracted works only; without this, every
    retracted paper got no metadata, and so no retraction status.
    """
    for retracted_filter in ("", "is_retracted:true,"):
        data = await _get_openalex_json(
            client,
            f"{OPENALEX_BASE_URL}/works",
            params | {"filter": f"{retracted_filter}title.search:{title}"},
        )
        results = data.get("results") or []
        if (
            results
            and strings_similarity(results[0].get("title") or "", title)
            >= title_similarity_threshold
        ):
            return results[0]
    raise DOINotFoundError(f"OpenAlex results did not match for title {title!r}.")


PUBLISHED_SOURCE_TYPES = "conference|journal"


async def _with_published_venue(
    client: httpx.AsyncClient,
    work: dict[str, Any],
    params: dict[str, str],
    title_similarity_threshold: float,
) -> dict[str, Any]:
    """Give a work found only as a preprint the venue of its published version.

    Phase 3: OpenAlex often keeps a paper's arXiv preprint and its published
    version as two works, and a title or arXiv DOI lookup finds the preprint
    (seen 2026-12-06: RAG matched arXiv, not NeurIPS; BERT matched arXiv, not
    NAACL). Its venue was then unknown, so it scored like an unrated venue. When
    the work has no venue with a known quality, look for the same title at a
    journal or conference and take that version's venue, and the higher of the
    two citation counts (they are counted separately; adding them could count a
    citation twice). The work's DOI and other fields are kept.
    """
    title = work.get("title")
    if (
        not title
        or "primary_location" not in work  # venue not requested
        or _openalex_source_quality(work) is not None
    ):
        return work
    try:
        data = await _get_openalex_json(
            client,
            f"{OPENALEX_BASE_URL}/works",
            params
            | {
                "filter": (
                    f"title.search:{title},"
                    f"primary_location.source.type:{PUBLISHED_SOURCE_TYPES}"
                ),
                "select": "title,primary_location,locations,cited_by_count",
            },
        )
    except Exception as exc:  # Optional: a failed lookup keeps the preprint's data
        logger.warning(f"OpenAlex published-version lookup failed: {exc!r}")
        return work
    published = next(
        (
            result
            for result in data.get("results") or []
            if strings_similarity(result.get("title") or "", title)
            >= title_similarity_threshold
        ),
        None,
    )
    if published is None:
        return work
    citations = [
        count
        for count in (work.get("cited_by_count"), published.get("cited_by_count"))
        if count is not None
    ]
    return work | {
        "primary_location": published.get("primary_location"),
        "locations": published.get("locations") or work.get("locations"),
        "cited_by_count": max(citations, default=None),
    }


async def get_doc_details_from_openalex(
    client: httpx.AsyncClient,
    doi: str | None = None,
    title: str | None = None,
    fields: Collection[str] | None = None,
    title_similarity_threshold: float = 0.75,
) -> DocDetails | None:
    """Get paper details from OpenAlex given a DOI or paper title.

    Args:
        client: Async HTTP client for any requests.
        doi: The DOI of the paper.
        title: The title of the paper.
        fields: Specific fields to include in the request.
        title_similarity_threshold: The threshold for title similarity.

    Returns:
        The details of the document if found, otherwise None.

    Raises:
        ValueError: If neither DOI nor title is provided.
        DOINotFoundError: If the paper cannot be found.
    """
    if doi is title is None:
        raise ValueError("Either a DOI or title must be provided.")

    mailto = get_openalex_mailto()
    params = {"mailto": mailto} if mailto else {}
    if fields:
        params["select"] = ",".join(to_openalex_select_fields(fields))

    if doi:
        # this looks wrong but it's now
        # will compile to a relative url similar to:
        # https://api.openalex.org/works/https://doi.org/10.7717/peerj.4375
        results_data = await _get_openalex_json(
            client,
            f"{OPENALEX_BASE_URL}/works/https://doi.org/{quote(doi, safe='')}",
            params,
        )
    else:
        results_data = await _search_openalex_title(
            client, cast("str", title), params, title_similarity_threshold
        )
    results_data = await _with_published_venue(
        client, results_data, params, title_similarity_threshold
    )

    # openalex keeps the DOI prefix on (we remove)
    if results_data.get("doi"):
        results_data["doi"] = results_data["doi"].removeprefix("https://doi.org/")

    if doi and results_data.get("doi") != doi:
        raise DOINotFoundError(f"DOI {doi!r} not found in OpenAlex.")

    return parse_openalex_to_doc_details(results_data)


AFFILIATION_AUTHOR_LIMIT = 3  # Phase 2: look at the first 3 authors only


def get_first_author_affiliations(
    authorships: list[dict[str, Any] | None] | None,
    max_authors: int = AFFILIATION_AUTHOR_LIMIT,
) -> tuple[list[str] | None, list[str] | None]:
    """Get the distinct institutions and countries of the first few authors.

    Args:
        authorships: The 'authorships' list of an OpenAlex work.
        max_authors: How many authors (from the start of the list) to look at.

    Returns:
        Two lists, institution names and ISO country codes, without duplicates and
            in order of appearance. Each is None if OpenAlex had no such data.
    """
    # dicts keep the first-seen order and drop duplicates
    institutions: dict[str, None] = {}
    countries: dict[str, None] = {}
    for authorship in filter(None, (authorships or [])[:max_authors]):
        insts = [inst or {} for inst in authorship.get("institutions") or []]
        names = _non_empty(i.get("display_name") for i in insts)
        institutions.update(dict.fromkeys(names))
        codes = _non_empty(i.get("country_code") for i in insts)
        countries.update(dict.fromkeys(codes))
        # Some authors have countries but no institutions listed
        countries.update(dict.fromkeys(_non_empty(authorship.get("countries") or [])))
    return list(institutions) or None, list(countries) or None


def _non_empty(values: Iterable[Any]) -> list[Any]:
    return [value for value in values if value]


def _source_quality_from_openalex_source(source: dict[str, Any]) -> int | None:
    if source.get("is_core") is True:
        return 3
    if source.get("is_in_doaj") is True:
        return 2
    if source.get("type") in {"journal", "conference", "book series"}:
        return 1
    return None


def _openalex_source_quality(work: dict[str, Any]) -> int | None:
    sources: list[dict[str, Any]] = []
    primary_location = work.get("primary_location")
    if isinstance(primary_location, dict):
        primary_source = primary_location.get("source")
        if isinstance(primary_source, dict):
            sources.append(primary_source)
    for location in work.get("locations") or []:
        if isinstance(location, dict) and isinstance(location.get("source"), dict):
            sources.append(location["source"])

    qualities = [
        quality
        for source in sources
        if (quality := _source_quality_from_openalex_source(source)) is not None
    ]
    return max(qualities, default=None)


def parse_openalex_to_doc_details(message: dict[str, Any]) -> DocDetails:
    """Parse OpenAlex API response to DocDetails.

    Args:
        message: The OpenAlex API response message.

    Returns:
        Parsed document details.
    """
    raw_author_names = [
        authorship.get("raw_author_name", "")
        for authorship in message.get("authorships") or []  # Handle None authorships
        if authorship
    ]
    sanitized_authors = [
        mutate_acute_accents(text=reformat_name(author), replace=True)
        for author in raw_author_names
    ]

    primary_location = message.get("primary_location") or {}
    source = primary_location.get("source") or {}

    publisher = source.get("host_organization_name", None)
    journal = source.get("display_name", None)
    issn = source.get("issn_l", None)
    volume = message.get("biblio", {}).get("volume", None)
    issue = message.get("biblio", {}).get("issue", None)
    pages = message.get("biblio", {}).get("last_page", None)
    doi = message.get("doi")
    title = message.get("title")
    citation_count = message.get("cited_by_count")
    publication_year = message.get("publication_year")
    source_quality = _openalex_source_quality(message)
    is_retracted = message.get("is_retracted")  # True/False, None if not selected

    best_oa_location = message.get("best_oa_location") or {}
    pdf_url = best_oa_location.get("pdf_url", None)
    oa_license = best_oa_location.get("license", None)

    publication_date_str = message.get("publication_date", "")
    try:
        publication_date = (
            datetime.fromisoformat(publication_date_str)
            if publication_date_str
            else None
        )
    except ValueError:
        publication_date = None

    bibtex_type = BIBTEX_MAPPING.get(message.get("type") or "other", "misc")
    institutions, countries = get_first_author_affiliations(message.get("authorships"))

    return DocDetails(
        key=None,
        bibtex_type=bibtex_type,
        bibtex=None,
        authors=sanitized_authors,
        publication_date=publication_date,
        year=publication_year,
        volume=volume,
        issue=issue,
        publisher=publisher,
        issn=issn,
        pages=pages,
        journal=journal,
        url=doi,
        title=title,
        citation_count=citation_count,
        source_quality=source_quality,
        doi=doi,
        license=oa_license,
        pdf_url=pdf_url,
        is_retracted=is_retracted,
        institutions=institutions,
        countries=countries,
        other=message,
    )


class OpenAlexProvider(DOIOrTitleBasedProvider):
    """An open source provider of scholarly documents.

    Includes information on work, researchers, institutions, journals,
    and research topics.
    """

    async def get_doc_details(
        self, doi: str, client: httpx.AsyncClient, fields: Collection[str] | None = None
    ) -> DocDetails | None:
        """Get document details by DOI.

        Args:
            doi: The DOI of the document.
            client: Async HTTP client for any requests.
            fields: Specific fields to include in the request.

        Returns:
            The document details if found, otherwise None.
        """
        return await get_doc_details_from_openalex(
            doi=doi, client=client, fields=fields
        )

    async def search_by_title(
        self,
        query: str,
        client: httpx.AsyncClient,
        title_similarity_threshold: float = 0.75,
        fields: Collection[str] | None = None,
    ) -> DocDetails | None:
        """Search for document details by title.

        Args:
            query: The title query for the document.
            client: Async HTTP client for any requests.
            title_similarity_threshold: Threshold for title similarity.
            fields: Specific fields to include in the request.

        Returns:
            The document details if found, otherwise None.
        """
        return await get_doc_details_from_openalex(
            title=query,
            client=client,
            title_similarity_threshold=title_similarity_threshold,
            fields=fields,
        )

    async def _query(self, query: TitleAuthorQuery | DOIQuery) -> DocDetails | None:
        """Query the OpenAlex API via the provided DOI or title.

        Args:
            query: The query containing either a DOI or title.
                    DOI is prioritized over title.

        Returns:
            The document details if found, otherwise None.
        """
        if isinstance(query, DOIQuery):
            return await self.get_doc_details(
                doi=query.doi, client=query.client, fields=query.fields
            )
        return await self.search_by_title(
            query=query.title,
            client=query.client,
            title_similarity_threshold=query.title_similarity_threshold,
            fields=query.fields,
        )
