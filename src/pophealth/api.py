"""FastAPI app: web chat over the agent.

Locally this backs the demo UI; in the AWS phase the same app runs behind
API Gateway. The graph is built lazily on first use so importing the app
(health checks, tests) needs no API key, and queries are serialized with a
lock because the underlying DuckDB connection is single-threaded.
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from pophealth import __version__

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="pophealth-agent", version=__version__)

_lock = threading.Lock()
_graph = None
_backend = None


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    thread_id: str = Field(default="web", max_length=64)


class AskResponse(BaseModel):
    answer: str
    sql: str
    latency_s: float
    attempts: int
    input_tokens: int
    output_tokens: int


def _get_graph():
    global _graph, _backend
    if _graph is None:
        from pophealth.agent.graph import build_graph
        from pophealth.db.connect import get_backend

        _backend = get_backend(read_only=True)
        _graph = build_graph(_backend)
    return _graph


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True, "version": __version__}


@app.post("/api/ask", response_model=AskResponse)
def api_ask(req: AskRequest) -> AskResponse:
    from pophealth.agent.graph import ask

    with _lock:
        try:
            graph = _get_graph()
            state = ask(graph, req.question, thread_id=req.thread_id)
        except Exception as e:  # surface a clean message, keep details out
            raise HTTPException(status_code=500, detail=str(e)[:300]) from e
    return AskResponse(
        answer=state.get("answer", ""),
        sql=state.get("sql", ""),
        latency_s=round(state.get("latency_s", 0.0), 1),
        attempts=state.get("attempts", 0),
        input_tokens=state.get("input_tokens", 0),
        output_tokens=state.get("output_tokens", 0),
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
