#!/usr/bin/env bash
# Stage plugins/financialfilings/ alongside the repo-root evals/ suite in a
# temporary directory and run `claude plugin eval`, writing results back under
# evals/results/. Keeping evals/ outside plugins/financialfilings/ prevents the
# Claude plugin directory from bundling test mocks and shell snippets into the
# published plugin.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLUGIN_SRC="$ROOT/plugins/financialfilings"
EVALS_SRC="$ROOT/evals"
RESULTS_ROOT="$EVALS_SRC/results"
STAMP="$(date -u +%Y-%m-%dT%H-%M-%SZ)"
OUT_DIR="$RESULTS_ROOT/$STAMP"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/ff-plugin-eval.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

cp -R "$PLUGIN_SRC/." "$TMP_DIR/"
mkdir -p "$TMP_DIR/evals"
rsync -a --exclude 'results/' "$EVALS_SRC/" "$TMP_DIR/evals/"
mkdir -p "$OUT_DIR"

exec claude plugin eval "$TMP_DIR" --output-dir "$OUT_DIR" "$@"
