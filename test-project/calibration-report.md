# Real-data Calibration Report (Citation Support Thresholds)

- Generated: 2026-12-19T05:08:51+00:00
- Corpus (read-only): `~/prompts/prompts`
- Assets: 109, assets with >=2 chunks: 97, markdown files: 109
- Pairs: 161 positives / 161 hard negatives
- Method: REAL-ONLY proxy labels: claim = real prose sentence from an asset; positive evidence = best lexically overlapping chunk (Jaccard >= min_overlap) from the same asset (not containing the sentence); negative evidence = best lexically overlapping chunk from another asset in the same category (hard negative).

## Score Distributions

| Class | Count | Min | P10 | P25 | Median | P75 | P90 | Max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Positive (same asset) | 161 | 0.5815 | 0.6692 | 0.7267 | 0.8147 | 0.891 | 0.929 | 0.9968 |
| Negative (cross asset) | 161 | 0.4003 | 0.4997 | 0.5396 | 0.6039 | 0.6514 | 0.7024 | 0.8332 |

## Thresholds

| Setting | Low/error threshold | Weak/pass threshold |
| --- | ---: | ---: |
| Previous (synthetic) | 0.45 | 0.6 |
| Calibrated (real corpus) | 0.58 | 0.7 |

Selection rule: low = largest threshold keeping positive error rate <= 1% (maximizes negatives flagged as low support); weak = largest threshold keeping positive pass rate >= 80% (minimizes hard negatives silently passing); selected weak=0.7, F1=0.8387, precision=0.8725, recall=0.8075.

## Operating Metrics

| Setting | Pos error | Pos weak | Pos pass | Neg error | Neg weak | Neg pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Previous | 0.000 | 0.012 | 0.988 | 0.031 | 0.453 | 0.515 |
| Calibrated | 0.000 | 0.193 | 0.807 | 0.410 | 0.472 | 0.118 |

## Examples

Raw corpus examples are omitted from the public report to avoid leaking private asset text. Run locally with `--include-examples` if you need to inspect them.

## Caveats

- These are proxy labels from real assets, not human-annotated entailment labels; hard negatives from the same category are genuinely similar, so some overlap is expected.
- The calibration covers citation relevance/support, not logical contradiction detection.
- Regenerate after changing embedding model or corpus; thresholds are model-specific.
