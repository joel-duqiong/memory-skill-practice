#!/usr/bin/env bash
set -euo pipefail

# Hook/wrapper for OpenSpec archive: ingest archived changes, then health-check.
# Usage: openspec_archive_hook.sh <scope> <openspec_dir>
# Store: MEMORY_DIR env if set, otherwise memory.py default (./.memory).

if [ "$#" -lt 2 ]; then
  echo "usage: $0 <scope> <openspec_dir>" >&2
  exit 64
fi

SCOPE="$1"
OPENSPEC_DIR="$2"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [ -n "${MEMORY_DIR:-}" ]; then
  python3 "$SCRIPT_DIR/memory.py" --store "$MEMORY_DIR" sync-openspec \
    --scope "$SCOPE" --openspec-dir "$OPENSPEC_DIR"
  python3 "$SCRIPT_DIR/memory.py" --store "$MEMORY_DIR" check --scope "$SCOPE"
else
  python3 "$SCRIPT_DIR/memory.py" sync-openspec \
    --scope "$SCOPE" --openspec-dir "$OPENSPEC_DIR"
  python3 "$SCRIPT_DIR/memory.py" check --scope "$SCOPE"
fi
