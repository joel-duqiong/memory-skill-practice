#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT/test-project"

echo "[1/4] py_compile"
python3 -m py_compile \
  ../memory-skill/scripts/memory.py \
  ../memory-skill/scripts/openspec_ingest.py \
  ../memory-skill/scripts/embeddings.py \
  ../memory-skill/scripts/extract.py

echo "[2/4] end-to-end tests"
python3 -m unittest discover -s tests -q

echo "[3/4] check existing local stores (if present)"
found=0
for store in demo-memory effect-memory openspec-memory benchmark-memory; do
  if [ -f "$store/memory.sqlite3" ]; then
    found=1
    if ! out=$(python3 ../memory-skill/scripts/memory.py --store "$store" check); then
      echo "$out"
      echo "check failed for $store" >&2
      exit 1
    fi
    echo "$out" | python3 -c "import json,sys; d=json.load(sys.stdin); print('  %s: ok=%s errors=%d warnings=%d' % ('$store', d['ok'], len(d['errors']), len(d['warnings'])))"
  fi
done
if [ "$found" -eq 0 ]; then
  echo "  no demo stores found; skipped"
fi

echo "[4/4] gate evaluation report + thresholds"
python3 evaluate_gates.py --check >/dev/null
python3 - <<'PY'
import json
s = json.load(open("gate-report.json", encoding="utf-8"))["summary"]
print(
    "  coverage=%.3f mean_coverage=%.3f hallucination_rate=%.4f decision_accuracy=%.3f "
    "conflict_recall=%.3f baseline_recall=%.3f precision=%.3f fp=%d semantic=%s threshold_gate=%s"
    % (
        s["valid_extraction_coverage"],
        s["mean_extraction_coverage"],
        s["anchor_hallucination_rate"],
        s["gate_decision_accuracy"],
        s["conflict_detection_rate"],
        s["baseline_lexical_conflict_detection_rate"],
        s["conflict_precision"],
        s["conflict_false_positive_count"],
        s["semantic_enabled"],
        s.get("threshold_gate_passed"),
    )
)
PY

echo "ALL CHECKS PASSED"
