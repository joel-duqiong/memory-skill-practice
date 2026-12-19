# Gate Evaluation Report

- Generated: 2026-12-19T05:09:31+00:00
- Semantic embedding: enabled
- Threshold gate passed: True

## Summary

| Metric | Value |
| --- | ---: |
| Valid extraction coverage | 1.000 |
| Mean extraction coverage (all cases) | 0.917 |
| Anchor hallucination rate | 0.043 (2/46 facts) |
| Gate decision accuracy | 1.000 |
| Conflict detection rate (semantic) | 1.000 |
| Conflict detection rate (lexical baseline) | 0.500 |
| Conflict precision | 1.000 |
| Conflict false positives | 0 |

## Threshold Gate

| Metric | Actual | Rule | Passed |
| --- | ---: | --- | --- |
| valid_extraction_coverage | 1.0 | >= 0.95 | True |
| mean_extraction_coverage | 0.9166 | >= 0.85 | True |
| anchor_hallucination_rate | 0.0435 | <= 0.1 | True |
| gate_decision_accuracy | 1.0 | >= 1.0 | True |
| conflict_detection_rate | 1.0 | >= 0.9 | True |
| conflict_precision | 1.0 | >= 0.99 | True |
| conflict_false_positive_count | 0 | <= 0 | True |
| semantic_conflicts_available | True | == True | True |

## Extraction Cases

| Case | Should pass | Actual ok | Coverage | Missing | Error codes |
| --- | --- | --- | ---: | ---: | --- |
| valid_full | True | True | 1.000 | 0 | - |
| missing_requirement | False | False | 0.833 | 1 | - |
| missing_workflow | False | False | 0.833 | 1 | - |
| fake_anchor | False | False | 0.833 | 1 | unknown_source_ref |
| missing_source_ref | False | False | 0.833 | 1 | missing_source_ref |
| fake_dates | False | False | 1.000 | 0 | invalid_valid_from, invalid_validity |
| self_verified | False | False | 1.000 | 0 | self_claimed_verification |
| secret_and_unknown_field | False | False | 1.000 | 0 | secret_detected, unknown_fields |

## Conflict Pairs

| Pair | Kind | Detected | Baseline | Method | Lexical | Cond cos | Action cos |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| A / B | semantic_paraphrase | True | False | semantic | 0.05 | 0.925 | 0.96 |
| E / F | lexical_opposite | True | True | lexical+semantic | 0.364 | 1.0 | 1.0 |

False positives: 0
