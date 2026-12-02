
"""
Production RAG Service
Assignment 07 - Agentic Web Search

Improved Tavily Web Search Service.

Features:
- Official-source preference
- Freshness-aware searches
- Official PyPI metadata for FastAPI versions
- General Tavily fallback
- Search-result validation
- Challenge-page filtering
- Duplicate URL removal
- Separate web citation IDs
- Search latency monitoring
- Secure handling of untrusted web content
"""

import os
import re
import time

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

from app.core.logger import AppLogger


load_dotenv()

logger = AppLogger.get_logger(__name__)

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
PYPI_FASTAPI_JSON_URL = "https://pypi.org/pypi/fastapi/json"

DEFAULT_TIMEOUT = 15.0
DEFAULT_MAX_RESULTS = 5
MAX_SNIPPET_LENGTH = 1800


class WebSearchError(Exception):
    """Raised when web search cannot complete."""


@dataclass
class WebSearchResult:
    """One validated external web source."""

    source_id: str
    title: str
    url: str
    snippet: str
    published_date: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_date": self.published_date,
        }


@dataclass
class WebSearchResponse:
    """Web evidence with measured search latency."""

    query: str

    sources: list[WebSearchResult] = field(
        default_factory=list
    )

    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "sources": [
                source.to_dict()
                for source in self.sources
            ],
            "latency_ms": round(self.latency_ms, 2),
        }


