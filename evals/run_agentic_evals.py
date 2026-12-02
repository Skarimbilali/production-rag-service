
"""
Production RAG Service
Assignment 07 - Agentic Web Search Evaluation

Evaluates:
- Document-only routing
- Web-required routing
- Refusal routing
- Routing accuracy
- Web search usage accuracy
- Response latency
- Web search latency
- Incorrect routing decisions

Outputs:
evals/results/agentic_evaluation.json
evals/results/agentic_evaluation.csv

Existing Portfolio 1 evaluation files are not modified.
"""

import csv
import json
import os
import statistics
import time
from collections import Counter
from pathlib import Path

import httpx


PROJECT_ROOT = Path(__file__).resolve().parents[1]

GOLDEN_SET = (
    PROJECT_ROOT
    / "evals"
    / "agentic_golden_questions.json"
)

RESULTS_DIR = PROJECT_ROOT / "evals" / "results"

JSON_OUTPUT = RESULTS_DIR / "agentic_evaluation.json"
CSV_OUTPUT = RESULTS_DIR / "agentic_evaluation.csv"

API_BASE_URL = os.getenv(
    "RAG_API_BASE_URL",
    "http://127.0.0.1:8000",
).rstrip("/")

API_URL = f"{API_BASE_URL}/questions/ask"

REQUEST_TIMEOUT = 120.0

VALID_ROUTES = {"documents", "web", "refusal"}


def load_golden_set():
    """Load and validate the 12-question golden set."""

    with GOLDEN_SET.open(
        "r",
        encoding="utf-8",
    ) as file:
        questions = json.load(file)

    if not isinstance(questions, list):
        raise ValueError(
            "Golden set must contain a JSON list."
        )

    if len(questions) != 12:
        raise ValueError(
            "Assignment 07 requires exactly "
            "12 evaluation questions."
        )

    counts = Counter(
        question.get("category")
        for question in questions
    )

    expected_counts = {
        "document_only": 5,
        "web_required": 5,
        "unanswerable": 2,
    }

    if dict(counts) != expected_counts:
        raise ValueError(
            "Golden set distribution is incorrect. "
            f"Expected {expected_counts}, got {dict(counts)}."
        )

    ids = set()

    for question in questions:
        question_id = question.get("id")
        expected_route = question.get("expected_route")

        if question_id in ids:
            raise ValueError(
                f"Duplicate question ID: {question_id}"
            )

        ids.add(question_id)

        if expected_route not in VALID_ROUTES:
            raise ValueError(
                f"Invalid expected route: {question_id}"
            )

        if not isinstance(
            question.get("question"),
            str,
        ) or not question["question"].strip():
            raise ValueError(
                f"Invalid question: {question_id}"
            )

        expected_web = question.get(
            "expected_web_search_used"
        )

        if not isinstance(expected_web, bool):
            raise ValueError(
                f"Invalid expected web usage: {question_id}"
            )

        if expected_web != (expected_route == "web"):
            raise ValueError(
                f"Inconsistent expected web usage: {question_id}"
            )

    return questions


