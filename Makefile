# AgentGate — the standard verbs. Everything except docker-* runs offline.
# Prefers the project venv when it exists, like demo.sh does.
PYTHON := $(shell if [ -x .venv/bin/python ]; then echo .venv/bin/python; else echo python3; fi)

.PHONY: setup run demo test eval lint docker-up docker-down mcp mcp-http

setup: ## Create .venv and install dependencies
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt

run: ## Serve the API + console on http://localhost:8000
	$(PYTHON) -m uvicorn app.main:app --port 8000

mcp: ## Serve the MCP server on stdio (needs the mcp extra: pip install -r requirements-optional.txt)
	$(PYTHON) mcp/server.py

mcp-http: ## Serve the MCP server over streamable HTTP (needs the mcp extra and AGENTGATE_MCP_TOKEN — refuses to start without it)
	$(PYTHON) mcp/http_server.py

demo: ## Scripted end-to-end demo (offline, must exit 0)
	./demo.sh

test: ## Full pytest suite (offline, no keys needed)
	$(PYTHON) -m pytest -q

eval: ## Eval gate — fails if quality drops below app/evals/thresholds.json
	$(PYTHON) -m app.evals.run

lint: ## Not configured yet — ruff lands with its config in the same change
	@echo "ruff is not configured for this repo yet; see CONTRIBUTING.md (Lint)."

docker-up: ## Start the compose stack (app + Qdrant)
	docker compose up -d

docker-down: ## Stop the compose stack
	docker compose down
