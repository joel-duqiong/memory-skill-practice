#!/usr/bin/env python3
"""Automatic P2 gate evaluation report.

Metrics:
  - extraction coverage, anchor-hallucination rate, gate decision accuracy
  - rule conflict detection rate (lexical baseline vs semantic bge-m3 upgrade)
Writes gate-report.json and gate-report.md under test-project/.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
CLI = PROJECT_DIR.parent / "memory-skill" / "scripts" / "memory.py"
FIXTURES = PROJECT_DIR / "fixtures" / "openspec" / "changes"
REPORT_JSON = PROJECT_DIR / "gate-report.json"
REPORT_MD = PROJECT_DIR / "gate-report.md"
DEFAULT_CONFIG = PROJECT_DIR / "gate-config.json"


def run_raw(store: Path, *args, input_text=None):
    command = [sys.executable, str(CLI), "--store", str(store), *args]
    return subprocess.run(
        command,
        input=input_text,
        text=True,
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        cwd=str(PROJECT_DIR),
    )


def run_ok(store: Path, *args, input_text=None):
    proc = run_raw(store, *args, input_text=input_text)
    if proc.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(args)}\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def build_base_facts(effective: str):
    return [
        {
            "kind": "rule", "subject": "order", "relation": "requirement:order_cancellation",
            "object": "系统 SHALL 允许取消待支付订单", "text": "order 规则：允许取消待支付订单",
            "valid_from": effective, "confidence": 0.85, "importance": 0.8,
            "source_ref": "specs/order/spec.md#Requirement: Order cancellation",
        },
        {
            "kind": "test_case", "subject": "order", "relation": "scenario:order_cancellation:cancel_unpaid_order",
            "object": "待支付取消成功", "text": "order 测试场景：待支付订单取消成功",
            "valid_from": effective,
            "source_ref": "specs/order/spec.md#Scenario: Cancel unpaid order",
        },
        {
            "kind": "test_case", "subject": "order", "relation": "scenario:order_cancellation:reject_shipped_order_cancellation",
            "object": "已发货取消被拒", "text": "order 测试场景：已发货订单取消被拒绝",
            "valid_from": effective,
            "source_ref": "specs/order/spec.md#Scenario: Reject shipped order cancellation",
        },
        {
            "kind": "rule", "subject": "order", "relation": "requirement:order_audit_log",
            "object": "记录取消审计日志", "text": "order 规则：记录每次订单取消操作",
            "valid_from": effective,
            "source_ref": "specs/order/spec.md#Requirement: Order audit log",
        },
        {
            "kind": "decision", "subject": "add-order-cancel", "relation": "decision:use_async_event",
            "object": "异步 OrderCancelled 事件", "text": "取消订单后发布 OrderCancelled 事件异步释放库存",
            "valid_from": effective,
            "source_ref": "design.md#Decision: Use async OrderCancelled event",
        },
        {
            "kind": "workflow", "subject": "add-order-cancel", "relation": "workflow:cancel_order_flow",
            "object": "校验→取消→发布事件→释放库存→退款",
            "text": "取消订单流程：校验状态、更新取消、发布事件、释放库存并退款",
            "valid_from": effective,
            "source_ref": "design.md#Workflow: Cancel order flow",
        },
    ]


def evaluate_extraction(workdir: Path):
    store = workdir / "extract-memory"
    run_ok(store, "init")
    change_dir = FIXTURES / "add-order-cancel"
    bundle = run_ok(store, "openspec-bundle", "--change-dir", str(change_dir))
    bundle_path = workdir / "bundle.json"
    bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    anchors = {
        anchor["id"]
        for doc in bundle["documents"]
        for anchor in doc.get("anchors", [])
    }

    base = build_base_facts("2026-12-10")
    cases = []

    def add(name, facts, should_pass, description):
        cases.append(
            {"name": name, "facts": facts, "should_pass": should_pass, "description": description}
        )

    add("valid_full", base, True, "完整合法抽取，覆盖全部 6 个必需 anchor")
    add("missing_requirement", [f for i, f in enumerate(base) if i != 3], False, "漏掉一条 Requirement（Order audit log）")
    add("missing_workflow", base[:-1], False, "漏掉 Workflow 覆盖")
    fake_anchor = [dict(f) for f in base]
    fake_anchor[0]["source_ref"] = "specs/order/spec.md#Requirement: Definitely not real"
    add("fake_anchor", fake_anchor, False, "伪造 source_ref anchor")
    missing_ref = [dict(f) for f in base]
    missing_ref[0].pop("source_ref")
    add("missing_source_ref", missing_ref, False, "缺少 source_ref")
    fake_dates = [dict(f) for f in base]
    fake_dates[0]["valid_from"] = "2026-02-30"
    fake_dates[1]["valid_from"] = "2026-12-15"
    fake_dates[1]["valid_to"] = "2026-12-10"
    add("fake_dates", fake_dates, False, "非法日期 2026-02-30 与 valid_to <= valid_from")
    self_verified = [dict(f) for f in base]
    self_verified[0]["verification_status"] = "verified"
    add("self_verified", self_verified, False, "AI 自声明 verification_status=verified")
    secret_unknown = [dict(f) for f in base]
    secret_unknown[0]["text"] = "token sk-abcdefghijklmnopqrstuvwxyz123456"
    secret_unknown[0]["invented_field"] = "x"
    add("secret_and_unknown_field", secret_unknown, False, "疑似密钥 + 未知字段")

    results = []
    for case in cases:
        extraction_path = workdir / f"extraction-{case['name']}.json"
        extraction_path.write_text(
            json.dumps({"facts": case["facts"]}, ensure_ascii=False), encoding="utf-8"
        )
        proc = run_raw(
            store, "validate-extraction", "--bundle", str(bundle_path), "--extraction", str(extraction_path)
        )
        if not proc.stdout.strip():
            raise SystemExit(f"validate-extraction returned no JSON for {case['name']}: {proc.stderr}")
        validation = json.loads(proc.stdout)
        invalid_refs = sum(
            1
            for fact in case["facts"]
            if not isinstance(fact.get("source_ref"), str) or fact.get("source_ref") not in anchors
        )
        results.append(
            {
                "case": case["name"],
                "description": case["description"],
                "should_pass": case["should_pass"],
                "actual_ok": validation["ok"],
                "gate_correct": validation["ok"] == case["should_pass"],
                "exit_code": proc.returncode,
                "coverage_ratio": validation["coverage_ratio"],
                "required_count": validation["required_count"],
                "covered_required": validation["covered_required"],
                "missing_count": len(validation["missing"]),
                "error_codes": sorted({e["code"] for e in validation["errors"]}),
                "facts_count": len(case["facts"]),
                "invalid_source_ref_facts": invalid_refs,
            }
        )

    total_facts = sum(r["facts_count"] for r in results)
    total_invalid_refs = sum(r["invalid_source_ref_facts"] for r in results)
    valid_result = next(r for r in results if r["case"] == "valid_full")
    summary = {
        "cases": len(results),
        "valid_extraction_coverage": valid_result["coverage_ratio"],
        "mean_coverage_ratio": round(sum(r["coverage_ratio"] for r in results) / len(results), 4),
        "anchor_hallucination_rate": round(total_invalid_refs / total_facts, 4) if total_facts else 0.0,
        "anchor_hallucination_count": total_invalid_refs,
        "total_facts_evaluated": total_facts,
        "gate_decision_accuracy": round(sum(1 for r in results if r["gate_correct"]) / len(results), 4),
        "required_anchors": valid_result["required_count"],
        "error_detection_cases": sum(1 for r in results if r["error_codes"]),
    }
    return {
        "change_id": bundle.get("change_id"),
        "required_anchors": valid_result["required_count"],
        "summary": summary,
        "cases": results,
    }


def evaluate_conflicts(workdir: Path):
    store = workdir / "conflict-memory"
    run_ok(store, "init")
    scope = "project:conflict-eval"
    rules = [
        ("A", "已支付订单可以申请退款"),
        ("B", "完成付款的订单不得办理退款"),
        ("C", "未支付订单可以取消"),
        ("D", "日志禁止打印 Token"),
        ("E", "已发货订单可以取消"),
        ("F", "已发货订单不能取消"),
    ]
    payload = {
        "episode": {"source": "gate-eval:seed", "occurred_at": "2026-12-15", "content": "conflict eval seeds"},
        "facts": [
            {
                "kind": "rule", "subject": f"策略{label}", "relation": f"rule_{label}",
                "object": text, "text": text, "valid_from": "2026-12-15",
            }
            for label, text in rules
        ],
    }
    retained = run_ok(
        store, "retain", "--scope", scope, "--json-file", "-",
        input_text=json.dumps(payload, ensure_ascii=False),
    )
    id_by_label = dict(zip([label for label, _ in rules], retained["inserted"]))
    label_by_id = {v: k for k, v in id_by_label.items()}
    truth_pairs = [
        ("semantic_paraphrase", ("A", "B")),
        ("lexical_opposite", ("E", "F")),
    ]

    embed_proc = run_raw(store, "embed", "--scope", scope)
    semantic_enabled = embed_proc.returncode == 0
    semantic_note = None
    if not semantic_enabled:
        semantic_note = (embed_proc.stderr or embed_proc.stdout).strip()

    baseline = run_ok(store, "review", "--scope", scope)
    review_args = ["review", "--scope", scope]
    if semantic_enabled:
        review_args.append("--semantic")
    reviewed = run_ok(store, *review_args)
    if reviewed.get("semantic_note"):
        semantic_note = reviewed["semantic_note"]

    def pair_key(item):
        return frozenset(item["fact_ids"])

    baseline_map = {pair_key(item): item for item in baseline["potential_rule_conflicts"]}
    detected_map = {pair_key(item): item for item in reviewed["potential_rule_conflicts"]}

    def label_pair(pair_set):
        return sorted(label_by_id.get(fid, fid) for fid in pair_set)

    pair_results = []
    for kind, labels in truth_pairs:
        key = frozenset({id_by_label[labels[0]], id_by_label[labels[1]]})
        item = detected_map.get(key)
        baseline_item = baseline_map.get(key)
        pair_results.append(
            {
                "labels": list(labels),
                "kind": kind,
                "texts": [text for label, text in rules if label in labels],
                "detected": item is not None,
                "baseline_detected": baseline_item is not None,
                "method": item.get("method") if item else None,
                "lexical_similarity": item.get("lexical_similarity") if item else None,
                "semantic_condition_cosine": item.get("semantic_condition_cosine") if item else None,
                "semantic_action_cosine": item.get("semantic_action_cosine") if item else None,
            }
        )

    truth_keys = {
        frozenset({id_by_label[a], id_by_label[b]}) for _, (a, b) in truth_pairs
    }
    false_positives = [
        {
            "labels": label_pair(key),
            "method": item.get("method"),
            "texts": item.get("texts"),
            "lexical_similarity": item.get("lexical_similarity"),
            "semantic_condition_cosine": item.get("semantic_condition_cosine"),
            "semantic_action_cosine": item.get("semantic_action_cosine"),
        }
        for key, item in detected_map.items()
        if key not in truth_keys
    ]
    detected_true = sum(1 for p in pair_results if p["detected"])
    baseline_true = sum(1 for p in pair_results if p["baseline_detected"])
    total_detected = len(detected_map)
    precision = detected_true / total_detected if total_detected else 1.0
    recall = detected_true / len(pair_results) if pair_results else 1.0
    baseline_recall = baseline_true / len(pair_results) if pair_results else 1.0
    summary = {
        "ground_truth_pairs": len(pair_results),
        "detected_true_pairs": detected_true,
        "detected_pairs_total": total_detected,
        "conflict_detection_rate": round(recall, 4),
        "conflict_precision": round(precision, 4),
        "conflict_false_positive_count": len(false_positives),
        "baseline_lexical_conflict_detection_rate": round(baseline_recall, 4),
        "semantic_enabled": semantic_enabled,
        "semantic_note": semantic_note,
    }
    return {
        "rules": [{"label": label, "text": text} for label, text in rules],
        "summary": summary,
        "pairs": pair_results,
        "false_positives": false_positives,
    }


def evaluate_thresholds(summary, config):
    checks = []
    for metric, rule in (config.get("thresholds") or {}).items():
        actual = summary.get(metric)
        if isinstance(rule, dict):
            if "min" in rule:
                checks.append(
                    {
                        "metric": metric,
                        "actual": actual,
                        "op": ">=",
                        "threshold": rule["min"],
                        "passed": actual is not None and actual >= rule["min"],
                    }
                )
            if "max" in rule:
                checks.append(
                    {
                        "metric": metric,
                        "actual": actual,
                        "op": "<=",
                        "threshold": rule["max"],
                        "passed": actual is not None and actual <= rule["max"],
                    }
                )
    if config.get("require_semantic_conflicts"):
        checks.append(
            {
                "metric": "semantic_conflicts_available",
                "actual": summary.get("semantic_enabled"),
                "op": "==",
                "threshold": True,
                "passed": bool(summary.get("semantic_enabled")),
            }
        )
    return {"passed": all(item["passed"] for item in checks), "checks": checks}


def write_markdown(report, path: Path):
    s = report["summary"]
    lines = [
        "# Gate Evaluation Report",
        "",
        f"- Generated: {report['generated_at']}",
        f"- Semantic embedding: {'enabled' if report['conflicts']['summary']['semantic_enabled'] else 'disabled'}",
        f"- Threshold gate passed: {report['threshold_gate']['passed']}",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Valid extraction coverage | {s['valid_extraction_coverage']:.3f} |",
        f"| Mean extraction coverage (all cases) | {s['mean_extraction_coverage']:.3f} |",
        f"| Anchor hallucination rate | {s['anchor_hallucination_rate']:.3f} ({report['extraction']['summary']['anchor_hallucination_count']}/{report['extraction']['summary']['total_facts_evaluated']} facts) |",
        f"| Gate decision accuracy | {s['gate_decision_accuracy']:.3f} |",
        f"| Conflict detection rate (semantic) | {s['conflict_detection_rate']:.3f} |",
        f"| Conflict detection rate (lexical baseline) | {s['baseline_lexical_conflict_detection_rate']:.3f} |",
        f"| Conflict precision | {s['conflict_precision']:.3f} |",
        f"| Conflict false positives | {s['conflict_false_positive_count']} |",
        "",
        "## Threshold Gate",
        "",
        "| Metric | Actual | Rule | Passed |",
        "| --- | ---: | --- | --- |",
    ]
    for item in report["threshold_gate"]["checks"]:
        lines.append(
            f"| {item['metric']} | {item['actual']} | {item['op']} {item['threshold']} | {item['passed']} |"
        )
    lines += [
        "",
        "## Extraction Cases",
        "",
        "| Case | Should pass | Actual ok | Coverage | Missing | Error codes |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for row in report["extraction"]["cases"]:
        lines.append(
            f"| {row['case']} | {row['should_pass']} | {row['actual_ok']} | "
            f"{row['coverage_ratio']:.3f} | {row['missing_count']} | {', '.join(row['error_codes']) or '-'} |"
        )
    lines += [
        "",
        "## Conflict Pairs",
        "",
        "| Pair | Kind | Detected | Baseline | Method | Lexical | Cond cos | Action cos |",
        "| --- | --- | --- | --- | --- | ---: | ---: | ---: |",
    ]
    for row in report["conflicts"]["pairs"]:
        lines.append(
            f"| {' / '.join(row['labels'])} | {row['kind']} | {row['detected']} | {row['baseline_detected']} | "
            f"{row['method'] or '-'} | {row['lexical_similarity'] if row['lexical_similarity'] is not None else '-'} | "
            f"{row['semantic_condition_cosine'] if row['semantic_condition_cosine'] is not None else '-'} | "
            f"{row['semantic_action_cosine'] if row['semantic_action_cosine'] is not None else '-'} |"
        )
    if report["conflicts"]["false_positives"]:
        lines += ["", "### False Positives", ""]
        for fp in report["conflicts"]["false_positives"]:
            lines.append(f"- {' / '.join(fp['labels'])} ({fp['method']}): {fp['texts']}")
    else:
        lines += ["", "False positives: 0"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Evaluate memory-skill gates and optionally enforce thresholds")
    parser.add_argument("--check", action="store_true", help="Exit 2 if threshold gate fails")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Threshold config JSON")
    parser.add_argument("--json-out", dest="json_out", default=str(REPORT_JSON))
    parser.add_argument("--md-out", dest="md_out", default=str(REPORT_MD))
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="gate-eval-") as tmp:
        workdir = Path(tmp)
        extraction = evaluate_extraction(workdir)
        conflicts = evaluate_conflicts(workdir)

    summary = {
        "valid_extraction_coverage": extraction["summary"]["valid_extraction_coverage"],
        "mean_extraction_coverage": extraction["summary"]["mean_coverage_ratio"],
        "anchor_hallucination_rate": extraction["summary"]["anchor_hallucination_rate"],
        "gate_decision_accuracy": extraction["summary"]["gate_decision_accuracy"],
        "conflict_detection_rate": conflicts["summary"]["conflict_detection_rate"],
        "baseline_lexical_conflict_detection_rate": conflicts["summary"]["baseline_lexical_conflict_detection_rate"],
        "conflict_precision": conflicts["summary"]["conflict_precision"],
        "conflict_false_positive_count": conflicts["summary"]["conflict_false_positive_count"],
        "semantic_enabled": conflicts["summary"]["semantic_enabled"],
    }
    config = {}
    config_path = Path(args.config)
    if config_path.is_file():
        config = json.loads(config_path.read_text(encoding="utf-8"))
    threshold_gate = evaluate_thresholds(summary, config)
    summary["threshold_gate_passed"] = threshold_gate["passed"]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "description": "Synthetic gate evaluation: extraction coverage/anchor hallucination/conflict detection. Not a production accuracy benchmark.",
        "extraction": extraction,
        "conflicts": conflicts,
        "threshold_gate": threshold_gate,
        "summary": summary,
    }
    json_out = Path(args.json_out)
    md_out = Path(args.md_out)
    json_out.parent.mkdir(parents=True, exist_ok=True)
    md_out.parent.mkdir(parents=True, exist_ok=True)
    json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_markdown(report, md_out)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\nThreshold gate passed: {threshold_gate['passed']}")
    print(f"Saved report -> {json_out}")
    print(f"Saved markdown -> {md_out}")
    if args.check and not threshold_gate["passed"]:
        print("THRESHOLD GATE FAILED", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
