
"""
Pydantic schemas for Production RAG Service.

Assignment 07:
- Agentic web-search routing
- Separate document citations and web sources
- Web-search latency and routing metadata
- Backward compatibility with existing RAG responses
"""

from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl


class HealthResponse(BaseModel):
    """Response model for application health checks."""

    status: str
    service: str
    version: str


class QuestionRequest(BaseModel):
    """Validate an English or Roman Urdu question."""

    question: str = Field(
        min_length=1,
        max_length=2000,
        description="Question for the document/web-search agent",
        examples=[
            "How many annual leave days do employees get?",
            "What is the latest inflation rate in Pakistan?",
        ],
    )

    top_k: int = Field(
        default=5,
        ge=1,
        le=20,
    )

    threshold: float = Field(
        default=0.30,
        ge=0.0,
        le=1.0,
    )


class CitationResponse(BaseModel):
    """
    Citation to an uploaded document chunk.

    Web search results must never be placed here.
    """

    source_id: str
    chunk_id: str
    metadata: dict[str, Any]


class RetrievedChunkResponse(BaseModel):
    """Retrieved document chunk and similarity score."""

    id: str
    text: str
    metadata: dict[str, Any]
    similarity_score: float


class WebSourceResponse(BaseModel):
    """
    Source returned by the external web-search provider.

    Kept separate from document citations.
    """

    source_id: str
    title: str
    url: HttpUrl
    snippet: str = ""
    published_date: str | None = None


class QuestionResponse(BaseModel):
    """
    Agentic RAG response.

    Existing response fields remain unchanged so that
    current frontend and tests continue to work.

    New fields report web-search routing and evidence.
    """

    answer: str

    # Existing document evidence
    citations: list[CitationResponse]
    retrieved_count: int
    retrieved_chunks: list[RetrievedChunkResponse]

    # Assignment 07: external evidence
    web_sources: list[WebSourceResponse] = Field(
        default_factory=list
    )

    # Agent routing
    route: Literal[
        "documents",
        "web",
        "refusal",
    ] = "documents"

    web_search_used: bool = False

    routing_reason: str = ""

    # Time spent executing the web-search tool.
    web_search_latency_ms: float = Field(
        default=0.0,
        ge=0.0,
    )
