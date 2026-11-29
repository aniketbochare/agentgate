#!/usr/bin/env bash
# Run the end-to-end demo. Prefers the project venv when it exists.
set -euo pipefail
cd "$(dirname "$0")"
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python -u demo.py
else
  exec python3 -u demo.py
fi
