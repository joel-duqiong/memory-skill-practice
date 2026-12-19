#!/usr/bin/env python3
"""Concrete OpenSpec knowledge-flywheel demo."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
CLI = PROJECT_DIR.parent / "memory-skill" / "scripts" / "memory.py"
STORE = PROJECT_DIR / "openspec-memory"
FIXTURES = PROJECT_DIR / "fixtures" / "openspec" / "changes"
SCOPE = "project:shop"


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


def main():
    if STORE.exists():
        shutil.rmtree(STORE)
    run("init")
    print("=" * 72)
    print("OpenSpec → 本地 Memory Skill 知识飞轮演示")
    print(f"数据目录: {STORE}")
    print("=" * 72)

    first = run(
        "ingest-openspec", "--scope", SCOPE,
        "--change-dir", str(FIXTURES / "add-order-cancel"),
        "--effective-date", "2026-12-10",
    )
    print("\n【1】摄入 Change: add-order-cancel")
    print(f"  文档: {first['docs']} 篇（proposal / design / tasks / specs）")
    print(f"  新事实: {len(first['facts']['inserted'])} 条")
    print(f"  实体: {first['entities']} 个")

    facts = run("recall", "取消订单 待支付", "--scope", SCOPE, "--as-of", "2026-12-15", "-k", "10")
    print("\n【2】召回：取消订单 待支付（规则 + 测试场景）")
    for item in facts["items"]:
        print(f"  - [{item['kind']}] {item['text']}")

    docs = run("search-docs", "OrderCancelled 异步", "--scope", SCOPE, "-k", "2")
    print("\n【3】文档检索：OrderCancelled 异步（纯词法/FTS）")
    for item in docs["items"]:
        print(f"  - [{item['doc_type']}] {item['title']} (score={item['score']})")
        print(f"    {item['snippet'][:120]}")

    embedded = run("embed", "--scope", SCOPE)
    print(f"\n【3.1】本地 embedding 补向量: {embedded['embedded']} 条（事实 + 文档分块）")
    query = "怎样避免退款流程卡住主流程？"
    lex_docs = run("search-docs", query, "--scope", SCOPE, "-k", "2")
    hyb_docs = run("search-docs", query, "--scope", SCOPE, "--hybrid", "-k", "2")
    print(f"  对比查询: {query}")
    print("  纯词法 top:")
    for item in lex_docs["items"][:2]:
        print(f"    - [{item['doc_type']}] {item['title']} (score={item['score']})")
    print("  --hybrid top:")
    for item in hyb_docs["items"][:2]:
        print(f"    - [{item['doc_type']}] {item['title']} (score={item['score']}, cos={item.get('semantic_cosine')})")

    archived = run(
        "ingest-openspec", "--scope", SCOPE,
        "--change-dir", str(FIXTURES / "archive" / "2026-12-19-update-order-cancel"),
    )
    print("\n【4】归档 Change: 2026-12-19-update-order-cancel（MODIFIED + REMOVED）")
    print(f"  生效日期: {archived['effective_date']}；archived={archived['archived']}")
    print(f"  新事实: {archived['facts']['inserted']}")
    print(f"  被覆盖旧事实: {archived['facts']['superseded']}")
    print(f"  被移除事实: {archived['removed_fact_ids']}")

    current = run("recall", "取消订单", "--scope", SCOPE, "--as-of", "2026-12-19", "--kind", "rule")
    historical = run(
        "recall", "取消订单", "--scope", SCOPE, "--mode", "as_of",
        "--as-of", "2026-12-15", "--kind", "rule",
    )
    audit = run("recall", "审计日志", "--scope", SCOPE, "--as-of", "2026-12-19", "--kind", "rule")
    print("\n【5】时序覆盖结果")
    print("  当前规则 (2026-12-19):")
    for item in current["items"]:
        print(f"    - {item['text']}")
    print("  历史规则 (as_of 2026-12-15):")
    for item in historical["items"]:
        print(f"    - {item['text']}")
    print(f"  已移除规则「Order audit log」当前召回数: {audit['count']}")

    stats = run("stats")
    print("\n【6】知识库统计")
    print(f"  documents={stats['documents']}  changes={stats['changes']}  facts={sum(r['n'] for r in stats['facts_by_kind_status'])}  entities={stats['entities']}")
    print("=" * 72)


if __name__ == "__main__":
    main()
