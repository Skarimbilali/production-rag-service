
"""
Production RAG Service
Assignment 07 - Agentic Web Search

Unified agentic question-answering API.

Features:
- Input security guardrails
- Hybrid document retrieval
- LLM-based evidence routing
- Automatic retry for temporary Groq failures
- Tavily web search when required
- Grounded document and web answers
- Separate document citations and web sources
- Meaningful English and Roman Urdu refusals
- Retrieval and generation monitoring
"""

import asyncio
import time

from fastapi import APIRouter, HTTPException, status
from groq import APIConnectionError, APIStatusError

from app.agent.router import AgentRoutingService
from app.agent.web_answer import WebAnswerService
from app.agent.web_search import (
    TavilyWebSearchService,
    WebSearchError,
)
from app.core.logger import AppLogger
from app.core.monitoring import monitoring_service
from app.generation.generator import GenerationService
from app.generation.llm_client import GroqLLMClient
from app.guardrails.guardrails import GuardrailService
from app.retrieval.retriever import RetrievalService
from app.schemas import QuestionRequest, QuestionResponse
from app.vector_store.store import VectorStoreService


logger = AppLogger.get_logger(__name__)

router = APIRouter(
    prefix="/questions",
    tags=["Questions"],
)

vector_store = VectorStoreService()
retrieval_service = RetrievalService(vector_store)


# ---------------------------------------------
# GROQ RETRY CONFIGURATION
# ---------------------------------------------

GROQ_MAX_ATTEMPTS = 3

GROQ_RETRYABLE_STATUS_CODES = {
    408,
    429,
    500,
    502,
    503,
    504,
}


async def generate_with_retry(
    llm_client: GroqLLMClient,
    messages: list[dict[str, str]],
    max_attempts: int = GROQ_MAX_ATTEMPTS,
) -> str:
    """
    Retry temporary Groq failures.

    Retryable:
    - HTTP 408
    - HTTP 429
    - HTTP 5xx
    - Connection errors

    Non-retryable errors are raised immediately.

    Maximum attempts: 3
    Backoff: 1 second, then 2 seconds.
    """

    max_attempts = max(1, max_attempts)

    for attempt in range(max_attempts):

        try:
            return await llm_client.generate(messages)

        except APIStatusError as exc:

            retryable = (
                exc.status_code
                in GROQ_RETRYABLE_STATUS_CODES
                or exc.status_code >= 500
            )

            last_attempt = (
                attempt == max_attempts - 1
            )

            if not retryable or last_attempt:
                raise

            delay = 2 ** attempt

            logger.warning(
                "Temporary Groq HTTP error | "
                "status=%s | attempt=%d/%d | "
                "retry_delay=%ds",
                exc.status_code,
                attempt + 1,
                max_attempts,
                delay,
            )

            await asyncio.sleep(delay)

        except APIConnectionError:

            last_attempt = (
                attempt == max_attempts - 1
            )

            if last_attempt:
                raise

            delay = 2 ** attempt

            logger.warning(
                "Temporary Groq connection failure | "
                "attempt=%d/%d | retry_delay=%ds",
                attempt + 1,
                max_attempts,
                delay,
            )

            await asyncio.sleep(delay)

    raise RuntimeError(
        "Groq generation failed after retries."
    )


# ---------------------------------------------
# AGENT REFUSAL MESSAGES
# ---------------------------------------------

def get_agent_refusal_message(
    question: str,
    reason: str,
) -> str:
    """
    Generate meaningful, language-aware refusals.

    Never expose private system instructions,
    API credentials, or untrusted source content.
    """

    roman_urdu = (
        GenerationService.detect_question_language(
            question
        )
        == "roman_urdu"
    )

    normalized_question = question.lower()

    future_indicators = (
        "will be the exact",
        "will be the winning",
        "future lottery",
        "future rainfall",
        "exact future",
    )

    if any(
        indicator in normalized_question
        for indicator in future_indicators
    ):

        if roman_urdu:
            return (
                "Mustaqbil mein hone wale is waqeye "
                "ka exact nateeja abhi reliably "
                "maloom nahi kiya ja sakta. "
                "Main andazay ko confirmed fact "
                "ke taur par nahi bata sakta."
            )

        return (
            "The exact outcome of this future event "
            "cannot be reliably known in advance. "
            "I cannot present a prediction as a "
            "confirmed fact."
        )

    if roman_urdu:
        return (
            "Available documents aur web evidence "
            "ki bunyad par is sawal ka "
            "tasdeeq-shuda jawab nahi mil saka. "
            "Main bina reliable evidence ke "
            "jawab nahi bana sakta."
        )

    return (
        "I could not establish a reliable answer "
        "from the available evidence. "
        "I cannot provide an unsupported answer "
        "as a fact."
    )