class TavilyWebSearchService:
    """
    Asynchronous web search.

    The routing agent decides when search is needed.
    This service retrieves and validates evidence.
    """

    OFFICIAL_SOURCE_RULES = [
        (
            r"\bpython\b",
            ["python.org"],
        ),
        (
            r"\bnode(?:\.js|js)?\b",
            ["nodejs.org"],
        ),
        (
            r"\bfastapi\b",
            [
                "pypi.org",
                "fastapi.tiangolo.com",
            ],
        ),
        (
            r"\bworld health organization\b"
            r"|\bwho director.general\b",
            ["who.int"],
        ),
        (
            r"\bpakistan\b.*\binflation\b"
            r"|\binflation\b.*\bpakistan\b",
            ["pbs.gov.pk"],
        ),
    ]

    FRESHNESS_TERMS = (
        "latest",
        "current",
        "newest",
        "most recent",
        "today",
        "this week",
        "this month",
        "right now",
        "up to date",
        "up-to-date",
        "as of now",
        "abhi",
        "filhal",
    )

    CHALLENGE_MARKERS = (
        "client challenge",
        "javascript is disabled in your browser",
        "noscript-container",
        "verify you are human",
        "checking your browser",
        "enable javascript and cookies",
        "access denied",
    )

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_results: int = DEFAULT_MAX_RESULTS,
    ) -> None:

        key = (
            api_key
            if api_key is not None
            else os.getenv("TAVILY_API_KEY", "")
        )

        self.api_key = str(key).strip()
        self.timeout = timeout
        self.max_results = max(
            1,
            min(int(max_results), 10),
        )

    @staticmethod
    def _valid_url(url: str) -> bool:
        """Accept only valid HTTP/HTTPS URLs."""

        if not isinstance(url, str):
            return False

        try:
            parsed = urlparse(url)

            return (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
            )

        except ValueError:
            return False

    @staticmethod
    def _clean_text(
        value: Any,
        limit: int,
    ) -> str:
        """Normalize untrusted external text."""

        if not isinstance(value, str):
            return ""

        return " ".join(value.split())[:limit]

    @classmethod
    def _official_domains(
        cls,
        query: str,
    ) -> list[str]:

        normalized = query.lower()

        for pattern, domains in cls.OFFICIAL_SOURCE_RULES:
            if re.search(pattern, normalized):
                return domains

        return []

    @classmethod
    def _needs_freshness(
        cls,
        query: str,
    ) -> bool:

        normalized = query.lower()

        return any(
            term in normalized
            for term in cls.FRESHNESS_TERMS
        )

    @staticmethod
    def _domain_matches(
        url: str,
        domain: str,
    ) -> bool:

        try:
            hostname = (
                urlparse(url).hostname or ""
            ).lower()

            domain = domain.lower()

            return (
                hostname == domain
                or hostname.endswith("." + domain)
            )

        except ValueError:
            return False

    @classmethod
    def _is_official(
        cls,
        url: str,
        domains: list[str],
    ) -> bool:

        return any(
            cls._domain_matches(url, domain)
            for domain in domains
        )

    @classmethod
    def _is_challenge_page(
        cls,
        title: str,
        snippet: str,
    ) -> bool:
        """Reject obvious anti-bot and error pages."""

        text = f"{title} {snippet}".lower()

        return any(
            marker in text
            for marker in cls.CHALLENGE_MARKERS
        )

    @staticmethod
    def _is_fastapi_version_query(
        query: str,
    ) -> bool:
        """
        Recognize FastAPI package-version requests.

        Do not redirect unrelated FastAPI questions
        to the PyPI package metadata endpoint.
        """

        normalized = query.lower()

        if not re.search(r"\bfastapi\b", normalized):
            return False

        version_terms = (
            "version",
            "release",
            "latest",
            "newest",
            "pypi",
        )

        return any(
            term in normalized
            for term in version_terms
        )

    @staticmethod
    async def _get_fastapi_pypi_source(
        client: httpx.AsyncClient,
    ) -> WebSearchResult | None:
        """
        Retrieve FastAPI release information directly
        from the official PyPI JSON API.

        Only ordinary numeric stable version strings
        are accepted. Prereleases are not reported
        as stable releases.

        Returns None on validation or request failure.
        """

        try:
            response = await client.get(
                PYPI_FASTAPI_JSON_URL,
                headers={
                    "Accept": "application/json",
                },
            )

            response.raise_for_status()

            payload = response.json()

            if not isinstance(payload, dict):
                return None

            info = payload.get("info", {})

            if not isinstance(info, dict):
                return None

            package_name = info.get("name")
            version = info.get("version")

            if (
                not isinstance(package_name, str)
                or package_name.lower() != "fastapi"
                or not isinstance(version, str)
            ):
                return None

            # Restrict accepted versions to stable,
            # numeric public release identifiers.
            if not re.fullmatch(
                r"\d+(?:\.\d+){1,3}",
                version,
            ):
                return None

            releases = payload.get("releases", {})

            if (
                isinstance(releases, dict)
                and releases
            ):
                files = releases.get(version, [])

                if not isinstance(files, list) or not files:
                    return None

                # Do not present a release as current
                # when all its published files are yanked.
                if all(
                    isinstance(item, dict)
                    and item.get("yanked", False)
                    for item in files
                ):
                    return None

            logger.info(
                "Official FastAPI PyPI metadata retrieved"
            )

            return WebSearchResult(
                source_id="W1",
                title=(
                    "FastAPI - Official PyPI Package Release"
                ),
                url=(
                    "https://pypi.org/project/"
                    f"fastapi/{version}/"
                ),
                snippet=(
                    "The official PyPI JSON package "
                    "metadata identifies FastAPI version "
                    f"{version} as the currently reported "
                    "package release. The version was "
                    "retrieved from the official PyPI "
                    "package metadata API at "
                    "https://pypi.org/pypi/fastapi/json. "
                    "This is the stable numeric version "
                    "reported by the package metadata."
                ),
                published_date=None,
            )

        except (
            httpx.HTTPError,
            ValueError,
            TypeError,
        ):
            logger.warning(
                "Official FastAPI PyPI metadata "
                "could not be retrieved"
            )

            return None

    def _parse_sources(
        self,
        payload: dict[str, Any],
        preferred_domains: list[str] | None = None,
    ) -> list[WebSearchResult]:
        """Validate, filter and rank search results."""

        raw_results = payload.get("results", [])

        if not isinstance(raw_results, list):
            return []

        preferred_domains = preferred_domains or []

        candidates = []
        seen_urls = set()

        for item in raw_results:

            if not isinstance(item, dict):
                continue

            url = item.get("url", "")

            if not self._valid_url(url):
                continue

            normalized_url = url.rstrip("/")

            if normalized_url in seen_urls:
                continue

            title = self._clean_text(
                item.get("title", ""),
                250,
            )

            snippet = self._clean_text(
                item.get("content", ""),
                MAX_SNIPPET_LENGTH,
            )

            if not title or not snippet:
                continue

            if self._is_challenge_page(
                title,
                snippet,
            ):
                continue

            published_date = item.get(
                "published_date"
            )

            if not isinstance(published_date, str):
                published_date = None
            else:
                published_date = (
                    published_date.strip()[:50]
                )

            try:
                relevance = float(
                    item.get("score") or 0.0
                )
            except (TypeError, ValueError):
                relevance = 0.0

            official = self._is_official(
                url,
                preferred_domains,
            )

            candidates.append({
                "title": title,
                "url": url,
                "snippet": snippet,
                "published_date": published_date,
                "official": official,
                "relevance": relevance,
            })

            seen_urls.add(normalized_url)

        candidates.sort(
            key=lambda item: (
                item["official"],
                item["relevance"],
            ),
            reverse=True,
        )

        sources = []

        for item in candidates[:self.max_results]:

            sources.append(
                WebSearchResult(
                    source_id=f"W{len(sources) + 1}",
                    title=item["title"],
                    url=item["url"],
                    snippet=item["snippet"],
                    published_date=item["published_date"],
                )
            )

        return sources

    async def _request_search(
        self,
        client: httpx.AsyncClient,
        query: str,
        domains: list[str] | None = None,
        freshness: bool = False,
    ) -> dict[str, Any]:
        """Execute one Tavily search request."""

        payload = {
            "query": query,
            "search_depth": "basic",
            "max_results": min(
                self.max_results + 3,
                10,
            ),
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        }

        if domains:
            payload["include_domains"] = domains

        if freshness and not domains:
            payload["time_range"] = "year"

        response = await client.post(
            TAVILY_SEARCH_URL,
            headers={
                "Authorization": (
                    f"Bearer {self.api_key}"
                ),
                "Content-Type": "application/json",
            },
            json=payload,
        )

        response.raise_for_status()

        result = response.json()

        if not isinstance(result, dict):
            raise WebSearchError(
                "Invalid Tavily response."
            )

        return result

    async def search(
        self,
        query: str,
    ) -> WebSearchResponse:
        """
        Search for grounded web evidence.

        FastAPI version requests first use official
        PyPI JSON metadata.

        Other searches continue using Tavily.
        """

        if not isinstance(query, str):
            raise ValueError(
                "Search query must be text."
            )

        clean_query = query.strip()[:400]

        if not clean_query:
            raise ValueError(
                "Search query cannot be empty."
            )

        preferred_domains = self._official_domains(
            clean_query
        )

        freshness = self._needs_freshness(
            clean_query
        )

        search_query = clean_query

        if freshness:
            current_year = date.today().year

            if str(current_year) not in search_query:
                search_query = (
                    f"{clean_query} {current_year}"
                )

        started = time.perf_counter()

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=False,
            ) as client:

                # ------------------------------------
                # FastAPI official metadata lookup
                # ------------------------------------

                if self._is_fastapi_version_query(
                    clean_query
                ):

                    official_source = (
                        await self._get_fastapi_pypi_source(
                            client
                        )
                    )

                    if official_source is not None:

                        latency_ms = (
                            time.perf_counter()
                            - started
                        ) * 1000

                        logger.info(
                            "FastAPI version retrieved "
                            "from official PyPI metadata | "
                            "latency_ms=%.2f",
                            latency_ms,
                        )

                        return WebSearchResponse(
                            query=clean_query,
                            sources=[official_source],
                            latency_ms=round(
                                latency_ms,
                                2,
                            ),
                        )

                    logger.warning(
                        "FastAPI metadata lookup failed; "
                        "using Tavily fallback"
                    )

                # ------------------------------------
                # Tavily search
                # ------------------------------------

                if not self.api_key:
                    raise WebSearchError(
                        "TAVILY_API_KEY is not configured."
                    )

                if preferred_domains:

                    payload = await self._request_search(
                        client=client,
                        query=search_query,
                        domains=preferred_domains,
                        freshness=freshness,
                    )

                    sources = self._parse_sources(
                        payload,
                        preferred_domains,
                    )

                    if not sources:

                        logger.info(
                            "Official search returned no "
                            "usable results; trying "
                            "general web search"
                        )

                        payload = (
                            await self._request_search(
                                client=client,
                                query=search_query,
                                freshness=freshness,
                            )
                        )

                        sources = self._parse_sources(
                            payload,
                            preferred_domains,
                        )

                else:

                    payload = await self._request_search(
                        client=client,
                        query=search_query,
                        freshness=freshness,
                    )

                    sources = self._parse_sources(
                        payload
                    )

        except httpx.TimeoutException as exc:

            logger.warning(
                "Web search timed out"
            )

            raise WebSearchError(
                "Web search timed out."
            ) from exc

        except httpx.HTTPStatusError as exc:

            logger.warning(
                "Web search provider returned HTTP %s",
                exc.response.status_code,
            )

            raise WebSearchError(
                "Web search provider returned an error."
            ) from exc

        except httpx.RequestError as exc:

            logger.warning(
                "Web search connection failed"
            )

            raise WebSearchError(
                "Web search is temporarily unavailable."
            ) from exc

        except ValueError as exc:

            logger.warning(
                "Web search response parsing failed"
            )

            raise WebSearchError(
                "Invalid web search response."
            ) from exc

        latency_ms = (
            time.perf_counter() - started
        ) * 1000

        logger.info(
            "Web search completed | "
            "sources=%d | latency_ms=%.2f | "
            "official_preference=%s | freshness=%s",
            len(sources),
            latency_ms,
            bool(preferred_domains),
            freshness,
        )

        return WebSearchResponse(
            query=clean_query,
            sources=sources,
            latency_ms=round(latency_ms, 2),
        )
