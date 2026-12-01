from __future__ import annotations

import json
import time
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from config.config import GDMADSettings
from workflow.pipeline import DebatePipeline

app = FastAPI(title="Multi-Agent Two-Group Debate API")
settings = GDMADSettings()
pipeline = DebatePipeline(settings)
base_dir = Path(__file__).resolve().parent

app.mount("/static", StaticFiles(directory=base_dir / "static"), name="static")


class QuestionRequest(BaseModel):
    question: str
    mode: Optional[str] = None  # "live" | "mock" | None (defaults to env setting)


class DebateResponse(BaseModel):
    leader_answer: str
    leader_synthesis: str = ""
    final_answer: str = ""
    mode: str = "live"
    model_name: str = ""
    total_rounds: int = 1
    elapsed_seconds: float = 0.0
    groups: list[dict[str, Any]] = Field(default_factory=list)
    rounds: list[dict[str, Any]] = Field(default_factory=list)
    group1: dict[str, Any] = Field(default_factory=dict)
    group2: dict[str, Any] = Field(default_factory=dict)
    judge: dict[str, Any] = Field(default_factory=dict)
    token_usage: dict[str, Any] = Field(default_factory=dict)


def _select_pipeline(mode: Optional[str]) -> DebatePipeline:
    if mode == "mock":
        return DebatePipeline(settings, force_mock=True)
    if mode == "live" and settings.has_api_key:
        return DebatePipeline(settings, force_mock=False)
    # Default singleton pipeline respects .env (and auto-falls back to mock if no API key)
    return pipeline


@app.get("/", response_class=FileResponse)
def root() -> FileResponse:
    return FileResponse(base_dir / "templates" / "index.html")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "has_api_key": settings.has_api_key,
        "use_mock_llm": settings.use_mock_llm or not settings.has_api_key,
        "model_name": settings.model_name,
    }


@app.post("/debate", response_model=None)
def debate(request: QuestionRequest, http_request: Request):
    question = request.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="Question cannot be empty.")

    active_pipeline = _select_pipeline(request.mode)
    accepts_stream = "application/x-ndjson" in http_request.headers.get("accept", "")
    started_at = time.perf_counter()

    if not accepts_stream:
        result = active_pipeline.run_with_trace(question)
        result["elapsed_seconds"] = round(time.perf_counter() - started_at, 3)
        return DebateResponse(**result)

    event_queue: Queue[dict[str, Any] | None] = Queue()

    def emit(event: dict[str, Any]) -> None:
        event_queue.put(event)

    def run_pipeline() -> None:
        try:
            result = active_pipeline.run_with_trace(question, emit)
            event_queue.put(
                {
                    "type": "complete",
                    "result": result,
                    "elapsed_seconds": round(time.perf_counter() - started_at, 3),
                }
            )
        except Exception as exc:  # pragma: no cover - surfaced to the client stream
            event_queue.put(
                {
                    "type": "error",
                    "message": str(exc),
                    "elapsed_seconds": round(time.perf_counter() - started_at, 3),
                }
            )
        finally:
            event_queue.put(None)

    worker = Thread(target=run_pipeline, daemon=True)
    worker.start()

    def event_stream():
        while True:
            try:
                event = event_queue.get(timeout=0.25)
            except Empty:
                continue

            if event is None:
                break

            yield json.dumps(event) + "\n"

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")
