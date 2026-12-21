#!/usr/bin/env bash
set -euo pipefail

TESTS_DIR="${EVAL_TESTS_DIR:-/tests}"
python3 -B "$TESTS_DIR/grade.py"
