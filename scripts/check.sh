#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

export PYTHONDONTWRITEBYTECODE=1

uv lock --check
uv sync --group dev --frozen
uv run ruff check .
uv run black --check .
uv run ty check
uv run mypy
uv run vulture src scripts main.py --min-confidence 90
# Prepare the same explicit, hash-verified tokenizer cache used by the manual
# verification workflow, including on clean CI runners with no inherited cache.
export TIKTOKEN_CACHE_DIR="${TIKTOKEN_CACHE_DIR:-$PWD/test-results/tokenizer}"
uv run python -B -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'
# Tests with a real time limit run alone, so busy workers cannot slow them down.
# The second run covers every other test and reports coverage for both.
uv run python -B -W error -m pytest tests -q -p no:cacheprovider --cov=src \
  -W error -m wall_clock --cov-report= --cov-fail-under=0
# The interpreter's -W error does not reach pytest-xdist workers, so pytest needs
# its own. worksteal keeps every worker busy when a few tests are much longer.
uv run python -B -W error -m pytest tests -q -p no:cacheprovider --cov=src \
  -W error -m "not wall_clock" --cov-append -n auto --dist worksteal
uv run python -B scripts/validate_report.py index.md
uv run python -B scripts/build_site.py --check
uv run python -B scripts/package_pages.py --output test-results/pages
uv run python -B contracts/portfolio_primitives_verifier_v4.py verify-publication-kit --repo-root .
npm ci
cmp site/vendor/dompurify.min.js node_modules/dompurify/dist/purify.min.js
node_modules/.bin/eslint backend/report-control-plane/src scripts/*.mjs site/*.js playwright*.js tests
node_modules/.bin/tsc --noEmit -p publication
npm run format
node_modules/.bin/knip --include files,types
# Report the current control-plane exports and fail if their unused count grows.
node_modules/.bin/knip --include exports --max-issues 16
node_modules/.bin/jscpd --min-lines 12 --min-tokens 80 --threshold 0.2 \
  src scripts backend/report-control-plane/src publication/src site/report.js
npm test
npm run test:browser
