#!/bin/bash
# Run locally everything that gates a commit in this repo: lint, format,
# types, and the test suite for the laptop-side test API. The firmware
# folders are MicroPython and are not checked here. Usage: ./ci.sh
set -euo pipefail

step() { printf '\n=== %s ===\n' "$1"; shift; "$@"; }

step "uv sync (locked)" uv sync --all-groups --locked
step "ruff check" uv run ruff check --no-fix --no-cache .
step "ruff format --check" uv run ruff format --check --no-cache .
step "pyright" uv run pyright
step "tests" uv run pytest -q

printf '\nAll CI checks passed.\n'
