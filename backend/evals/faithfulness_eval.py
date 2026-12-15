"""
backend/evals/faithfulness_eval.py
==================================
Offline Faithfulness (hallucination) evaluation for VidRAG without TiDB.

Measures whether every factual claim in `answer_question()` output is strictly
supported by the retrieved transcript chunks (`source_docs`), producing a
RAGAS-style score in [0.0, 1.0]:

    faithfulness = supported_claims / total_claims

Run from `backend/`:
    python evals/faithfulness_eval.py
    python evals/faithfulness_eval.py --url "https://www.youtube.com/watch?v=VIDEO_ID" --question "What is the main topic?"
"""

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.documents import Document

# Ensure backend root is on sys.path when executed directly
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import GROQ_MODEL, TOP_K
from ingestion.chunker import create_documents_from_segments
from ingestion.youtube_loader import extract_video_id, get_transcript_with_timestamps
from llm.groq_client import get_groq_client
from llm.rag import answer_question
from retrieval.embeddings import get_embedding_model


# ── Easy-to-Modify Eval Settings ──────────────────────────────────────────────
DATASET_PATH = Path(__file__).resolve().parent / "dataset.json"
RESULTS_PATH = Path(__file__).resolve().parent / "results.json"
CACHE_DIR = Path(__file__).resolve().parent / "cache"
FAITHFULNESS_THRESHOLD = 0.80
JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL", "")
JUDGE_CANDIDATE_MODELS = [
    JUDGE_MODEL,
    GROQ_MODEL,
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
]
REFUSAL_PHRASES = (
    "couldn't find information about that in the video transcript",
    "couldn't find the answer in the video",
)


def _cosine_distance(vec_a: List[float], vec_b: List[float]) -> float:
    """Compute cosine distance (1 - cosine_similarity) matching TiDB VEC_COSINE_DISTANCE."""
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 1.0
    return 1.0 - (dot / (norm_a * norm_b))


class InMemoryVectorStore:
    """
    Lightweight drop-in replacement for TiDBVectorStore.
    Implements `.similarity_search(query, k)` so `answer_question()` runs without TiDB.
    """

    def __init__(self, documents: List[Document]):
        self.embedding_model = get_embedding_model()
        self.documents = documents
        self.embeddings = self.embedding_model.embed_documents(
            [doc.page_content for doc in documents]
        )

    def similarity_search(self, query: str, k: int = TOP_K) -> List[Document]:
        query_vec = self.embedding_model.embed_query(query)
        scored: List[tuple[float, Document]] = []
        for doc, doc_vec in zip(self.documents, self.embeddings):
            dist = _cosine_distance(query_vec, doc_vec)
            scored.append(
                (
                    dist,
                    Document(
                        page_content=doc.page_content,
                        metadata={**doc.metadata, "distance": round(dist, 4)},
                    ),
                )
            )
        scored.sort(key=lambda item: item[0])
        return [doc for _, doc in scored[:k]]


def _is_refusal(answer: str) -> bool:
    lowered = answer.lower()
    return any(phrase in lowered for phrase in REFUSAL_PHRASES)


def _parse_judge_json(raw_text: str) -> Dict[str, Any]:
    """Parse JSON from LLM output, stripping markdown fences if a fallback model adds them."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            return json.loads(match.group(0))
        raise


def _call_judge_with_fallback(judge_prompt: str) -> Dict[str, Any]:
    """Call Groq judge with model fallback matching `rag.py` and `summarizer.py`."""
    client = get_groq_client()
    models_to_try: List[str] = []
    for model_name in JUDGE_CANDIDATE_MODELS:
        if model_name and model_name not in models_to_try:
            models_to_try.append(model_name)

    messages = [
        {
            "role": "system",
            "content": "You are an impartial fact-checking judge. Return valid JSON only.",
        },
        {"role": "user", "content": judge_prompt},
    ]

    last_error: Exception | None = None
    for model_name in models_to_try:
        try:
            try:
                response = client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=0.0,
                    response_format={"type": "json_object"},
                )
            except Exception as fmt_err:
                # Some models reject response_format=json_object; retry plain text JSON if not a 404
                if "response_format" not in str(fmt_err).lower():
                    raise
                response = client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=0.0,
                )
            content = response.choices[0].message.content or "{}"
            return _parse_judge_json(content)
        except Exception as err:
            last_error = err
            print(f"[EVAL JUDGE WARNING] Model '{model_name}' failed ({err}). Trying next model...")

    raise last_error  # type: ignore[misc]


def evaluate_faithfulness(
    question: str,
    contexts: List[str],
    answer: str,
) -> Dict[str, Any]:
    """
    Break `answer` into atomic factual claims and verify each against `contexts`
    using Groq (RAGAS-style Faithfulness = supported_claims / total_claims).
    """
    if _is_refusal(answer):
        return {
            "faithfulness": 1.0,
            "total_claims": 0,
            "supported_claims": 0,
            "unsupported_claims": [],
            "reason": "Model correctly refused / stated information was missing.",
        }

    joined_contexts = "\n\n---\n\n".join(contexts)

    judge_prompt = f"""You are a strict RAG Faithfulness evaluator.

Task:
1. Extract every factual claim made in the Generated Answer as a short statement.
2. Check whether EACH claim is directly supported ONLY by the Retrieved Context (ignore outside knowledge).
3. Return ONLY valid JSON with this exact schema:
{{
  "claims": [
    {{"claim": "<statement>", "supported": true}}
  ],
  "reason": "<1-sentence summary>"
}}

