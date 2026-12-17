"""
backend/main.py
===============
FastAPI Backend API for YouTube RAG Chatbot.
Integrates TiDB Cloud Serverless (Vector + Relational), Groq LLM, Whisper, and JWT Auth.
"""

import asyncio
import json
import os
import sys
import threading
from pathlib import Path
# Ensure backend root is always in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from typing import Any, Dict, List, Optional
from fastapi import BackgroundTasks, FastAPI, Depends, HTTPException, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from config import (
    GROQ_API_KEY,
    GROQ_MODEL,
)
from database import (
    init_tidb_schema,
    save_chat_message,
    get_chat_history,
    clear_chat_history,
    get_user_videos,
    link_user_video,
)
from ingestion.youtube_loader import (
    extract_video_id,
    get_transcript_with_timestamps,
    TranscriptError,
)
from ingestion.chunker import create_documents_from_segments
from retrieval.embeddings import get_embedding_model
from jobs import create_job, find_active_job, get_job, update_job
from retrieval.vector_store import (
    store_documents_in_tidb,
    get_vector_store_for_video,
    TiDBVectorStore,
)
from llm.rag import answer_question, answer_question_stream
from llm.summarizer import summarize_transcript
from utils.auth import (
    register_user,
    authenticate_user,
    authenticate_or_create_google_user,
    create_access_token,
    get_current_user,
)


app = FastAPI(
    title="YouTube RAG API",
    description="FastAPI Backend for YouTube Transcript AI ChatBot powered by TiDB Cloud Vector Search & Groq.",
    version="2.0.0",
)

# ── CORS Middleware for React frontend ───────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _warmup_resources():
    """Pre-warm database connection and embedding model in background thread."""
    try:
        print("[STARTUP] Pre-warming embedding model in memory...")
        get_embedding_model()
        print("[STARTUP] Embedding model pre-warmed successfully!")
    except Exception as e:
        print(f"[STARTUP WARNING] Embedding pre-warm notice: {e}")


@app.on_event("startup")
def startup_event():
    """Initialize TiDB schema and pre-warm models on startup."""
    try:
        init_tidb_schema()
        print("[STARTUP] Connected to TiDB Cloud & Initialized Schema.")
    except Exception as e:
        print(f"[STARTUP WARNING] TiDB Cloud status: {e}")

    # Launch model warmup in a daemon thread so server starts immediately without cold-start blocking
    threading.Thread(target=_warmup_resources, daemon=True).start()


# ── Pydantic Request/Response Models ─────────────────────────────────────────

class RegisterRequest(BaseModel):
    username: str
    email: str
    password: str


class LoginRequest(BaseModel):
    identifier: str
    password: str


class GoogleAuthRequest(BaseModel):
    credential: str


class ProcessVideoRequest(BaseModel):
    url: str
    force_whisper: bool = False
    preferred_language: str = "en"


class ChatRequest(BaseModel):
    video_id: str
    question: str


# ── Health Check ─────────────────────────────────────────────────────────────

@app.get("/api/health")
def health_check():
    return {
        "status": "online",
        "service": "YouTube RAG FastAPI",
        "model": GROQ_MODEL,
    }


# ── Authentication Endpoints ─────────────────────────────────────────────────

@app.post("/api/auth/register")
def register(req: RegisterRequest):
    success, message = register_user(
        username=req.username,
        email=req.email,
        password=req.password,
    )
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.post("/api/auth/login")
def login(req: LoginRequest):
    user = authenticate_user(req.identifier, req.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username/email or password.",
        )
    token = create_access_token(data={"sub": user["username"]})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user["id"],
            "username": user["username"],
            "email": user["email"],
        },
    }


@app.post("/api/auth/google")
def google_auth(req: GoogleAuthRequest):
    """Authenticate or automatically register user using verified Google ID token."""
    user = authenticate_or_create_google_user(req.credential)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google authentication failed or invalid token.",
        )
    token = create_access_token(data={"sub": user["username"]})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user["id"],
            "username": user.get("display_name") or user["username"],
            "email": user["email"],
            "avatar": user.get("avatar"),
        },
    }


@app.get("/api/auth/me")
def get_me(current_user: Dict[str, Any] = Depends(get_current_user)):
    return {"user": current_user}


# ── Video Processing & Ingestion Endpoint ────────────────────────────────────

def _infer_progress(step_message: str) -> int:
    """Map ingestion status messages to approximate completion percentages."""
    lower = step_message.lower()
    if "downloading" in lower:
        return 30
    if "splitting" in lower:
        return 45
    if "transcribing" in lower or "whisper" in lower:
        return 55
    return 40


