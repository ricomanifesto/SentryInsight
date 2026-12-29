#!/usr/bin/env bash
set -euo pipefail

# With no argument, run every check. CI runs each part on its own runner:
#   static          Python, site and Node checks that need no browser
#   timed-tests     Python tests with a real time limit
#   tests <n/count> one share of the other Python tests
#   coverage <file> the coverage limit over the results of every test run
#   browser         rendered page tests
cd "$(dirname "$0")/.."

export PYTHONDONTWRITEBYTECODE=1

install_python() {
  uv lock --check
  uv sync --group dev --frozen
}

python_static() {
  uv run ruff check .
  uv run black --check .
  uv run ty check
  uv run mypy
  uv run vulture src scripts main.py --min-confidence 90
}

# Prepare the same explicit, hash-verified tokenizer cache used by the manual
# verification workflow, including on clean CI runners with no inherited cache.
prepare_tokenizer() {
  export TIKTOKEN_CACHE_DIR="${TIKTOKEN_CACHE_DIR:-$PWD/test-results/tokenizer}"
  uv run python -B -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'
}

# Tests with a real time limit run alone, so busy workers cannot slow them down.
timed_tests() {
  uv run python -B -W error -m pytest tests -q -p no:cacheprovider --cov=src \
    -W error -m wall_clock --cov-report= --cov-fail-under=0
}

# Every other test. The whole suite adds to the timed coverage and applies the
# limit. A shard only records its coverage, because the limit needs all of them.
# The interpreter's -W error does not reach pytest-xdist workers, so pytest needs
# its own. worksteal keeps every worker busy when a few tests are much longer.
parallel_tests() {
  local coverage=(--cov-append)
  if [[ $# -gt 0 ]]; then
    coverage=(--cov-report= --cov-fail-under=0 --shard "$1")
  fi
  uv run python -B -W error -m pytest tests -q -p no:cacheprovider --cov=src \
    -W error -m "not wall_clock" -n auto --dist worksteal "${coverage[@]}"
}

package_site() {
  uv run python -B scripts/package_pages.py --output test-results/pages
}

site_checks() {
  uv run python -B scripts/validate_report.py index.md
  uv run python -B scripts/build_site.py --check
  package_site
  uv run python -B contracts/portfolio_primitives_verifier_v4.py verify-publication-kit --repo-root .
}

node_checks() {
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
}

browser_tests() {
  npm run test:browser
}

part="${1:-all}"
[[ $# -eq 0 ]] || shift
case "$part" in
  all)
    install_python
    python_static
    prepare_tokenizer
    timed_tests
    parallel_tests
    site_checks
    node_checks
    browser_tests
    ;;
  static)
    install_python
    python_static
    site_checks
    node_checks
    ;;
  timed-tests)
    install_python
    prepare_tokenizer
    timed_tests
    ;;
  tests)
    install_python
    prepare_tokenizer
    parallel_tests "${1:?Name a share of the tests, such as 1/3}"
    ;;
  coverage)
    install_python
    uv run coverage combine "${@:?Name the coverage files to combine}"
    uv run coverage report
    ;;
  browser)
    install_python
    package_site
    browser_tests
    ;;
  *)
    echo "Unknown part: $part" >&2
    exit 2
    ;;
esac