def evaluate_question(client, item):
    """Execute one question and evaluate routing."""

    question_id = item["id"]
    expected_route = item["expected_route"]
    expected_web = item["expected_web_search_used"]

    request_payload = {
        "question": item["question"],
        "top_k": 5,
        "threshold": 0.30,
    }

    started = time.perf_counter()

    actual_route = None
    actual_web = None
    answer = ""
    document_citation_count = 0
    web_source_count = 0
    web_search_latency_ms = 0.0
    routing_reason = ""
    error = ""
    status_code = None

    try:
        response = client.post(
            API_URL,
            json=request_payload,
        )

        status_code = response.status_code
        response.raise_for_status()

        data = response.json()

        actual_route = data.get("route")
        actual_web = data.get("web_search_used")
        answer = str(data.get("answer", ""))

        document_citation_count = len(
            data.get("citations") or []
        )

        web_source_count = len(
            data.get("web_sources") or []
        )

        web_search_latency_ms = float(
            data.get("web_search_latency_ms") or 0
        )

        routing_reason = str(
            data.get("routing_reason") or ""
        )

        if actual_route not in VALID_ROUTES:
            error = "Invalid or missing route."

        elif not isinstance(actual_web, bool):
            error = "Invalid or missing web_search_used."

        elif (
            actual_route == "documents"
            and web_source_count > 0
        ):
            error = (
                "Document route included web sources."
            )

        elif (
            actual_route == "web"
            and document_citation_count > 0
        ):
            error = (
                "Web route included document citations."
            )

        elif (
            actual_route == "refusal"
            and (
                document_citation_count > 0
                or web_source_count > 0
            )
        ):
            error = (
                "Refusal included unsupported citations."
            )

        elif (
            actual_route == "documents"
            and document_citation_count == 0
        ):
            error = (
                "Document answer has no citations."
            )

        elif (
            actual_route == "web"
            and web_source_count == 0
        ):
            error = (
                "Web answer has no source citations."
            )

    except (
        httpx.HTTPError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        error = (
            f"{type(exc).__name__}: "
            f"{str(exc)[:200]}"
        )

    total_latency_ms = (
        time.perf_counter() - started
    ) * 1000

    route_correct = (
        not error
        and actual_route == expected_route
    )

    web_usage_correct = (
        not error
        and actual_web == expected_web
    )

    passed = (
        route_correct
        and web_usage_correct
    )

    if not passed and not error:
        error = (
            f"Routing mismatch: expected "
            f"{expected_route}, got {actual_route}; "
            f"web expected {expected_web}, "
            f"got {actual_web}."
        )

    return {
        "id": question_id,
        "category": item["category"],
        "question": item["question"],
        "expected_route": expected_route,
        "actual_route": actual_route,
        "expected_web_search_used": expected_web,
        "actual_web_search_used": actual_web,
        "route_correct": route_correct,
        "web_usage_correct": web_usage_correct,
        "passed": passed,
        "total_latency_ms": round(
            total_latency_ms, 2
        ),
        "web_search_latency_ms": round(
            web_search_latency_ms, 2
        ),
        "document_citation_count": (
            document_citation_count
        ),
        "web_source_count": web_source_count,
        "routing_reason": routing_reason,
        "answer": answer[:1000],
        "http_status": status_code,
        "error": error,
    }


def average(values):
    """Return mean or zero for empty collections."""

    return round(
        statistics.mean(values), 2
    ) if values else 0.0


def summarize(results):
    """Calculate evaluation statistics."""

    total = len(results)

    correct_routes = sum(
        1 for result in results
        if result["route_correct"]
    )

    correct_web_usage = sum(
        1 for result in results
        if result["web_usage_correct"]
    )

    passed = sum(
        1 for result in results
        if result["passed"]
    )

    categories = {}

    for category in [
        "document_only",
        "web_required",
        "unanswerable",
    ]:
        category_results = [
            item for item in results
            if item["category"] == category
        ]

        category_total = len(category_results)

        category_passed = sum(
            1 for item in category_results
            if item["passed"]
        )

        categories[category] = {
            "total": category_total,
            "passed": category_passed,
            "accuracy_percent": round(
                100 * category_passed / category_total,
                2,
            ) if category_total else 0.0,
        }

    successful_results = [
        item for item in results
        if item["http_status"] == 200
    ]

    actual_web_searches = [
        item for item in successful_results
        if item["actual_web_search_used"] is True
    ]

    non_web_requests = [
        item for item in successful_results
        if item["actual_web_search_used"] is False
    ]

    wrong_decisions = [
        {
            "id": item["id"],
            "question": item["question"],
            "expected_route": item["expected_route"],
            "actual_route": item["actual_route"],
            "routing_reason": item["routing_reason"],
            "error": item["error"],
        }
        for item in results
        if not item["passed"]
    ]

    return {
        "total_questions": total,
        "passed": passed,
        "failed": total - passed,
        "routing_accuracy_percent": round(
            100 * correct_routes / total, 2
        ) if total else 0.0,
        "web_usage_accuracy_percent": round(
            100 * correct_web_usage / total, 2
        ) if total else 0.0,
        "overall_pass_rate_percent": round(
            100 * passed / total, 2
        ) if total else 0.0,
        "category_results": categories,
        "average_total_latency_ms": average([
            item["total_latency_ms"]
            for item in results
        ]),
        "average_web_search_latency_ms": average([
            item["web_search_latency_ms"]
            for item in actual_web_searches
        ]),
        "average_web_route_total_latency_ms": average([
            item["total_latency_ms"]
            for item in actual_web_searches
        ]),
        "average_non_web_total_latency_ms": average([
            item["total_latency_ms"]
            for item in non_web_requests
        ]),
        "observed_web_vs_non_web_latency_difference_ms": round(
            average([
                item["total_latency_ms"]
                for item in actual_web_searches
            ])
            -
            average([
                item["total_latency_ms"]
                for item in non_web_requests
            ]),
            2,
        ) if (
            actual_web_searches and non_web_requests
        ) else None,
        "web_search_count": len(
            actual_web_searches
        ),
        "wrong_decisions": wrong_decisions,
    }


def save_results(results, summary):
    """Write reproducible evaluation artifacts."""

    RESULTS_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    with JSON_OUTPUT.open(
        "w",
        encoding="utf-8",
    ) as file:
        json.dump(
            {
                "assignment": (
                    "Assignment 07 - Agentic Web Search"
                ),
                "summary": summary,
                "results": results,
            },
            file,
            indent=2,
            ensure_ascii=False,
        )

    fieldnames = list(results[0].keys())

    with CSV_OUTPUT.open(
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=fieldnames,
        )

        writer.writeheader()
        writer.writerows(results)


def main():
    """Run the complete agentic evaluation."""

    questions = load_golden_set()

    print("\n" + "=" * 55)
    print("ASSIGNMENT 07 - AGENTIC WEB SEARCH EVALUATION")
    print("=" * 55)
    print(f"API: {API_URL}")
    print(f"Questions: {len(questions)}")
    print("-" * 55)

    results = []

    with httpx.Client(
        timeout=REQUEST_TIMEOUT,
        follow_redirects=False,
    ) as client:

        for index, item in enumerate(
            questions,
            start=1,
        ):
            print(
                f"[{index}/12] {item['id']} "
                f"| Expected: {item['expected_route']}",
                flush=True,
            )

            result = evaluate_question(
                client,
                item,
            )

            results.append(result)

            status = (
                "PASS"
                if result["passed"]
                else "FAIL"
            )

            print(
                f"    {status} "
                f"| Actual: {result['actual_route']} "
                f"| Total: "
                f"{result['total_latency_ms']:.0f} ms "
                f"| Web: "
                f"{result['web_search_latency_ms']:.0f} ms",
                flush=True,
            )

            if result["error"]:
                print(
                    f"    Reason: {result['error']}",
                    flush=True,
                )

    summary = summarize(results)

    save_results(
        results,
        summary,
    )

    print("\n" + "=" * 55)
    print("EVALUATION SUMMARY")
    print("=" * 55)

    print(
        "Routing Accuracy: "
        f"{summary['routing_accuracy_percent']}%"
    )

    print(
        "Web Usage Accuracy: "
        f"{summary['web_usage_accuracy_percent']}%"
    )

    print(
        "Overall Pass Rate: "
        f"{summary['overall_pass_rate_percent']}%"
    )

    print(
        "Passed: "
        f"{summary['passed']}/{summary['total_questions']}"
    )

    print(
        "Average Total Latency: "
        f"{summary['average_total_latency_ms']} ms"
    )

    print(
        "Average Web Search Latency: "
        f"{summary['average_web_search_latency_ms']} ms"
    )

    print(
        "Wrong Decisions: "
        f"{len(summary['wrong_decisions'])}"
    )

    print("\nResults saved:")
    print(JSON_OUTPUT)
    print(CSV_OUTPUT)


if __name__ == "__main__":
    main()