Question:
{question}

Retrieved Context:
{joined_contexts}

Generated Answer:
{answer}
"""

    payload = _call_judge_with_fallback(judge_prompt)
    claims = payload.get("claims", [])
    total = len(claims)
    supported = sum(1 for c in claims if c.get("supported") is True)
    unsupported = [c.get("claim", "") for c in claims if not c.get("supported")]

    score = round(supported / total, 4) if total > 0 else 0.0
    return {
        "faithfulness": score,
        "total_claims": total,
        "supported_claims": supported,
        "unsupported_claims": unsupported,
        "reason": payload.get("reason", ""),
    }


def _load_item_segments(
    item: Dict[str, Any],
    force_refresh: bool = False,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Load transcript segments from a YouTube URL (cached locally) or inline dataset text.
    No TiDB connection is required.
    """
    url = item.get("url")
    if url:
        video_id = extract_video_id(url)
        cache_file = CACHE_DIR / f"{video_id}.json"
        if cache_file.exists() and not force_refresh:
            print(f"[EVAL CACHE] Loaded transcript segments for '{video_id}' from {cache_file}")
            return video_id, json.loads(cache_file.read_text(encoding="utf-8"))

        print(f"[EVAL FETCH] Fetching YouTube transcript for '{video_id}'...")
        segments, source_used = get_transcript_with_timestamps(
            url=url,
            languages=item.get("languages") or ["en", "hi"],
        )
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(segments, indent=2), encoding="utf-8")
        print(f"[EVAL CACHE] Cached {len(segments)} segments ({source_used}) -> {cache_file}")
        return video_id, segments

    video_id = item["video_id"]
    segments = item.get("segments") or [{"text": item["transcript"]}]
    return video_id, segments


def run_eval(
    dataset_path: Path = DATASET_PATH,
    results_path: Path = RESULTS_PATH,
    items: Optional[List[Dict[str, Any]]] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Run Faithfulness evaluation across `items` or `dataset.json`."""
    dataset = items if items is not None else json.loads(dataset_path.read_text(encoding="utf-8"))
    results: List[Dict[str, Any]] = []

    for item in dataset:
        video_id, segments = _load_item_segments(item, force_refresh=force_refresh)
        documents = create_documents_from_segments(segments, video_id=video_id)
        if not documents:
            print(f"[EVAL SKIP] No chunks produced for '{video_id}'.")
            continue

        store = InMemoryVectorStore(documents)

        for case in item["questions"]:
            question = case["question"]
            should_refuse = bool(case.get("should_refuse", False))

            answer, source_docs = answer_question(store, question, k=TOP_K)
            contexts = [doc.page_content for doc in source_docs]

            eval_res = evaluate_faithfulness(question, contexts, answer)
            refused = _is_refusal(answer)
            refusal_match = (refused == should_refuse)

            passed = eval_res["faithfulness"] >= FAITHFULNESS_THRESHOLD and refusal_match
            entry = {
                "video_id": video_id,
                "question": question,
                "should_refuse": should_refuse,
                "refused": refused,
                "refusal_match": refusal_match,
                "passed": passed,
                "answer": answer,
                "mean_distance": round(
                    sum(d.metadata.get("distance", 1.0) for d in source_docs) / len(source_docs),
                    4,
                )
                if source_docs
                else None,
                **eval_res,
            }
            results.append(entry)
            status = "PASS" if passed else "FAIL"
            print(
                f"[{status}] faithfulness={entry['faithfulness']:.2f} "
                f"refusal_match={refusal_match} | {question}"
            )

    avg_faithfulness = (
        round(sum(r["faithfulness"] for r in results) / len(results), 4) if results else 0.0
    )
    pass_count = sum(1 for r in results if r["passed"])
    summary = {
        "total_cases": len(results),
        "passed_cases": pass_count,
        "avg_faithfulness": avg_faithfulness,
        "threshold": FAITHFULNESS_THRESHOLD,
        "results": results,
    }

    results_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f"\n[EVAL SUMMARY] {pass_count}/{len(results)} passed | "
        f"avg_faithfulness={avg_faithfulness:.4f} (threshold={FAITHFULNESS_THRESHOLD})"
    )
    print(f"[EVAL OUTPUT] Saved detailed report to {results_path}")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run VidRAG Faithfulness evals (no TiDB required).")
    parser.add_argument("--url", help="YouTube video URL or ID to evaluate directly.")
    parser.add_argument(
        "--question",
        action="append",
        help="Question to ask when using --url (pass multiple times for multiple questions).",
    )
    parser.add_argument(
        "--should-refuse",
        action="store_true",
        help="Mark CLI --question cases as unanswerable (expects refusal).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DATASET_PATH,
        help="Path to JSON dataset file (used when --url is omitted).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-fetch YouTube transcript instead of reading local eval cache.",
    )
    args = parser.parse_args()

    if args.url:
        questions = args.question or ["What is the main topic of this video?"]
        cli_items = [
            {
                "url": args.url,
                "questions": [
                    {"question": q, "should_refuse": args.should_refuse} for q in questions
                ],
            }
        ]
        run_eval(items=cli_items, force_refresh=args.refresh)
    else:
        run_eval(dataset_path=args.dataset, force_refresh=args.refresh)


if __name__ == "__main__":
    main()
