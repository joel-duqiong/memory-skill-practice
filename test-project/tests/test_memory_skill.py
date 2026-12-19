#!/usr/bin/env python3
"""End-to-end tests for memory-skill.

The test project is intentionally separate from the skill package and keeps all
runtime data in temporary stores; it never touches the primary personal prompt workspace.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

PRACTICE_ROOT = Path(__file__).resolve().parents[2]
CLI = PRACTICE_ROOT / "memory-skill" / "scripts" / "memory.py"
EXTRACT = PRACTICE_ROOT / "memory-skill" / "scripts" / "extract.py"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class MemorySkillTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-skill-test-")
        self.store = Path(self._tmp.name) / "memory"
        self.run_cli("init")

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, *args, input_text=None, expect_ok=True):
        proc = self.run_cli_raw(*args, input_text=input_text)
        if expect_ok and proc.returncode != 0:
            self.fail(
                f"command failed ({proc.returncode}): {' '.join(proc.args)}\n"
                f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
            )
        if not proc.stdout.strip():
            return None
        return json.loads(proc.stdout)

    def run_cli_raw(self, *args, input_text=None):
        command = [sys.executable, str(CLI), "--store", str(self.store), *args]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            command,
            input=input_text,
            text=True,
            capture_output=True,
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
        )

    def retain_json(self, scope, facts, episode=None, occurred_at="2026-12-19"):
        payload = {"facts": facts}
        payload["episode"] = episode or {
            "source": "chat:2026-12-19",
            "occurred_at": occurred_at,
            "content": "test episode",
        }
        return self.run_cli(
            "retain", "--scope", scope, "--json-file", "-", input_text=json.dumps(payload, ensure_ascii=False)
        )

    def ids(self, result):
        return [item["id"] for item in result["items"]]

    def test_01_init_heuristic_retain_recall_scope_isolation(self):
        out = self.run_cli(
            "retain",
            "--scope", "project:alpha",
            "--source", "chat:1",
            "--occurred-at", "2026-12-19",
            "--text", "Bob 喜欢先写测试再写代码。Bob 决定采用 SQLite。",
        )
        self.assertEqual(out["count"], 2)
        self.assertEqual(len(out["inserted"]), 2)
        self.assertTrue((self.store / "memory.sqlite3").exists())
        self.assertTrue((self.store / "events.jsonl").exists())

        res = self.run_cli(
            "recall", "Bob 测试", "--scope", "project:alpha",
            "--as-of", "2026-12-19", "-k", "5",
        )
        self.assertGreaterEqual(res["count"], 1, res)
        top = res["items"][0]
        self.assertEqual(top["kind"], "preference")
        self.assertEqual(top["subject"], "Bob")
        self.assertEqual(top["relation"], "prefers")
        self.assertIn("先写测试", top["text"])
        self.assertGreater(top["score"], 0)

        # A query without the entity name should only recall the matching fact.
        focus = self.run_cli("recall", "先写测试", "--scope", "project:alpha", "--as-of", "2026-12-19")
        self.assertEqual(focus["count"], 1, focus)
        self.assertEqual(focus["items"][0]["id"], top["id"])

        res = self.run_cli("recall", "SQLite", "--scope", "project:alpha", "--as-of", "2026-12-19")
        self.assertEqual(res["count"], 1, res)
        self.assertEqual(res["items"][0]["kind"], "decision")
        self.assertEqual(res["items"][0]["object"], "SQLite")

        other = self.run_cli("recall", "Bob 测试", "--scope", "project:beta", "--as-of", "2026-12-19")
        self.assertEqual(other["count"], 0)

        none = self.run_cli("recall", "量子计算", "--scope", "project:alpha", "--as-of", "2026-12-19")
        self.assertEqual(none["count"], 0)

    def test_02_temporal_conflict_duplicate_history_and_changed(self):
        first = self.retain_json(
            "project:foo",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_answer_style",
                    "object": "详细解释",
                    "text": "Alice 偏好详细解释",
                    "valid_from": "2026-12-01",
                    "confidence": 0.85,
                    "importance": 0.8,
                    "aliases": ["A 同学"],
                }
            ],
            episode={"source": "chat:1", "occurred_at": "2026-12-01", "content": "Alice 之前偏好详细解释"},
        )
        f1 = first["inserted"][0]

        hist = self.run_cli(
            "recall", "Alice 回答风格", "--scope", "project:foo",
            "--as-of", "2026-12-10", "--mode", "as_of",
        )
        self.assertEqual(self.ids(hist), [f1], hist)

        dup = self.retain_json(
            "project:foo",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_answer_style",
                    "object": "详细解释",
                    "text": "Alice 偏好详细解释",
                    "valid_from": "2026-12-01",
                    "confidence": 0.95,
                    "source": "ignored-in-fact",
                }
            ],
            episode={"source": "chat:2", "occurred_at": "2026-12-02", "content": "重复偏好"},
        )
        self.assertEqual(dup["inserted"], [])
        self.assertEqual(dup["duplicates"], [f1], dup)

        stats = self.run_cli("stats")
        total_facts = sum(row["n"] for row in stats["facts_by_kind_status"])
        self.assertEqual(total_facts, 1, stats)

        second = self.retain_json(
            "project:foo",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_answer_style",
                    "object": "简洁、先给结论",
                    "text": "Alice 偏好简洁回答，先给结论",
                    "valid_from": "2026-12-15",
                    "confidence": 0.92,
                    "importance": 0.85,
                }
            ],
            episode={"source": "chat:3", "occurred_at": "2026-12-15", "content": "Alice 改成偏好简洁回答"},
        )
        f2 = second["inserted"][0]
        self.assertEqual(second["superseded"], [f1], second)

        current = self.run_cli(
            "recall", "Alice 回答风格", "--scope", "project:foo", "--as-of", "2026-12-19"
        )
        self.assertEqual(self.ids(current), [f2], current)
        self.assertIsNone(current["items"][0]["valid_to"])
        self.assertEqual(current["conflicts"], [])

        old = self.run_cli(
            "recall", "Alice 回答风格", "--scope", "project:foo",
            "--as-of", "2026-12-10", "--mode", "as_of",
        )
        self.assertEqual(self.ids(old), [f1], old)
        self.assertEqual(old["items"][0]["valid_to"], "2026-12-15")
        self.assertEqual(old["items"][0]["status"], "superseded")

        changed = self.run_cli(
            "recall", "Alice", "--scope", "project:foo",
            "--mode", "changed", "--since", "2026-12-14", "--as-of", "2026-12-19",
        )
        self.assertEqual(set(self.ids(changed)), {f1, f2}, changed)

        ev = self.run_cli("evidence", f1)
        self.assertEqual(ev["fact"]["status"], "superseded")
        self.assertEqual(ev["fact"]["superseded_by"], f2)
        self.assertEqual(ev["episode"]["source"], "chat:1")
        self.assertIn("详细解释", ev["episode"]["content"])

        # Alias lookup should also match the entity when the query uses an alias.
        alias = self.run_cli(
            "recall", "A 同学回答风格", "--scope", "project:foo", "--as-of", "2026-12-19"
        )
        self.assertEqual(self.ids(alias), [f2], alias)

    def test_03_non_functional_multi_value_relation(self):
        out = self.retain_json(
            "project:colors",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "likes_color",
                    "object": "蓝色",
                    "text": "Alice 喜欢蓝色",
                    "valid_from": "2026-12-01",
                    "functional": False,
                },
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "likes_color",
                    "object": "绿色",
                    "text": "Alice 喜欢绿色",
                    "valid_from": "2026-12-05",
                    "functional": False,
                },
            ],
        )
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["superseded"], [])
        res = self.run_cli(
            "recall", "Alice 喜欢", "--scope", "project:colors", "--as-of", "2026-12-19"
        )
        self.assertEqual(res["count"], 2, res)
        self.assertEqual(res["conflicts"], [])
        self.assertTrue(all(item["status"] == "active" for item in res["items"]))

    def test_04_reflect_observation_and_kind_filter(self):
        out = self.retain_json(
            "project:team",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_answer_style",
                    "object": "简洁回答",
                    "text": "Alice 偏好简洁回答",
                    "valid_from": "2026-12-18",
                },
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_structure",
                    "object": "先给结论",
                    "text": "Alice 希望回答先给结论",
                    "valid_from": "2026-12-18",
                },
            ],
        )
        f1, f2 = out["inserted"]

        bundle = self.run_cli("reflect", "--scope", "project:team", "--topic", "Alice", "--as-of", "2026-12-19")
        self.assertEqual(bundle["mode"], "evidence_bundle")
        self.assertEqual({row["id"] for row in bundle["evidence"]}, {f1, f2}, bundle)

        saved = self.run_cli(
            "reflect",
            "--scope", "project:team",
            "--kind", "observation",
            "--topic", "回答风格",
            "--text", "Alice 的协作偏好是简洁回答，先给结论",
            "--evidence", f"{f1},{f2}",
        )
        oid = saved["observation"]["id"]
        self.assertEqual(saved["observation"]["evidence_ids"], [f1, f2])

        res = self.run_cli(
            "recall", "协作偏好", "--scope", "project:team", "--as-of", "2026-12-19"
        )
        self.assertGreaterEqual(res["count"], 2, res)
        top = res["items"][0]
        self.assertEqual(top["layer"], "observation")
        self.assertEqual(top["id"], oid)
        self.assertEqual(top["evidence_ids"], [f1, f2])

        only_obs = self.run_cli(
            "recall", "协作偏好", "--scope", "project:team", "--as-of", "2026-12-19",
            "--kind", "observation",
        )
        self.assertTrue(only_obs["items"])
        self.assertTrue(all(item["layer"] == "observation" for item in only_obs["items"]))

        ev = self.run_cli("evidence", oid)
        self.assertEqual(len(ev["evidence"]), 2)

        mm = self.run_cli(
            "reflect",
            "--scope", "project:team",
            "--kind", "mental_model",
            "--topic", "协作方式",
            "--text", "与 Alice 协作时默认结论先行、少铺垫",
            "--evidence", f1,
        )
        mm_id = mm["observation"]["id"]
        mm_only = self.run_cli(
            "recall", "协作方式", "--scope", "project:team", "--as-of", "2026-12-19",
            "--kind", "mental_model",
        )
        self.assertTrue(any(item["id"] == mm_id for item in mm_only["items"]), mm_only)

        # Expired observation must not be recalled.
        self.run_cli(
            "reflect",
            "--scope", "project:team",
            "--kind", "observation",
            "--topic", "临时观察",
            "--text", "临时观察：本周先冻结需求",
            "--evidence", f1,
            "--expires-at", "2026-12-10",
        )
        expired = self.run_cli(
            "recall", "冻结需求", "--scope", "project:team", "--as-of", "2026-12-19"
        )
        self.assertEqual(expired["count"], 0, expired)

    def test_05_correct_forget_export_and_audit(self):
        out = self.retain_json(
            "project:beta",
            [
                {
                    "kind": "decision",
                    "subject": "Bob",
                    "relation": "decided_database",
                    "object": "SQLite",
                    "text": "Bob 决定采用 SQLite",
                    "valid_from": "2026-12-01",
                }
            ],
        )
        f1 = out["inserted"][0]

        fixed = self.run_cli(
            "correct", f1,
            "--text", "Bob 决定采用 PostgreSQL",
            "--object", "PostgreSQL",
            "--source", "manual:correction",
            "--valid-from", "2026-12-18",
        )
        f2 = fixed["new_id"]
        self.assertEqual(fixed["old_id"], f1)

        ev_old = self.run_cli("evidence", f1)
        self.assertEqual(ev_old["fact"]["status"], "invalidated")
        self.assertEqual(ev_old["fact"]["superseded_by"], f2)

        cur = self.run_cli(
            "recall", "Bob 决定", "--scope", "project:beta", "--as-of", "2026-12-19"
        )
        self.assertEqual(self.ids(cur), [f2], cur)
        self.assertEqual(cur["items"][0]["object"], "PostgreSQL")

        export_path = Path(self._tmp.name) / "memory.md"
        exported = self.run_cli("export", "--scope", "project:beta", "--out", str(export_path))
        self.assertEqual(exported["facts"], 2)
        markdown = export_path.read_text(encoding="utf-8")
        self.assertIn("Local Memory Export", markdown)
        self.assertIn(f1, markdown)
        self.assertIn(f2, markdown)
        self.assertIn("PostgreSQL", markdown)

        forgotten = self.run_cli("forget", f2)
        self.assertEqual(forgotten["forgotten"], [f2])
        after = self.run_cli(
            "recall", "Bob 决定", "--scope", "project:beta", "--as-of", "2026-12-19"
        )
        self.assertEqual(after["count"], 0, after)

        events = [
            json.loads(line)
            for line in (self.store / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        event_names = [event["event"] for event in events]
        for name in ("retain", "correct", "forget"):
            self.assertIn(name, event_names)

    def test_06_heuristic_extractor_cli_and_freeform_fact(self):
        proc = subprocess.run(
            [
                sys.executable,
                str(EXTRACT),
                "--text",
                "Alice prefers concise answers. Alice works at Acme. 今天天气不错。",
            ],
            text=True,
            capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        kinds = [f["kind"] for f in data["facts"]]
        self.assertEqual(kinds, ["preference", "fact", "fact"], data)

        # Freeform fact without subject/relation still stores and recalls.
        out = self.retain_json(
            "project:notes",
            [{"kind": "experience", "text": "发布前先执行数据库迁移并检查回滚脚本"}],
        )
        fid = out["inserted"][0]
        res = self.run_cli(
            "recall", "数据库迁移", "--scope", "project:notes", "--as-of", "2026-12-19"
        )
        self.assertEqual(self.ids(res), [fid], res)

        # Dedupe freeform facts too.
        dup = self.retain_json(
            "project:notes",
            [{"kind": "experience", "text": "发布前先执行数据库迁移并检查回滚脚本"}],
        )
        self.assertEqual(dup["duplicates"], [fid], dup)
        self.assertEqual(dup["inserted"], [])

    def test_07_optional_local_embedding_hybrid_recall(self):
        try:
            with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"local Ollama not available: {exc}")

        out = self.retain_json(
            "project:semantic",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_answer_style",
                    "object": "简洁回答，先给结论",
                    "text": "Alice 偏好简洁回答，先给结论",
                    "valid_from": "2026-12-15",
                },
                {
                    "kind": "preference",
                    "subject": "Bob",
                    "relation": "prefers_workflow",
                    "object": "先写测试再写代码",
                    "text": "Bob 喜欢先写测试再写代码",
                    "valid_from": "2026-12-15",
                },
            ],
        )
        alice_id, bob_id = out["inserted"]

        embedded = self.run_cli("embed", "--scope", "project:semantic")
        self.assertEqual(embedded["model"], "bge-m3")
        self.assertEqual(embedded["embedded"], 2, embedded)

        # Paraphrase query shares no content tokens with the target fact.
        res = self.run_cli(
            "recall", "说话怎么不绕弯子", "--scope", "project:semantic",
            "--as-of", "2026-12-19", "--hybrid", "-k", "3",
        )
        self.assertTrue(res["hybrid_active"], res)
        self.assertTrue(res["items"], res)
        self.assertEqual(res["items"][0]["id"], alice_id, res)
        self.assertIn("semantic_cosine", res["items"][0])
        self.assertNotEqual(res["items"][0]["id"], bob_id)

        # Without --hybrid the same paraphrase has no lexical/entity match.
        lexical = self.run_cli(
            "recall", "说话怎么不绕弯子", "--scope", "project:semantic",
            "--as-of", "2026-12-19",
        )
        self.assertEqual(lexical["count"], 0, lexical)

    def test_08_verification_dispute_review_and_recall_warnings(self):
        out = self.retain_json(
            "project:verify",
            [
                {
                    "kind": "preference",
                    "subject": "Alice",
                    "relation": "prefers_answer_style",
                    "object": "简洁回答",
                    "text": "Alice 偏好简洁回答",
                    "valid_from": "2026-12-15",
                    "confidence": 0.9,
                    "source_trust": 0.8,
                },
                {
                    "kind": "decision",
                    "subject": "Bob",
                    "relation": "decided_db",
                    "object": "SQLite",
                    "text": "Bob 决定采用 SQLite",
                    "valid_from": "2026-12-15",
                    "confidence": 0.8,
                },
                {
                    "kind": "fact",
                    "subject": "环境",
                    "relation": "deploy_env",
                    "object": "staging",
                    "text": "测试部署环境使用 staging",
                    "valid_from": "2026-12-15",
                    "confidence": 0.5,
                },
            ],
        )
        f1, f2, f3 = out["inserted"]

        before = self.run_cli(
            "recall", "Alice 回答", "--scope", "project:verify", "--as-of", "2026-12-19"
        )
        self.assertEqual(len(before["items"]), 1, before)
        self.assertEqual(before["items"][0]["verification_status"], "unverified")
        self.assertAlmostEqual(before["items"][0]["source_trust"], 0.8)
        self.assertEqual(before["warnings"], [])
        base_score = before["items"][0]["score"]

        disputed = self.run_cli("dispute", f1, "--reason", "用户说这条已经过时")
        self.assertEqual(disputed["fact"]["verification_status"], "disputed")
        self.assertEqual(disputed["fact"]["verification_note"], "用户说这条已经过时")

        after = self.run_cli(
            "recall", "Alice 回答", "--scope", "project:verify", "--as-of", "2026-12-19"
        )
        self.assertEqual(after["items"][0]["verification_status"], "disputed")
        self.assertLess(after["items"][0]["score"], base_score)
        self.assertEqual(len(after["warnings"]), 1, after)
        self.assertIn(f1, after["warnings"][0])

        excluded = self.run_cli(
            "recall", "Alice 回答", "--scope", "project:verify", "--as-of", "2026-12-19",
            "--exclude-disputed",
        )
        self.assertEqual(excluded["count"], 0, excluded)

        # Disputed facts are excluded from reflect evidence bundles.
        bundle = self.run_cli("reflect", "--scope", "project:verify", "--topic", "Alice")
        self.assertNotIn(f1, {item["id"] for item in bundle["evidence"]})

        review = self.run_cli("review", "--scope", "project:verify")
        review_ids = {item["id"] for item in review["items"]}
        self.assertIn(f1, review_ids)
        self.assertIn(f3, review_ids)  # low-confidence unverified fact
        self.assertNotIn(f2, review_ids)
        self.assertEqual(review["conflicts"], [])

        disputed_only = self.run_cli("review", "--scope", "project:verify", "--status", "disputed")
        self.assertEqual([item["id"] for item in disputed_only["items"]], [f1])

        verified = self.run_cli(
            "verify", f1, "--note", "已与用户确认", "--source-trust", "0.95"
        )
        self.assertEqual(verified["fact"]["verification_status"], "verified")
        self.assertIsNotNone(verified["fact"]["verified_at"])
        self.assertAlmostEqual(verified["fact"]["source_trust"], 0.95)

        clean = self.run_cli(
            "recall", "Alice 回答", "--scope", "project:verify", "--as-of", "2026-12-19"
        )
        self.assertEqual(clean["warnings"], [])
        self.assertEqual(clean["items"][0]["verification_status"], "verified")
        self.assertGreater(clean["items"][0]["score"], base_score)

        disputed_after = self.run_cli(
            "review", "--scope", "project:verify", "--status", "disputed"
        )
        self.assertEqual(disputed_after["count"], 0)

    def test_09_openspec_knowledge_flywheel_ingest_docs_and_temporal_update(self):
        scope = "project:shop"
        change_dir = FIXTURES / "openspec" / "changes" / "add-order-cancel"
        archive_dir = (
            FIXTURES / "openspec" / "changes" / "archive" / "2026-12-19-update-order-cancel"
        )

        first = self.run_cli(
            "ingest-openspec", "--scope", scope,
            "--change-dir", str(change_dir), "--effective-date", "2026-12-10",
        )
        self.assertEqual(first["docs"], 4, first)
        self.assertEqual(len(first["facts"]["inserted"]), 6, first)
        self.assertEqual(first["facts"]["superseded"], [])
        ids = first["facts"]["inserted"]
        old_rule, old_scen_cancel, old_scen_reject, old_audit, old_decision, old_workflow = ids

        rules = self.run_cli(
            "recall", "订单", "--scope", scope, "--as-of", "2026-12-15", "--kind", "rule",
        )
        self.assertEqual({item["id"] for item in rules["items"]}, {old_rule, old_audit}, rules)

        mix = self.run_cli(
            "recall", "取消订单 待支付", "--scope", scope, "--as-of", "2026-12-15", "-k", "10",
        )
        kinds = {item["kind"] for item in mix["items"]}
        self.assertIn("rule", kinds)
        self.assertIn("test_case", kinds)
        self.assertIn(old_rule, self.ids(mix))

        decision = self.run_cli(
            "recall", "异步释放库存", "--scope", scope, "--as-of", "2026-12-15", "--kind", "decision",
        )
        self.assertEqual(self.ids(decision), [old_decision], decision)
        workflow = self.run_cli(
            "recall", "校验订单状态", "--scope", scope, "--as-of", "2026-12-15", "--kind", "workflow",
        )
        self.assertEqual(self.ids(workflow), [old_workflow], workflow)

        docs = self.run_cli("search-docs", "OrderCancelled 异步", "--scope", scope)
        self.assertGreaterEqual(docs["count"], 1, docs)
        self.assertEqual(docs["items"][0]["doc_type"], "design")
        self.assertIn("OrderCancelled", docs["items"][0]["snippet"])

        audit_docs = self.run_cli("search-docs", "审计日志", "--scope", scope)
        self.assertGreaterEqual(audit_docs["count"], 1, audit_docs)
        self.assertIn(
            "proposal", {item["doc_type"] for item in audit_docs["items"]}
        )

        stats = self.run_cli("stats")
        self.assertEqual(stats["documents"], 4)
        self.assertEqual(stats["changes"], 1)
        total_facts = sum(row["n"] for row in stats["facts_by_kind_status"])
        self.assertEqual(total_facts, 6)

        # Re-ingesting the same change must upsert docs and dedupe facts.
        duplicate = self.run_cli(
            "ingest-openspec", "--scope", scope,
            "--change-dir", str(change_dir), "--effective-date", "2026-12-10",
        )
        self.assertEqual(duplicate["docs"], 4)
        self.assertEqual(duplicate["facts"]["inserted"], [])
        self.assertEqual(set(duplicate["facts"]["duplicates"]), set(ids), duplicate)
        stats = self.run_cli("stats")
        self.assertEqual(stats["documents"], 4)
        total_facts = sum(row["n"] for row in stats["facts_by_kind_status"])
        self.assertEqual(total_facts, 6)

        # Archived MODIFIED/REMOVED change: date comes from archive dir name.
        archived = self.run_cli(
            "ingest-openspec", "--scope", scope, "--change-dir", str(archive_dir),
        )
        self.assertTrue(archived["archived"], archived)
        self.assertEqual(archived["effective_date"], "2026-12-19")
        self.assertEqual(archived["docs"], 1)
        self.assertEqual(len(archived["facts"]["inserted"]), 2, archived)
        new_rule, new_scen_cancel = archived["facts"]["inserted"]
        self.assertEqual(set(archived["facts"]["superseded"]), {old_rule, old_scen_cancel}, archived)
        self.assertEqual(archived["removed_fact_ids"], [old_audit])

        current = self.run_cli(
            "recall", "取消订单", "--scope", scope, "--as-of", "2026-12-19", "--kind", "rule",
        )
        self.assertEqual(self.ids(current), [new_rule], current)
        self.assertIn("先释放库存再标记订单为已取消", current["items"][0]["text"])

        historical = self.run_cli(
            "recall", "取消订单", "--scope", scope, "--mode", "as_of",
            "--as-of", "2026-12-15", "--kind", "rule",
        )
        self.assertEqual(self.ids(historical), [old_rule], historical)

        changed = self.run_cli(
            "recall", "订单", "--scope", scope, "--mode", "changed",
            "--since", "2026-12-18", "--as-of", "2026-12-19", "--kind", "rule",
        )
        self.assertIn(old_rule, self.ids(changed))
        self.assertIn(new_rule, self.ids(changed))

        # Removed requirement is invalidated; its evidence keeps the reason.
        audit_current = self.run_cli(
            "recall", "审计日志", "--scope", scope, "--as-of", "2026-12-19", "--kind", "rule",
        )
        self.assertEqual(audit_current["count"], 0, audit_current)
        ev = self.run_cli("evidence", old_audit)
        self.assertEqual(ev["fact"]["status"], "invalidated")
        self.assertIn("removed by openspec:update-order-cancel", ev["fact"]["verification_note"])

        # Unchanged requirement/scenario remain active.
        unchanged = self.run_cli(
            "recall", "已发货", "--scope", scope, "--as-of", "2026-12-19", "--kind", "test_case",
        )
        self.assertEqual(self.ids(unchanged), [old_scen_reject], unchanged)
        new_scen = self.run_cli(
            "recall", "先释放库存", "--scope", scope, "--as-of", "2026-12-19", "--kind", "test_case",
        )
        self.assertEqual(self.ids(new_scen), [new_scen_cancel], new_scen)

    def test_10_openspec_bundle_doc_embedding_and_hybrid_search(self):
        change_dir = FIXTURES / "openspec" / "changes" / "add-order-cancel"
        bundle = self.run_cli("openspec-bundle", "--change-dir", str(change_dir))
        self.assertEqual(len(bundle["documents"]), 4)
        self.assertEqual(
            {doc["doc_type"] for doc in bundle["documents"]},
            {"proposal", "design", "tasks", "spec"},
        )
        self.assertIn("facts", bundle["fact_schema"])
        self.assertEqual(bundle["change_id"], "add-order-cancel")

        try:
            with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"local Ollama not available: {exc}")

        scope = "project:docsearch"
        ingested = self.run_cli(
            "ingest-openspec", "--scope", scope,
            "--change-dir", str(change_dir), "--effective-date", "2026-12-10",
        )
        self.assertEqual(ingested["docs"], 4)

        lexical = self.run_cli("search-docs", "OrderCancelled 异步", "--scope", scope)
        self.assertEqual(lexical["items"][0]["doc_type"], "design")

        embedded = self.run_cli("embed", "--scope", scope)
        self.assertGreater(embedded["embedded"], 6, embedded)
        self.assertTrue(any("#" in obj_id for obj_id in embedded["ids"]), embedded)

        hybrid = self.run_cli(
            "search-docs", "怎样避免退款流程卡住主流程？", "--scope", scope, "--hybrid",
        )
        self.assertTrue(hybrid["hybrid_active"], hybrid)
        self.assertGreaterEqual(hybrid["count"], 1, hybrid)
        self.assertEqual(hybrid["items"][0]["doc_type"], "design")
        self.assertIn("semantic_cosine", hybrid["items"][0])

        stats = self.run_cli("stats")
        self.assertEqual(stats["embeddings"], embedded["embedded"])

    def test_11_potential_rule_conflict_detection(self):
        scope = "project:rules"
        out = self.retain_json(
            scope,
            [
                {
                    "kind": "rule", "subject": "策略A", "relation": "shipped_cancel_a",
                    "object": "可以取消", "text": "已发货订单可以取消",
                    "valid_from": "2026-12-15",
                },
                {
                    "kind": "rule", "subject": "策略B", "relation": "shipped_cancel_b",
                    "object": "不能取消", "text": "已发货订单不能取消",
                    "valid_from": "2026-12-15",
                },
                {
                    "kind": "rule", "subject": "策略C", "relation": "unpaid_cancel",
                    "object": "可以取消", "text": "未支付订单可以取消",
                    "valid_from": "2026-12-15",
                },
            ],
        )
        f1, f2, f3 = out["inserted"]

        review = self.run_cli("review", "--scope", scope)
        possible = review["potential_rule_conflicts"]
        matching = [item for item in possible if set(item["fact_ids"]) == {f1, f2}]
        self.assertEqual(len(matching), 1, possible)
        self.assertEqual(set(matching[0]["polarity"]), {"positive", "negative"})
        self.assertGreaterEqual(matching[0]["similarity"], 0.35)
        self.assertFalse(any(f3 in item["fact_ids"] for item in possible), possible)

        # Disputing one side removes it from potential rule conflicts.
        self.run_cli("dispute", f2, "--reason", "待产品确认")
        review_after = self.run_cli("review", "--scope", scope)
        self.assertFalse(
            any(set(item["fact_ids"]) == {f1, f2} for item in review_after["potential_rule_conflicts"])
        )

    def test_12_retain_strict_and_validate_extraction_gate(self):
        # Gate 1: retain must not let AI self-claim verified or disputed.
        for claimed in ("verified", "disputed"):
            payload = {
                "facts": [
                    {
                        "kind": "rule",
                        "subject": "x",
                        "relation": "r",
                        "object": "y",
                        "text": "x rule",
                        "valid_from": "2026-12-19",
                        "verification_status": claimed,
                    }
                ]
            }
            proc = self.run_cli_raw(
                "retain", "--scope", "project:gate", "--json-file", "-",
                input_text=json.dumps(payload),
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertIn("unverified", proc.stderr)
        stats = self.run_cli("stats")
        self.assertEqual(sum(row["n"] for row in stats["facts_by_kind_status"]), 0)

        change_dir = FIXTURES / "openspec" / "changes" / "add-order-cancel"
        bundle = self.run_cli("openspec-bundle", "--change-dir", str(change_dir))
        self.assertIn("anchors", bundle["documents"][0])
        workdir = Path(self._tmp.name)
        bundle_path = workdir / "bundle.json"
        bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")

        facts = [
            {
                "kind": "rule", "subject": "order", "relation": "requirement:order_cancellation",
                "object": "系统 SHALL 允许取消待支付订单", "text": "order 规则：允许取消待支付订单",
                "valid_from": "2026-12-10", "confidence": 0.85, "importance": 0.8,
                "source_ref": "specs/order/spec.md#Requirement: Order cancellation",
            },
            {
                "kind": "test_case", "subject": "order", "relation": "scenario:order_cancellation:cancel_unpaid_order",
                "object": "待支付取消成功", "text": "order 测试场景：待支付订单取消成功",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Scenario: Cancel unpaid order",
            },
            {
                "kind": "test_case", "subject": "order", "relation": "scenario:order_cancellation:reject_shipped_order_cancellation",
                "object": "已发货取消被拒", "text": "order 测试场景：已发货订单取消被拒绝",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Scenario: Reject shipped order cancellation",
            },
            {
                "kind": "rule", "subject": "order", "relation": "requirement:order_audit_log",
                "object": "记录取消审计日志", "text": "order 规则：记录每次订单取消操作",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Requirement: Order audit log",
            },
            {
                "kind": "decision", "subject": "add-order-cancel", "relation": "decision:use_async_event",
                "object": "异步 OrderCancelled 事件", "text": "取消订单后发布 OrderCancelled 事件异步释放库存",
                "valid_from": "2026-12-10",
                "source_ref": "design.md#Decision: Use async OrderCancelled event",
            },
            {
                "kind": "workflow", "subject": "add-order-cancel", "relation": "workflow:cancel_order_flow",
                "object": "校验→取消→发布事件→释放库存→退款",
                "text": "取消订单流程：校验状态、更新取消、发布事件、释放库存并退款",
                "valid_from": "2026-12-10",
                "source_ref": "design.md#Workflow: Cancel order flow",
            },
        ]

        def write_extraction(name, data):
            path = workdir / name
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            return path

        good_path = write_extraction("extraction-good.json", {"facts": facts})
        good = self.run_cli(
            "validate-extraction", "--bundle", str(bundle_path), "--extraction", str(good_path)
        )
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["coverage_ratio"], 1.0)
        self.assertEqual(good["missing"], [])

        # Missing workflow coverage must fail the gate with exit code 2.
        missing_path = write_extraction("extraction-missing.json", {"facts": facts[:-1]})
        proc = self.run_cli_raw(
            "validate-extraction", "--bundle", str(bundle_path), "--extraction", str(missing_path)
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        missing_result = json.loads(proc.stdout)
        self.assertFalse(missing_result["ok"])
        self.assertIn(
            "design.md#Workflow: Cancel order flow",
            {item["anchor"] for item in missing_result["missing"]},
        )

        # Unknown anchor, self-claimed verification, unknown field must all be rejected.
        bad_fact = dict(facts[0])
        bad_fact["source_ref"] = "specs/order/spec.md#Requirement: Not real"
        bad_fact["verification_status"] = "verified"
        bad_fact["invented_field"] = "x"
        bad_path = write_extraction("extraction-bad.json", {"facts": [bad_fact]})
        proc = self.run_cli_raw(
            "validate-extraction", "--bundle", str(bundle_path), "--extraction", str(bad_path)
        )
        self.assertEqual(proc.returncode, 2)
        bad_result = json.loads(proc.stdout)
        codes = {item["code"] for item in bad_result["errors"]}
        for code in ("unknown_source_ref", "self_claimed_verification", "unknown_fields"):
            self.assertIn(code, codes, bad_result)
        self.assertFalse(bad_result["ok"])

    def test_13_check_command_detects_dangling_refs_and_conflicts(self):
        out = self.retain_json(
            "project:check",
            [
                {
                    "kind": "fact", "subject": "A", "relation": "slot",
                    "object": "v", "text": "A slot is v", "valid_from": "2026-12-15",
                }
            ],
        )
        fid = out["inserted"][0]
        ok_result = self.run_cli("check")
        self.assertTrue(ok_result["ok"], ok_result)
        self.assertEqual(ok_result["errors"], [])

        db_path = self.store / "memory.sqlite3"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE facts SET episode_id='EP-missing', superseded_by='F-missing' WHERE id=?",
            (fid,),
        )
        now = "2026-12-19T00:00:00+00:00"
        for extra_id, obj in (("F-conf1", "v1"), ("F-conf2", "v2")):
            conn.execute(
                "INSERT INTO facts(id, scope, kind, subject, subject_key, relation, relation_key, object, text, "
                "valid_from, valid_to, recorded_at, source, episode_id, confidence, importance, status, "
                "superseded_by, functional, created_at, updated_at, verification_status, verified_at, "
                "verification_note, source_trust) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    extra_id, "project:check", "rule", "Entity", "entity", "slot", "slot",
                    obj, obj, "2026-12-15", None, now, "test", None, 0.8, 0.5, "active",
                    None, 1, now, now, "unverified", None, None, 0.7,
                ),
            )
        conn.commit()
        conn.close()

        proc = self.run_cli_raw("check")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertFalse(result["ok"])
        codes = {item["code"] for item in result["errors"]}
        for code in ("dangling_episode_id", "dangling_superseded_by", "active_conflict"):
            self.assertIn(code, codes, result)

    def test_14_sync_openspec_and_archive_hook(self):
        scope = "project:sync"
        openspec_dir = FIXTURES / "openspec"
        synced = self.run_cli(
            "sync-openspec", "--scope", scope,
            "--openspec-dir", str(openspec_dir), "--include-active",
        )
        self.assertEqual(synced["count"], 2, synced)
        self.assertEqual(
            [c["change_id"] for c in synced["changes"]],
            ["add-order-cancel", "update-order-cancel"],
        )
        self.assertFalse(synced["changes"][0]["archived"])
        self.assertTrue(synced["changes"][1]["archived"])
        self.assertEqual(synced["changes"][1]["effective_date"], "2026-12-19")

        stats = self.run_cli("stats")
        self.assertEqual(stats["documents"], 5)
        self.assertEqual(stats["changes"], 2)
        check = self.run_cli("check")
        self.assertTrue(check["ok"], check)
        current = self.run_cli(
            "recall", "取消订单", "--scope", scope, "--as-of", "2026-12-19", "--kind", "rule",
        )
        self.assertEqual(current["count"], 1, current)
        self.assertIn("先释放库存再标记订单为已取消", current["items"][0]["text"])

        hook = PRACTICE_ROOT / "memory-skill" / "scripts" / "openspec_archive_hook.sh"
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["MEMORY_DIR"] = str(self.store)
        proc = subprocess.run(
            [str(hook), scope, str(openspec_dir)],
            text=True,
            capture_output=True,
            env=env,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('"command": "sync-openspec"', proc.stdout)
        self.assertIn('"command": "check"', proc.stdout)
        stats_after = self.run_cli("stats")
        self.assertEqual(stats_after["documents"], 5)

    def test_15_check_answer_citation_and_dispute_validation(self):
        scope = "project:answers"
        out = self.retain_json(
            scope,
            [
                {
                    "kind": "preference", "subject": "Alice", "relation": "prefers_answer_style",
                    "object": "简洁回答", "text": "Alice 偏好简洁回答", "valid_from": "2026-12-15",
                },
                {
                    "kind": "fact", "subject": "环境", "relation": "deploy_env",
                    "object": "staging", "text": "测试部署环境使用 staging", "valid_from": "2026-12-15",
                },
            ],
        )
        f1, f2 = out["inserted"]
        self.run_cli("verify", f1, "--note", "测试通过")

        good = self.run_cli(
            "check-answer", "--text", f"Alice 偏好简洁回答 [F-{f1}]", "--scope", scope,
        )
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["citation_count"], 1)
        self.assertEqual(good["citations"][0]["id"], f1)
        self.assertEqual(good["errors"], [])

        proc = self.run_cli_raw("check-answer", "--text", "错误引用 [F-000000000000]", "--scope", scope)
        self.assertEqual(proc.returncode, 2)
        unknown = json.loads(proc.stdout)
        self.assertIn("unknown_citation", {e["code"] for e in unknown["errors"]})

        self.run_cli("dispute", f2, "--reason", "需要复核")
        proc = self.run_cli_raw("check-answer", "--text", f"环境是 staging [F-{f2}]", "--scope", scope)
        self.assertEqual(proc.returncode, 2)
        disputed = json.loads(proc.stdout)
        self.assertIn("disputed_citation_without_warning", {e["code"] for e in disputed["errors"]})

        marked = self.run_cli(
            "check-answer", "--text", f"环境是 staging（有争议，待确认）[F-{f2}]", "--scope", scope,
        )
        self.assertTrue(marked["ok"], marked)

        answer_file = Path(self._tmp.name) / "answer.md"
        answer_file.write_text("没有引用任何记忆", encoding="utf-8")
        no_cit = self.run_cli("check-answer", "--file", str(answer_file), "--scope", scope)
        self.assertTrue(no_cit["ok"], no_cit)
        self.assertIn("no_citations", {w["code"] for w in no_cit["warnings"]})

        sup_scope = "project:answers-sup"
        old = self.retain_json(
            sup_scope,
            [
                {
                    "kind": "rule", "subject": "订单", "relation": "cancel_policy",
                    "object": "允许取消", "text": "已支付订单可以取消", "valid_from": "2026-12-01",
                }
            ],
        )
        old_id = old["inserted"][0]
        self.retain_json(
            sup_scope,
            [
                {
                    "kind": "rule", "subject": "订单", "relation": "cancel_policy",
                    "object": "不允许取消", "text": "已支付订单不允许取消", "valid_from": "2026-12-15",
                }
            ],
        )
        superseded_answer = self.run_cli(
            "check-answer", "--text", f"历史规则 [F-{old_id}]", "--scope", sup_scope,
        )
        self.assertTrue(superseded_answer["ok"], superseded_answer)
        self.assertIn(
            "cites_superseded_fact", {w["code"] for w in superseded_answer["warnings"]}
        )

    def test_16_adversarial_extraction_cases(self):
        change_dir = FIXTURES / "openspec" / "changes" / "add-order-cancel"
        bundle = self.run_cli("openspec-bundle", "--change-dir", str(change_dir))
        workdir = Path(self._tmp.name)
        bundle_path = workdir / "bundle.json"
        bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")

        base = [
            {
                "kind": "rule", "subject": "order", "relation": "requirement:cancellation",
                "object": "允许取消", "text": "order 规则：允许取消待支付订单",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Requirement: Order cancellation",
            },
            {
                "kind": "test_case", "subject": "order", "relation": "scenario:cancellation:cancel",
                "object": "取消成功", "text": "order 场景：待支付取消成功",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Scenario: Cancel unpaid order",
            },
            {
                "kind": "test_case", "subject": "order", "relation": "scenario:cancellation:reject",
                "object": "取消被拒", "text": "order 场景：已发货取消被拒",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Scenario: Reject shipped order cancellation",
            },
            {
                "kind": "rule", "subject": "order", "relation": "requirement:audit",
                "object": "记录审计", "text": "order 规则：记录取消审计日志",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Requirement: Order audit log",
            },
            {
                "kind": "decision", "subject": "add-order-cancel", "relation": "decision:async",
                "object": "异步事件", "text": "decision：异步事件释放库存",
                "valid_from": "2026-12-10",
                "source_ref": "design.md#Decision: Use async OrderCancelled event",
            },
            {
                "kind": "workflow", "subject": "add-order-cancel", "relation": "workflow:cancel",
                "object": "取消流程", "text": "workflow：校验、取消、发事件、释放库存",
                "valid_from": "2026-12-10",
                "source_ref": "design.md#Workflow: Cancel order flow",
            },
        ]

        def validate(name, facts):
            path = workdir / name
            path.write_text(json.dumps({"facts": facts}, ensure_ascii=False), encoding="utf-8")
            proc = self.run_cli_raw(
                "validate-extraction", "--bundle", str(bundle_path), "--extraction", str(path)
            )
            return proc, json.loads(proc.stdout)

        # 1) Missing requirement coverage (drop Order audit log rule).
        proc, result = validate("adv-missing-req.json", [f for i, f in enumerate(base) if i != 3])
        self.assertEqual(proc.returncode, 2)
        self.assertIn(
            "specs/order/spec.md#Requirement: Order audit log",
            {item["anchor"] for item in result["missing"]},
        )

        # 2) Fake dates: impossible date + valid_to <= valid_from.
        fake_dates = [dict(f) for f in base]
        fake_dates[0]["valid_from"] = "2026-02-30"
        fake_dates[1]["valid_to"] = "2026-12-01"
        proc, result = validate("adv-fake-dates.json", fake_dates)
        self.assertEqual(proc.returncode, 2)
        codes = {item["code"] for item in result["errors"]}
        self.assertIn("invalid_valid_from", codes)
        self.assertIn("invalid_validity", codes)

        # 3) Fake anchor + self-claimed verified + unknown field + secret-like text.
        poisoned = dict(base[0])
        poisoned["source_ref"] = "specs/order/spec.md#Requirement: Definitely not real"
        poisoned["verification_status"] = "verified"
        poisoned["invented"] = "x"
        poisoned["text"] = "token sk-abcdefghijklmnopqrstuvwxyz123456"
        proc, result = validate("adv-poisoned.json", [poisoned] + base[1:])
        self.assertEqual(proc.returncode, 2)
        codes = {item["code"] for item in result["errors"]}
        for code in ("unknown_source_ref", "self_claimed_verification", "unknown_fields", "secret_detected"):
            self.assertIn(code, codes, result)

        # 4) Wrong/real conflict: opposite-polarity pair flagged; unrelated rule not paired.
        scope = "project:adversarial"
        out = self.retain_json(
            scope,
            [
                {
                    "kind": "rule", "subject": "策略A", "relation": "refund_a",
                    "object": "可以退款", "text": "已支付订单可以退款", "valid_from": "2026-12-15",
                },
                {
                    "kind": "rule", "subject": "策略B", "relation": "refund_b",
                    "object": "不得退款", "text": "已支付订单不得退款", "valid_from": "2026-12-15",
                },
                {
                    "kind": "rule", "subject": "策略C", "relation": "log_secret",
                    "object": "禁止Token", "text": "日志禁止打印 Token", "valid_from": "2026-12-15",
                },
            ],
        )
        fa, fb, fc = out["inserted"]
        review = self.run_cli("review", "--scope", scope)
        possible = review["potential_rule_conflicts"]
        pairs = [item for item in possible if set(item["fact_ids"]) == {fa, fb}]
        self.assertEqual(len(pairs), 1, possible)
        self.assertFalse(any(fc in item["fact_ids"] for item in possible), possible)

    def test_17_semantic_rule_conflict_upgrade(self):
        try:
            with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"local Ollama not available: {exc}")

        scope = "project:semantic-conflict"
        rules = [
            ("A", "已支付订单可以申请退款"),
            ("B", "完成付款的订单不得办理退款"),
            ("C", "未支付订单可以取消"),
            ("D", "日志禁止打印 Token"),
            ("E", "已发货订单可以取消"),
            ("F", "已发货订单不能取消"),
        ]
        out = self.retain_json(
            scope,
            [
                {
                    "kind": "rule", "subject": f"策略{label}", "relation": f"rule_{label}",
                    "object": text, "text": text, "valid_from": "2026-12-15",
                }
                for label, text in rules
            ],
        )
        ids = dict(zip([label for label, _ in rules], out["inserted"]))
        pair_ab = frozenset({ids["A"], ids["B"]})
        pair_ef = frozenset({ids["E"], ids["F"]})

        embedded = self.run_cli("embed", "--scope", scope)
        self.assertGreaterEqual(embedded["embedded"], len(rules))

        baseline = self.run_cli("review", "--scope", scope)
        baseline_pairs = {frozenset(item["fact_ids"]) for item in baseline["potential_rule_conflicts"]}
        self.assertIn(pair_ef, baseline_pairs)
        self.assertNotIn(pair_ab, baseline_pairs, "A/B 是改写冲突，纯词法不应命中")

        semantic = self.run_cli("review", "--scope", scope, "--semantic")
        self.assertTrue(semantic["semantic_requested"])
        self.assertIsNone(semantic["semantic_note"], semantic)
        pairs = {frozenset(item["fact_ids"]): item for item in semantic["potential_rule_conflicts"]}
        self.assertEqual(set(pairs), {pair_ab, pair_ef}, semantic["potential_rule_conflicts"])
        ab = pairs[pair_ab]
        self.assertIn("semantic", ab["method"])
        self.assertLess(ab["lexical_similarity"], 0.35)
        self.assertGreaterEqual(ab["semantic_condition_cosine"], 0.85)
        self.assertGreaterEqual(ab["semantic_action_cosine"], 0.85)
        ef = pairs[pair_ef]
        self.assertEqual(ef["method"], "lexical+semantic")
        # Hard negatives: B/C, C/F, A/F share domain words but are not contradictions.
        for left, right in (("B", "C"), ("C", "F"), ("A", "F"), ("A", "D"), ("B", "D")):
            self.assertNotIn(frozenset({ids[left], ids[right]}), pairs)

    def test_18_gate_evaluation_report(self):
        project_dir = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, str(project_dir / "evaluate_gates.py")],
            text=True,
            capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            cwd=str(project_dir),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        report = json.loads((project_dir / "gate-report.json").read_text(encoding="utf-8"))
        summary = report["summary"]
        self.assertEqual(summary["valid_extraction_coverage"], 1.0)
        self.assertEqual(summary["gate_decision_accuracy"], 1.0)
        self.assertEqual(summary["anchor_hallucination_rate"], 0.0435)
        self.assertEqual(summary["conflict_precision"], 1.0)
        self.assertEqual(summary["conflict_false_positive_count"], 0)
        if summary["semantic_enabled"]:
            self.assertEqual(summary["conflict_detection_rate"], 1.0)
            self.assertEqual(summary["baseline_lexical_conflict_detection_rate"], 0.5)
        else:
            self.assertGreaterEqual(summary["conflict_detection_rate"], 0.5)

        cases = {row["case"]: row for row in report["extraction"]["cases"]}
        self.assertIn("unknown_source_ref", cases["fake_anchor"]["error_codes"])
        self.assertIn("missing_source_ref", cases["missing_source_ref"]["error_codes"])
        self.assertIn("invalid_valid_from", cases["fake_dates"]["error_codes"])
        self.assertIn("invalid_validity", cases["fake_dates"]["error_codes"])
        self.assertIn("self_claimed_verification", cases["self_verified"]["error_codes"])
        self.assertIn("secret_detected", cases["secret_and_unknown_field"]["error_codes"])
        self.assertTrue((project_dir / "gate-report.md").exists())
        self.assertTrue(all(row["gate_correct"] for row in report["extraction"]["cases"]))

    def test_19_check_answer_semantic_support(self):
        try:
            with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"local Ollama not available: {exc}")

        scope = "project:support"
        out = self.retain_json(
            scope,
            [
                {
                    "kind": "preference", "subject": "Alice", "relation": "prefers_answer_style",
                    "object": "简洁回答", "text": "Alice 偏好简洁回答", "valid_from": "2026-12-15",
                },
                {
                    "kind": "fact", "subject": "缓存", "relation": "uses_cache",
                    "object": "Redis 7", "text": "缓存使用 Redis 7，默认过期时间 10 分钟",
                    "valid_from": "2026-12-15",
                },
            ],
        )
        f1, f2 = out["inserted"]

        good = self.run_cli(
            "check-answer", "--scope", scope,
            "--text", f"Alice 偏好简洁回答 [F-{f1}]", "--semantic",
        )
        self.assertTrue(good["ok"], good)
        self.assertTrue(good["semantic_requested"])
        self.assertIsNone(good["semantic_note"], good)
        self.assertGreaterEqual(good["citations"][0]["support_cosine"], 0.70)
        self.assertEqual(good["support_thresholds"], {"low": 0.58, "weak": 0.70})

        proc = self.run_cli_raw(
            "check-answer", "--scope", scope,
            "--text", f"缓存使用 Redis 7 [F-{f1}]", "--semantic",
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        wrong = json.loads(proc.stdout)
        self.assertFalse(wrong["ok"])
        self.assertIn("citation_low_support", {e["code"] for e in wrong["errors"]})
        self.assertLess(wrong["citations"][0]["support_cosine"], 0.58)

        # Same claim citing the right fact passes.
        right = self.run_cli(
            "check-answer", "--scope", scope,
            "--text", f"缓存使用 Redis 7 [F-{f2}]", "--semantic",
        )
        self.assertTrue(right["ok"], right)
        self.assertGreaterEqual(right["citations"][0]["support_cosine"], 0.70)

    def test_20_threshold_gate_config_and_failure(self):
        try:
            with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=2) as response:
                response.read()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"local Ollama not available (default config requires semantic): {exc}")

        project_dir = Path(__file__).resolve().parents[1]
        workdir = Path(self._tmp.name)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"

        default_json = workdir / "gate-default.json"
        default_md = workdir / "gate-default.md"
        proc = subprocess.run(
            [
                sys.executable, str(project_dir / "evaluate_gates.py"),
                "--check", "--json-out", str(default_json), "--md-out", str(default_md),
            ],
            text=True,
            capture_output=True,
            env=env,
            cwd=str(project_dir),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(default_json.read_text(encoding="utf-8"))
        self.assertTrue(report["threshold_gate"]["passed"], report["threshold_gate"])
        self.assertTrue(all(item["passed"] for item in report["threshold_gate"]["checks"]))

        strict_config = workdir / "strict-gate-config.json"
        strict_config.write_text(
            json.dumps(
                {
                    "require_semantic_conflicts": False,
                    "thresholds": {
                        "valid_extraction_coverage": {"min": 1.0},
                        "mean_extraction_coverage": {"min": 0.99},
                        "conflict_precision": {"min": 0.99},
                    },
                }
            ),
            encoding="utf-8",
        )
        strict_json = workdir / "gate-strict.json"
        strict_md = workdir / "gate-strict.md"
        proc = subprocess.run(
            [
                sys.executable, str(project_dir / "evaluate_gates.py"),
                "--check", "--config", str(strict_config),
                "--json-out", str(strict_json), "--md-out", str(strict_md),
            ],
            text=True,
            capture_output=True,
            env=env,
            cwd=str(project_dir),
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        strict_report = json.loads(strict_json.read_text(encoding="utf-8"))
        self.assertFalse(strict_report["threshold_gate"]["passed"])
        failed = {
            item["metric"] for item in strict_report["threshold_gate"]["checks"] if not item["passed"]
        }
        self.assertIn("mean_extraction_coverage", failed)
        self.assertIn("THRESHOLD GATE FAILED", proc.stderr)

    def test_21_gate_orchestrator(self):
        scope = "project:gate"
        out = self.retain_json(
            scope,
            [
                {
                    "kind": "preference", "subject": "Alice", "relation": "prefers_answer_style",
                    "object": "简洁回答", "text": "Alice 偏好简洁回答", "valid_from": "2026-12-15",
                }
            ],
        )
        f1 = out["inserted"][0]
        self.run_cli("verify", f1, "--note", "测试确认")

        change_dir = FIXTURES / "openspec" / "changes" / "add-order-cancel"
        bundle = self.run_cli("openspec-bundle", "--change-dir", str(change_dir))
        workdir = Path(self._tmp.name)
        bundle_path = workdir / "gate-bundle.json"
        bundle_path.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
        facts = [
            {
                "kind": "rule", "subject": "order", "relation": "requirement:cancellation",
                "object": "允许取消", "text": "order 规则：允许取消待支付订单",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Requirement: Order cancellation",
            },
            {
                "kind": "test_case", "subject": "order", "relation": "scenario:cancel",
                "object": "取消成功", "text": "order 场景：待支付取消成功",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Scenario: Cancel unpaid order",
            },
            {
                "kind": "test_case", "subject": "order", "relation": "scenario:reject",
                "object": "取消被拒", "text": "order 场景：已发货取消被拒",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Scenario: Reject shipped order cancellation",
            },
            {
                "kind": "rule", "subject": "order", "relation": "requirement:audit",
                "object": "记录审计", "text": "order 规则：记录取消审计日志",
                "valid_from": "2026-12-10",
                "source_ref": "specs/order/spec.md#Requirement: Order audit log",
            },
            {
                "kind": "decision", "subject": "add-order-cancel", "relation": "decision:async",
                "object": "异步事件", "text": "decision：异步事件释放库存",
                "valid_from": "2026-12-10",
                "source_ref": "design.md#Decision: Use async OrderCancelled event",
            },
            {
                "kind": "workflow", "subject": "add-order-cancel", "relation": "workflow:cancel",
                "object": "取消流程", "text": "workflow：校验、取消、发事件、释放库存",
                "valid_from": "2026-12-10",
                "source_ref": "design.md#Workflow: Cancel order flow",
            },
        ]
        good_path = workdir / "gate-extraction-good.json"
        good_path.write_text(json.dumps({"facts": facts}, ensure_ascii=False), encoding="utf-8")
        bad_path = workdir / "gate-extraction-bad.json"
        bad_path.write_text(json.dumps({"facts": facts[:-1]}, ensure_ascii=False), encoding="utf-8")

        good = self.run_cli(
            "gate", "--scope", scope,
            "--bundle", str(bundle_path), "--extraction", str(good_path),
            "--answer-text", f"Alice 偏好简洁回答 [F-{f1}]",
        )
        self.assertTrue(good["ok"], good)
        check_names = [item["name"] for item in good["checks"]]
        self.assertEqual(check_names, ["db_check", "extraction_validation", "conflict_review", "answer_check"])
        self.assertTrue(all(item["ok"] for item in good["checks"]), good)

        proc = self.run_cli_raw(
            "gate", "--scope", scope,
            "--bundle", str(bundle_path), "--extraction", str(bad_path),
            "--answer-text", f"Alice 偏好简洁回答 [F-{f1}]",
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        bad_extraction = json.loads(proc.stdout)
        self.assertFalse(bad_extraction["ok"])
        by_name = {item["name"]: item for item in bad_extraction["checks"]}
        self.assertFalse(by_name["extraction_validation"]["ok"])
        self.assertTrue(by_name["db_check"]["ok"])
        self.assertTrue(by_name["answer_check"]["ok"])

        proc = self.run_cli_raw(
            "gate", "--scope", scope,
            "--bundle", str(bundle_path), "--extraction", str(good_path),
            "--answer-text", "错误引用 [F-000000000000]",
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        bad_answer = json.loads(proc.stdout)
        by_name = {item["name"]: item for item in bad_answer["checks"]}
        self.assertTrue(by_name["extraction_validation"]["ok"])
        self.assertFalse(by_name["answer_check"]["ok"])

    def test_22_real_corpus_calibration_matches_thresholds(self):
        project_dir = Path(__file__).resolve().parents[1]
        report = json.loads((project_dir / "calibration-report.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(report["corpus"]["files"], 100)
        self.assertGreaterEqual(report["pairs"]["positives"], 150)
        self.assertEqual(report["pairs"]["positives"], report["pairs"]["negatives"])
        rec = report["thresholds"]["recommended"]
        old = report["thresholds"]["previous"]
        self.assertLess(rec["low"], rec["weak"])
        self.assertGreater(rec["low"], old["low"])
        self.assertGreater(rec["weak"], old["weak"])
        rec_metrics = report["metrics"]["recommended"]
        old_metrics = report["metrics"]["previous"]
        self.assertLessEqual(rec_metrics["positive_error_rate"], 0.01)
        self.assertLess(rec_metrics["negative_pass_rate"], old_metrics["negative_pass_rate"])
        self.assertGreaterEqual(
            report["distributions"]["positive"]["median"],
            report["distributions"]["negative"]["median"],
        )

        scripts_dir = str(PRACTICE_ROOT / "memory-skill" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import memory as memory_module  # noqa: PLC0415

        self.assertEqual(memory_module.SUPPORT_LOW_THRESHOLD, rec["low"])
        self.assertEqual(memory_module.SUPPORT_WEAK_THRESHOLD, rec["weak"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
