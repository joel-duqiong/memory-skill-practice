#!/usr/bin/env python3
"""Print concrete before/after results of the memory skill (not a benchmark)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
CLI = PROJECT_DIR.parent / "memory-skill" / "scripts" / "memory.py"
STORE = PROJECT_DIR / "effect-memory"
SCOPE = "project:effect"
AS_OF = "2026-12-19"


def run(*args, input_text=None):
    command = [sys.executable, str(CLI), "--store", str(STORE), *args]
    proc = subprocess.run(
        command,
        input=input_text,
        text=True,
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        cwd=str(PROJECT_DIR),
    )
    if proc.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(command)}\n{proc.stderr}")
    return json.loads(proc.stdout)


def seed_facts():
    facts = [
        {
            "kind": "preference", "subject": "Alice", "relation": "prefers_answer_style",
            "object": "详细回答", "text": "Alice 偏好详细回答，每一步都说明原因",
            "valid_from": "2026-11-20",
        },
        {
            "kind": "preference", "subject": "Bob", "relation": "prefers_workflow",
            "object": "先写测试再写代码", "text": "Bob 喜欢先写测试再写代码",
            "valid_from": "2026-12-01",
        },
        {
            "kind": "decision", "subject": "Bob", "relation": "decided_storage",
            "object": "SQLite", "text": "Bob 决定采用 SQLite 作为本地存储",
            "valid_from": "2026-12-01",
        },
        {
            "kind": "experience", "text": "发布前先执行数据库迁移并检查回滚脚本",
            "valid_from": "2026-12-01",
        },
        {
            "kind": "fact", "text": "团队周五下午不安排发布", "valid_from": "2026-12-01",
        },
        {
            "kind": "experience", "text": "客服工单要先分类再升级给二线", "valid_from": "2026-12-01",
        },
        {
            "kind": "fact", "subject": "Alice", "relation": "lives_in",
            "object": "杭州", "text": "Alice 住在杭州", "valid_from": "2026-12-01",
        },
        {
            "kind": "fact", "subject": "Alice", "relation": "prefers_theme",
            "object": "深色主题", "text": "Alice 偏好深色主题", "valid_from": "2026-12-01",
        },
        {
            "kind": "fact", "subject": "设计文档", "relation": "location",
            "object": "Notion Design 空间", "text": "设计文档统一放在 Notion 的 Design 空间",
            "valid_from": "2026-12-01",
        },
    ]
    payload = {
        "episode": {"source": "chat:effect-demo", "occurred_at": "2026-12-01", "content": "effect demo seed"},
        "facts": facts,
    }
    return run("retain", "--scope", SCOPE, "--json-file", "-",
               input_text=json.dumps(payload, ensure_ascii=False))


def show_query(title, query):
    lex = run("recall", query, "--scope", SCOPE, "--as-of", AS_OF, "-k", "3")
    hyb = run("recall", query, "--scope", SCOPE, "--as-of", AS_OF, "-k", "3", "--hybrid")
    print(f"\n{title}")
    print(f"  查询: {query}")
    print("  不加 embedding:")
    if not lex["items"]:
        print("    无结果 (count=0)")
    else:
        for item in lex["items"][:2]:
            print(f"    - [{item['score']:.3f}] {item['text']}")
    print("  加 --hybrid (bge-m3):")
    if not hyb["items"]:
        print("    无结果 (count=0)")
    else:
        for item in hyb["items"][:2]:
            cos = item.get("semantic_cosine")
            print(f"    - [{item['score']:.3f}, cos={cos:.3f}] {item['text']}")


def main():
    if STORE.exists():
        shutil.rmtree(STORE)
    run("init")
    seeded = seed_facts()
    print("=" * 72)
    print("Memory Skill 实际效果演示")
    print(f"数据目录: {STORE}")
    print(f"初始写入 {len(seeded['inserted'])} 条事实")
    print("=" * 72)

    embedded = run("embed", "--scope", SCOPE)
    print(f"\n已用本地 Ollama bge-m3 补向量: {embedded['embedded']} 条 (model={embedded['model']})")

    show_query("【场景 1】换一种说法问部署准备", "部署前需要做哪些准备？")
    show_query("【场景 2】换一种说法问发布时间", "什么时候不能上线？")
    show_query("【场景 3】用代词问城市", "她常住哪座城市？")
    show_query("【场景 4】换一种说法问设计文档位置", "UI 稿都归档在哪个工具里？")

    # Temporal change: Alice changes preference on 2026-12-15.
    changed = run(
        "retain", "--scope", SCOPE,
        "--source", "chat:2026-12-15",
        "--occurred-at", "2026-12-15",
        "--json-file", "-",
        input_text=json.dumps(
            {
                "episode": {"source": "chat:2026-12-15", "occurred_at": "2026-12-15", "content": "Alice 改成偏好简洁回答"},
                "facts": [
                    {
                        "kind": "preference", "subject": "Alice",
                        "relation": "prefers_answer_style",
                        "object": "简洁、先给结论",
                        "text": "Alice 偏好简洁回答，先给结论",
                        "valid_from": "2026-12-15",
                    }
                ],
            },
            ensure_ascii=False,
        ),
    )
    print("\n" + "=" * 72)
    print("【场景 5】时序覆盖：2026-12-15 Alice 把偏好从“详细解释”改为“简洁回答”")
    print(f"  新事实: {changed['inserted']}；自动失效旧事实: {changed['superseded']}")
    current = run("recall", "Alice 回答", "--scope", SCOPE, "--as-of", "2026-12-19", "-k", "3")
    historical = run(
        "recall", "Alice 回答", "--scope", SCOPE,
        "--mode", "as_of", "--as-of", "2026-12-01", "-k", "3",
    )
    changes = run(
        "recall", "Alice 回答", "--scope", SCOPE,
        "--mode", "changed", "--since", "2026-12-14", "--as-of", "2026-12-19", "-k", "5",
    )
    print("  当前召回 (2026-12-19):")
    for item in current["items"]:
        print(f"    - {item['valid_from']}..{item['valid_to'] or 'open'} [{item['status']}] {item['text']}")
    print("  历史召回 (as_of 2026-12-01):")
    for item in historical["items"]:
        print(f"    - {item['valid_from']}..{item['valid_to'] or 'open'} [{item['status']}] {item['text']}")
    print("  变化查询 (changed since 2026-12-14):")
    for item in changes["items"]:
        print(f"    - [{item['status']}] {item['text']}")

    export_path = STORE / "memory.md"
    run("export", "--out", str(export_path))
    print("\n" + "=" * 72)
    print("落盘文件:")
    for path in sorted(STORE.iterdir()):
        print(f"  {path.name}  ({path.stat().st_size} bytes)")
    print(f"\n导出文件: {export_path}")
    print("=" * 72)


if __name__ == "__main__":
    main()