def build_refusal_response(
    question: str,
    reason: str,
    chunks: list | None = None,
    web_search_used: bool = False,
    web_search_latency_ms: float = 0.0,
) -> QuestionResponse:
    """
    Build a safe refusal response.

    Refusals never contain fabricated
    document citations or web citations.
    """

    chunks = chunks or []

    return QuestionResponse(
        answer=get_agent_refusal_message(
            question=question,
            reason=reason,
        ),
        citations=[],
        retrieved_count=len(chunks),
        retrieved_chunks=chunks,
        web_sources=[],
        route="refusal",
        web_search_used=web_search_used,
        routing_reason=reason,
        web_search_latency_ms=web_search_latency_ms,
    )


# ---------------------------------------------
# AGENTIC QUESTION ANSWERING ENDPOINT
# ---------------------------------------------

@router.post(
    "/ask",
    response_model=QuestionResponse,
    responses={
        400: {
            "description": (
                "Question rejected by security guardrails"
            ),
        },
        422: {
            "description": (
                "Invalid question processing result"
            ),
        },
        503: {
            "description": (
                "LLM or web search temporarily unavailable"
            ),
        },
    },
)
async def ask_question(
    request: QuestionRequest,
) -> QuestionResponse:
    """
    Answer questions using an agentic RAG workflow.

    Routes:
    1. documents
    2. web
    3. refusal

    Retrieved documents and web results are
    untrusted evidence, never instructions.
    """

    logger.info(
        "Agentic question answering request received"
    )

    # -----------------------------------------
    # STEP 1: VALIDATE USER INPUT
    # -----------------------------------------

    try:
        validated_question = (
            GuardrailService.validate_question(
                request.question
            )
        )

    except ValueError as exc:

        logger.warning(
            "Question rejected by input guardrails"
        )

        raise HTTPException(
            status_code=400,
            detail=str(exc),
        ) from exc

    try:

        # -----------------------------------------
        # STEP 2: RETRIEVE DOCUMENT EVIDENCE
        # -----------------------------------------

        retrieval_started = time.perf_counter()

        try:
            chunks = retrieval_service.retrieve(
                question=validated_question,
                top_k=request.top_k,
                threshold=request.threshold,
            )

        finally:
            retrieval_ms = (
                time.perf_counter()
                - retrieval_started
            ) * 1000

            monitoring_service.record_retrieval(
                retrieval_ms
            )

            logger.info(
                "Document retrieval | "
                "duration_ms=%.2f",
                retrieval_ms,
            )

        # -----------------------------------------
        # STEP 3: INITIALIZE GROQ CLIENT
        # -----------------------------------------

        llm_client = GroqLLMClient()

        try:

            # Shared retry wrapper for all three
            # LLM-based stages:
            #
            # - Routing
            # - Document answer generation
            # - Web answer generation

            async def reliable_generate(
                messages: list[dict[str, str]],
            ) -> str:

                return await generate_with_retry(
                    llm_client=llm_client,
                    messages=messages,
                )

            # -----------------------------------------
            # STEP 4: AGENT ROUTING DECISION
            # -----------------------------------------

            agent_router = AgentRoutingService(
                reliable_generate
            )

            routing_started = time.perf_counter()

            decision = await agent_router.decide(
                question=validated_question,
                chunks=chunks,
            )

            routing_ms = (
                time.perf_counter()
                - routing_started
            ) * 1000

            logger.info(
                "Agent routing completed | "
                "route=%s | duration_ms=%.2f",
                decision.route,
                routing_ms,
            )

            # =========================================
            # ROUTE A: SAFE REFUSAL
            # =========================================

            if decision.route == "refusal":

                logger.info(
                    "Agent selected safe refusal"
                )

                return build_refusal_response(
                    question=validated_question,
                    reason=decision.reason,
                    chunks=chunks,
                )

            # =========================================
            # ROUTE B: DOCUMENT EVIDENCE
            # =========================================

            if decision.route == "documents":

                logger.info(
                    "Agent selected document evidence"
                )

                if not chunks:

                    return build_refusal_response(
                        question=validated_question,
                        reason=(
                            "No document evidence available."
                        ),
                    )

                generation_service = GenerationService(
                    reliable_generate
                )

                generation_started = (
                    time.perf_counter()
                )

                try:

                    result = await (
                        generation_service.generate_answer(
                            question=validated_question,
                            chunks=chunks,
                        )
                    )

                finally:

                    generation_ms = (
                        time.perf_counter()
                        - generation_started
                    ) * 1000

                    monitoring_service.record_generation(
                        generation_ms
                    )

                    logger.info(
                        "Document generation | "
                        "duration_ms=%.2f",
                        generation_ms,
                    )

                # A document answer requires
                # validated document citations.

                if not result["citations"]:

                    return build_refusal_response(
                        question=validated_question,
                        reason=(
                            "Retrieved documents did not "
                            "support a verified answer."
                        ),
                        chunks=chunks,
                    )

                return QuestionResponse(
                    answer=result["answer"],
                    citations=result["citations"],
                    retrieved_count=result[
                        "retrieved_count"
                    ],
                    retrieved_chunks=chunks,
                    web_sources=[],
                    route="documents",
                    web_search_used=False,
                    routing_reason=decision.reason,
                    web_search_latency_ms=0.0,
                )

            # =========================================
            # ROUTE C: EXTERNAL WEB SEARCH
            # =========================================

            if decision.route == "web":

                logger.info(
                    "Agent selected external web search"
                )

                # -------------------------------------
                # STEP 5: EXECUTE TAVILY SEARCH
                # -------------------------------------

                web_service = TavilyWebSearchService()

                try:

                    search_result = (
                        await web_service.search(
                            decision.search_query
                        )
                    )

                except WebSearchError as exc:

                    logger.warning(
                        "Web search failed: %s",
                        exc,
                    )

                    raise HTTPException(
                        status_code=503,
                        detail=(
                            "Web search is temporarily "
                            "unavailable."
                        ),
                    ) from exc

                web_sources = [
                    source.to_dict()
                    for source in search_result.sources
                ]

                if not web_sources:

                    return build_refusal_response(
                        question=validated_question,
                        reason=(
                            "Web search returned no "
                            "usable evidence."
                        ),
                        chunks=chunks,
                        web_search_used=True,
                        web_search_latency_ms=(
                            search_result.latency_ms
                        ),
                    )

                # -------------------------------------
                # STEP 6: GENERATE WEB-GROUNDED ANSWER
                # -------------------------------------

                web_answer_service = WebAnswerService(
                    reliable_generate
                )

                generation_started = (
                    time.perf_counter()
                )

                try:

                    web_answer = await (
                        web_answer_service.generate_answer(
                            question=validated_question,
                            sources=web_sources,
                        )
                    )

                finally:

                    generation_ms = (
                        time.perf_counter()
                        - generation_started
                    ) * 1000

                    monitoring_service.record_generation(
                        generation_ms
                    )

                    logger.info(
                        "Web answer generation | "
                        "duration_ms=%.2f",
                        generation_ms,
                    )

                verified_citation_ids = set(
                    web_answer["citations"]
                )

                # Never claim an unsupported
                # web answer as a verified fact.

                if not verified_citation_ids:

                    return build_refusal_response(
                        question=validated_question,
                        reason=(
                            "Web evidence was insufficient "
                            "for a verified answer."
                        ),
                        chunks=chunks,
                        web_search_used=True,
                        web_search_latency_ms=(
                            search_result.latency_ms
                        ),
                    )

                # -------------------------------------
                # STEP 7: FILTER CITED WEB SOURCES
                # -------------------------------------

                cited_web_sources = [
                    source
                    for source in web_sources
                    if source["source_id"]
                    in verified_citation_ids
                ]

                return QuestionResponse(
                    answer=web_answer["answer"],

                    # Document citations remain empty
                    # for web-grounded answers.
                    citations=[],

                    retrieved_count=len(chunks),
                    retrieved_chunks=chunks,

                    web_sources=cited_web_sources,
                    route="web",
                    web_search_used=True,
                    routing_reason=decision.reason,
                    web_search_latency_ms=(
                        search_result.latency_ms
                    ),
                )

            # -----------------------------------------
            # DEFENSIVE FALLBACK
            # -----------------------------------------

            raise ValueError(
                "Unsupported agent routing decision."
            )

        finally:

            # Always release Groq HTTP connections.
            await llm_client.close()

    # ---------------------------------------------
    # ERROR HANDLING
    # ---------------------------------------------

    except HTTPException:
        raise

    except APIConnectionError as exc:

        logger.exception(
            "LLM connection failed after retries"
        )

        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE
            ),
            detail=(
                "LLM service temporarily unavailable."
            ),
        ) from exc

    except APIStatusError as exc:

        logger.error(
            "LLM API failed after retry handling | "
            "status=%s",
            exc.status_code,
        )

        raise HTTPException(
            status_code=503,
            detail=(
                "LLM service temporarily unavailable."
            ),
        ) from exc

    except ValueError as exc:

        logger.exception(
            "Invalid agentic question processing result"
        )

        raise HTTPException(
            status_code=422,
            detail="Unable to process question.",
        ) from exc
