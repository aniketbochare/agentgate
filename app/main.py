"""AgentGate entrypoint: `uvicorn app.main:app`."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .api import router
from .observability import new_trace_id
from .state import build_state

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def create_app() -> FastAPI:
    app = FastAPI(title="AgentGate", version="2.0.0", description="GenAI platform in miniature: LLM gateway, prompt library, RAG, agents, evals — with a live voice + messaging console.")
    app.state.agentgate = build_state()
    app.include_router(router)

    # OpenTelemetry (Chapter 4): env-gated, fails soft — see app.otel.
    from .otel import init_otel

    init_otel(app)

    if WEB_DIR.is_dir():
        # The demo console: a static single-page app (no build step). It
        # is also deployable as-is to Vercel — see web/vercel.json — with
        # the API base URL configurable in the page's settings panel.
        app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")

        @app.get("/")
        def console():
            return FileResponse(WEB_DIR / "index.html")

    @app.middleware("http")
    async def trace_id_middleware(request: Request, call_next):
        """One trace id per request: honour the caller's X-Trace-Id when
        supplied (that's how distributed tracing propagates), otherwise
        mint one. It rides back on every response header and is embedded
        in endpoint bodies + structured logs. Production: this is where
        OpenTelemetry would create the root span instead."""
        trace_id = request.headers.get("x-trace-id") or new_trace_id()
        request.state.trace_id = trace_id
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "agentgate"}

    return app


app = create_app()