def _run_ingestion_job(
    job_id: str,
    url: str,
    video_id: str,
    force_whisper: bool,
    preferred_language: str,
) -> None:
    """Background worker that fetches, chunks, embeds, and indexes a YouTube video."""
    try:
        update_job(job_id, status="processing", step="Checking YouTube captions...", progress=15)

        def on_status(msg: str) -> None:
            update_job(job_id, step=msg, progress=_infer_progress(msg))

        segments, source_used = get_transcript_with_timestamps(
            url=url,
            status_callback=on_status,
            force_whisper=force_whisper,
            languages=[preferred_language, "en", "hi"],
        )

        if not segments:
            update_job(
                job_id,
                status="failed",
                step="No transcript available for this video.",
                error="No transcript available for this video.",
            )
            return

        update_job(job_id, step="Splitting transcript into chunks...", progress=70)
        chunks = create_documents_from_segments(segments, video_id=video_id)
        if not chunks:
            update_job(
                job_id,
                status="failed",
                step="Failed to create transcript chunks.",
                error="Failed to create transcript chunks.",
            )
            return

        update_job(job_id, step=f"Embedding & saving {len(chunks)} chunks to TiDB...", progress=85)
        store_documents_in_tidb(chunks, video_id=video_id)

        update_job(
            job_id,
            status="completed",
            step=f"Successfully processed {len(chunks)} sections.",
            progress=100,
            chunks_count=len(chunks),
            source=source_used,
        )
    except TranscriptError as e:
        update_job(job_id, status="failed", step=str(e), error=str(e))
    except Exception as e:
        update_job(
            job_id,
            status="failed",
            step="Video processing failed.",
            error=f"Transcription failed: {str(e)}",
        )


@app.post("/api/video/process")
def process_video(
    req: ProcessVideoRequest,
    background_tasks: BackgroundTasks,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
):
    """
    1. Extract YouTube Video ID
    2. Return immediately if already indexed in TiDB Vector Store
    3. Otherwise enqueue background ingestion job and return job_id immediately
    """
    try:
        video_id = extract_video_id(req.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    username = current_user["username"] if current_user else "anonymous"

    # Link to user's private library cleanly
    if username != "anonymous":
        link_user_video(username=username, video_id=video_id)

    # Check if existing vector index exists in TiDB
    existing_store = get_vector_store_for_video(video_id)
    if existing_store and not req.force_whisper:
        return {
            "video_id": video_id,
            "status": "already_indexed",
            "message": "Video is ready for analysis.",
            "source": "tidb_cache",
        }

    # Reuse active job if the same video is already being processed
    active_job = find_active_job(video_id)
    if active_job:
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "job_id": active_job["job_id"],
                "video_id": video_id,
                "status": active_job["status"],
                "message": active_job["step"],
            },
        )

    job_id = create_job(video_id)
    background_tasks.add_task(
        _run_ingestion_job,
        job_id,
        req.url,
        video_id,
        req.force_whisper,
        req.preferred_language,
    )

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "job_id": job_id,
            "video_id": video_id,
            "status": "queued",
            "message": "Video ingestion queued.",
        },
    )


