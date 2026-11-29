# AgentGate production image.
#
# Multi-stage: dependencies are installed into a throwaway builder and
# copied into a slim runtime, so the shipped image carries no pip cache
# or build residue. The process runs as a non-root user. The port is
# $PORT when set (Cloud Run injects it, default 8080) and 8000 locally,
# which is what docker-compose maps.
#
# Only core requirements are installed by default. The Phase 3 cloud
# extras (requirements-optional.txt) are deliberately NOT in the
# default image: the deployed demo runs the env-gated seams in their
# offline configuration, and a deployment that actually enables
# BigQuery/PubSub/Vertex — or the remote MCP server (ADR 0009), whose
# SDK is an optional extra — builds from this same Dockerfile with
# INSTALL_OPTIONAL=1:
#
#   docker build --build-arg INSTALL_OPTIONAL=1 -t agentgate-mcp .
#   docker run -e AGENTGATE_MCP_TOKEN=… -e MCP_HTTP_HOST=0.0.0.0 \
#     -p 8765:8765 agentgate-mcp python mcp/http_server.py
#
# (The image HEALTHCHECK below probes the API app; an MCP deployment
# overrides it — the MCP server's own probe is the unauthenticated
# /healthz.)

FROM python:3.12-slim AS builder
ARG INSTALL_OPTIONAL=0
WORKDIR /build
COPY requirements.txt requirements-optional.txt ./
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt \
    && if [ "$INSTALL_OPTIONAL" = "1" ]; then \
         pip install --no-cache-dir --prefix=/install -r requirements-optional.txt; \
       fi

FROM python:3.12-slim
RUN groupadd --system agentgate && useradd --system --gid agentgate --home-dir /srv/agentgate agentgate
COPY --from=builder /install /usr/local
WORKDIR /srv/agentgate
COPY app ./app
COPY data ./data
COPY web ./web
COPY mcp ./mcp
USER agentgate

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=4)"

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
