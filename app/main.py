"""AgentGate entrypoint: `uvicorn app.main:app`."""
from __future__ import annotations

from fastapi import FastAPI

from .api import router
from .state import build_state


def create_app() -> FastAPI:
    app = FastAPI(title="AgentGate", version="1.0.0", description="GenAI platform in miniature: LLM gateway, prompt library, RAG, agents, evals.")
    app.state.agentgate = build_state()
    app.include_router(router)

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "agentgate"}

    return app


app = create_app()
