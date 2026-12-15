"""
backend/llm/rag.py
==================
RAG (Retrieval-Augmented Generation) question answering with automatic model fallback.
"""

from functools import lru_cache
from typing import Tuple, List, Any
from config import GROQ_MODEL, TOP_K, ENABLE_HYDE, HYDE_DISTANCE_THRESHOLD
from llm.groq_client import get_groq_client


def _get_candidate_models(prefer_fast: bool = False) -> List[str]:
    """Return deduplicated Groq models in fallback order."""
    if prefer_fast:
        candidates = [
            "openai/gpt-oss-20b",
            "openai/gpt-oss-120b",
            GROQ_MODEL,
            "qwen/qwen3.8-27b",
            "llama-3.1-8b-instant",
            "llama-3.3-70b-versatile",
        ]
    else:
        candidates = [
            GROQ_MODEL,
            "openai/gpt-oss-120b",
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "qwen/qwen3.8-27b",
        ]
    models: List[str] = []
    for m in candidates:
        if m and m not in models:
            models.append(m)
    return models


@lru_cache(maxsize=256)
def _cached_hyde_excerpt(normalized_question: str) -> str:
    """Generate and cache a short hypothetical transcript excerpt via Groq."""
    client = get_groq_client()
    prompt = (
        "Write a concise 2-3 sentence spoken YouTube transcript excerpt that would "
        "directly answer the user's question. Do not add intros or bullet points.\n\n"
        f"Question: {normalized_question}\n\nExcerpt:"
    )
    last_error: Exception | None = None
    for model_name in _get_candidate_models(prefer_fast=True):
        try:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "You generate concise transcript-style excerpts for search."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                max_tokens=100,
            )
            text = (resp.choices[0].message.content or "").strip()
            if text:
                return text
        except Exception as err:
            last_error = err
            print(f"[HYDE WARNING] Model '{model_name}' failed ({err}). Trying next...")
    raise RuntimeError(f"All HyDE models failed: {last_error}")


def _generate_hypothetical_doc(question: str) -> str:
    """Return cached hypothetical excerpt, falling back to original question on error."""
    normalized = question.strip().lower()
    if not normalized:
        return question
    try:
        return _cached_hyde_excerpt(normalized)
    except Exception as err:
        print(f"[HYDE FALLBACK] Using original question ({err}).")
        return question


def _retrieve_with_hyde(vector_store, question: str, k: int = TOP_K) -> List[Any]:
    """
    Conditional HyDE retrieval:
    1. Run fast standard vector search first.
    2. Only if best cosine distance > HYDE_DISTANCE_THRESHOLD, generate (or reuse cached)
       hypothetical excerpt, re-search, and keep whichever result has the closer match.
    """
    docs = vector_store.similarity_search(question, k=k)
    if not docs or not ENABLE_HYDE:
        return docs

    best_dist = min(float(d.metadata.get("distance", 1.0)) for d in docs)
    if best_dist <= HYDE_DISTANCE_THRESHOLD:
        print(f"[HYDE] Strong match (dist={best_dist:.3f} <= {HYDE_DISTANCE_THRESHOLD}) -> skipped.")
        return docs

    print(f"[HYDE] Weak match (dist={best_dist:.3f} > {HYDE_DISTANCE_THRESHOLD}) -> running HyDE...")
    hypothetical_doc = _generate_hypothetical_doc(question)
    hyde_docs = vector_store.similarity_search(hypothetical_doc, k=k)
    if not hyde_docs:
        return docs

    hyde_best_dist = min(float(d.metadata.get("distance", 1.0)) for d in hyde_docs)
    print(f"[HYDE] Re-ranked distance: original={best_dist:.3f}, hyde={hyde_best_dist:.3f}")
    return hyde_docs if hyde_best_dist < best_dist else docs