@app.get("/api/video/jobs/{job_id}")
def get_job_status(job_id: str):
    """Fetch current snapshot of a background ingestion job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Ingestion job not found.")
    return job


@app.get("/api/video/jobs/{job_id}/stream")
async def stream_job_progress(job_id: str, request: Request):
    """Stream step-by-step video ingestion progress via Server-Sent Events (SSE)."""
    if not get_job(job_id):
        raise HTTPException(status_code=404, detail="Ingestion job not found.")

    async def event_generator():
        last_payload: Optional[str] = None
        while True:
            if await request.is_disconnected():
                break

            job = get_job(job_id)
            if not job:
                yield f"data: {json.dumps({'status': 'failed', 'error': 'Ingestion job not found.'})}\n\n"
                break

            serialized = json.dumps(job)
            if serialized != last_payload:
                yield f"data: {serialized}\n\n"
                last_payload = serialized

            if job["status"] in ("completed", "failed"):
                break

            await asyncio.sleep(0.35)

    return StreamingResponse(event_generator(), media_type="text/event-stream")




# ── Chat & RAG Endpoints ─────────────────────────────────────────────────────

@app.post("/api/chat")
def chat_endpoint(
    req: ChatRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
):
    """
    Answer question using RAG over TiDB Vector Store (Threadpooled).
    """
    video_id = req.video_id
    vector_store = get_vector_store_for_video(video_id)

    if not vector_store:
        raise HTTPException(
            status_code=404,
            detail="Video has not been processed yet. Please index it first.",
        )

    username = current_user["username"] if current_user else "anonymous"

    # Save user message to TiDB
    save_chat_message(username=username, video_id=video_id, role="user", message=req.question)

    answer, source_docs = answer_question(
        vector_store=vector_store,
        question=req.question,
    )

    # Save assistant message to TiDB
    save_chat_message(username=username, video_id=video_id, role="assistant", message=answer)

    return {
        "answer": answer,
    }


@app.post("/api/chat/stream")
def chat_stream_endpoint(
    req: ChatRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
):
    """
    Stream answer tokens in real-time using Server-Sent Events (SSE).
    """
    video_id = req.video_id
    vector_store = get_vector_store_for_video(video_id)

    if not vector_store:
        raise HTTPException(
            status_code=404,
            detail="Video has not been processed yet. Please index it first.",
        )

    username = current_user["username"] if current_user else "anonymous"
    save_chat_message(username=username, video_id=video_id, role="user", message=req.question)

    def event_generator():
        accumulated_answer = []
        for token, _ in answer_question_stream(vector_store=vector_store, question=req.question):
            if token:
                accumulated_answer.append(token)
                yield f"data: {json.dumps({'type': 'token', 'token': token})}\n\n"

        full_answer = "".join(accumulated_answer)
        if full_answer:
            save_chat_message(username=username, video_id=video_id, role="assistant", message=full_answer)
        yield f"data: {json.dumps({'type': 'done'})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")



# ── Summarization Endpoint ───────────────────────────────────────────────────

@app.post("/api/summary")
def get_video_summary(
    req: ProcessVideoRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
):
    """Generate a structured summary for the video."""
    video_id = extract_video_id(req.url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL.")

    # Retrieve chunks
    conn = get_vector_store_for_video(video_id)
    if not conn:
        raise HTTPException(
            status_code=404,
            detail="Please process and index the video first before generating summary.",
        )

    # Get raw transcript text
    from database import get_db_connection
    c = get_db_connection()
    try:
        with c.cursor() as cursor:
            cursor.execute(
                "SELECT page_content FROM transcript_chunks WHERE video_id = %s ORDER BY chunk_index ASC",
                (video_id,),
            )
            rows = cursor.fetchall()
            full_text = " ".join([r["page_content"] for r in rows])
    finally:
        c.close()

    if not full_text:
        raise HTTPException(status_code=404, detail="No transcript content found.")

    summary = summarize_transcript(full_text)
    return {"video_id": video_id, "summary": summary}


# ── Chat History Endpoints ───────────────────────────────────────────────────

@app.get("/api/history/{video_id}")
def get_history(
    video_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    history = get_chat_history(username=current_user["username"], video_id=video_id)
    return {"history": history}


@app.delete("/api/history/{video_id}")
def clear_history(
    video_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    clear_chat_history(username=current_user["username"], video_id=video_id)
    return {"success": True, "message": "Chat history cleared."}


@app.get("/api/user/videos")
def get_my_videos(
    limit: int = 5,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    try:
        videos = get_user_videos(username=current_user["username"], limit=limit)
        return {"videos": videos}
    except Exception as e:
        print(f"[API ERROR] /api/user/videos failed: {e}")
        return {"videos": []}


# ── Production SPA Static Mounting (Railway / Docker Deployment) ──────────────
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

STATIC_DIRS = [
    Path(__file__).resolve().parent / "static",
    Path(__file__).resolve().parent.parent / "frontend" / "dist",
]

for s_dir in STATIC_DIRS:
    if s_dir.exists() and (s_dir / "index.html").exists():
        if (s_dir / "assets").exists():
            app.mount("/assets", StaticFiles(directory=str(s_dir / "assets")), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            if full_path.startswith("api"):
                raise HTTPException(status_code=404, detail="API route not found")
            target = s_dir / full_path
            if target.is_file():
                return FileResponse(target)
            return FileResponse(s_dir / "index.html")
        print(f"[DEPLOYMENT] Mounted SPA static assets from {s_dir}")
        break


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "127.0.0.1")
    reload = os.getenv("ENV", "development").lower() != "production"
    uvicorn.run("main:app", host=host, port=port, reload=reload)

