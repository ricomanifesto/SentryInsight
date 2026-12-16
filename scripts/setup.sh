#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
uv sync --locked --group dev
npm ci
npx playwright install chromium