def answer_question(
    vector_store,
    question: str,
    k: int = TOP_K,
) -> Tuple[str, List[Any]]:
    """
    Answer a question using RAG over the TiDB vector store.
    """
    # ── Step 1: Retrieve relevant chunks ─────────────────────────────────────
    print(f"[RETRIEVAL] Searching top-{k} chunks for: '{question[:60]}'")
    source_docs = _retrieve_with_hyde(vector_store, question, k=k)

    if not source_docs:
        return "I couldn't find the answer in the video.", []

    # ── Step 2: Build context string ─────────────────────────────────────────
    context = "\n\n".join(doc.page_content for doc in source_docs)

    # ── Step 3: Build structured prompt ──────────────────────────────────────
    prompt = f"""You are an intelligent, articulate AI assistant answering questions about a YouTube video based strictly on its transcript.

### Context from Video:
-------------------------
{context}
-------------------------

### User Question:
{question}

### Formatting & Answer Guidelines:
1. **Direct & Understandable**: Start with a clear, direct answer in 1-2 concise sentences.
2. **Structured Layout**: When providing explanations, multiple steps, or lists, use bullet points (`-`) or numbered lists (`1.`, `2.`).
3. **Emphasis**: Use **bold** on key concepts, metrics, and important terms for effortless reading.
4. **Accuracy**: Use ONLY the context provided above. Do not hallucinate or use outside knowledge.
5. **Missing Information**: If the answer cannot be found in the provided context, state clearly and politely:
   "I couldn't find information about that in the video transcript."

### Formatted Response:
"""

    # ── Step 4: Call Groq with active model fallbacks ─────────────────────────
    client = get_groq_client()
    models_to_try = _get_candidate_models()

    last_error = None
    for model_name in models_to_try:
        try:
            print(f"[LLM] Sending context to Groq ({model_name}) ...")
            response = client.chat.completions.create(
                model=model_name,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are an expert video analyst. You provide crystal-clear, "
                            "beautifully formatted Markdown answers using only the given transcript context. "
                            "You always format answers with clean bullet points, bold key terms, and easy-to-read sections."
                        ),
                    },
                    {
                        "role": "user",
                        "content": prompt,
                    },
                ],
                temperature=0.2,
            )
            answer = response.choices[0].message.content or "I couldn't find the answer in the video."
            return answer, source_docs
        except Exception as err:
            last_error = err
            print(f"[LLM WARNING] Model '{model_name}' failed ({err}). Trying next model...")

    raise last_error


def answer_question_stream(
    vector_store,
    question: str,
    k: int = TOP_K,
):
    """
    Yields (token_text, source_docs) in real-time as Groq streams tokens.
    First chunk yields (empty_text, source_docs) so frontend renders citations immediately.
    """
    print(f"[RETRIEVAL STREAM] Searching top-{k} chunks for: '{question[:60]}'")
    source_docs = _retrieve_with_hyde(vector_store, question, k=k)

    if not source_docs:
        yield "I couldn't find the answer in the video.", []
        return

    context = "\n\n".join(doc.page_content for doc in source_docs)
    prompt = f"""You are an intelligent, articulate AI assistant answering questions about a YouTube video based strictly on its transcript.

### Context from Video:
-------------------------
{context}
-------------------------

### User Question:
{question}

### Formatting & Answer Guidelines:
1. **Direct & Understandable**: Start with a clear, direct answer in 1-2 concise sentences.
2. **Structured Layout**: When providing explanations, multiple steps, or lists, use bullet points (`-`) or numbered lists (`1.`, `2.`).
3. **Emphasis**: Use **bold** on key concepts, metrics, and important terms for effortless reading.
4. **Accuracy**: Use ONLY the context provided above. Do not hallucinate or use outside knowledge.
5. **Missing Information**: If the answer cannot be found in the provided context, state clearly and politely:
   "I couldn't find information about that in the video transcript."

### Formatted Response:
"""

    client = get_groq_client()
    models_to_try = _get_candidate_models()

    for model_name in models_to_try:
        try:
            print(f"[LLM STREAM] Streaming response from Groq ({model_name}) ...")
            stream_resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are an expert video analyst. You provide crystal-clear, "
                            "beautifully formatted Markdown answers using only the given transcript context. "
                            "You always format answers with clean bullet points, bold key terms, and easy-to-read sections."
                        ),
                    },
                    {
                        "role": "user",
                        "content": prompt,
                    },
                ],
                temperature=0.2,
                stream=True,
            )
            for chunk in stream_resp:
                content = chunk.choices[0].delta.content if chunk.choices else ""
                if content:
                    yield content, []
            return
        except Exception as err:
            print(f"[LLM STREAM WARNING] Model '{model_name}' failed ({err}). Trying next model...")

    yield "Error generating response from AI model.", []

