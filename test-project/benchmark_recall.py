#!/usr/bin/env python3
"""Small local recall benchmark: lexical/entity vs hybrid (bge-m3 via Ollama).

This is a synthetic, self-authored benchmark for relative comparison only.
It does NOT represent LongMemEval/LoCoMo or production accuracy.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
CLI = PROJECT_DIR.parent / "memory-skill" / "scripts" / "memory.py"
STORE = PROJECT_DIR / "benchmark-memory"
OUT = PROJECT_DIR / "benchmark-results.json"
SCOPE = "project:benchmark"
AS_OF = "2026-12-19"

FACTS = [
    {
        "kind": "preference", "subject": "Alice", "relation": "prefers_answer_style",
        "object": "简洁回答，先给结论", "text": "Alice 偏好简洁回答，先给结论",
    },
    {
        "kind": "preference", "subject": "Bob", "relation": "prefers_workflow",
        "object": "先写测试再写代码", "text": "Bob 喜欢先写测试再写代码",
    },
    {
        "kind": "decision", "subject": "Bob", "relation": "decided_storage",
        "object": "SQLite", "text": "Bob 决定采用 SQLite 作为本地存储",
    },
    {
        "kind": "experience", "text": "发布前先执行数据库迁移并检查回滚脚本",
    },
    {
        "kind": "fact", "text": "团队周五下午不安排发布",
    },
    {
        "kind": "experience", "text": "客服工单要先分类再升级给二线",
    },
    {
        "kind": "fact", "subject": "Alice", "relation": "lives_in",
        "object": "杭州", "text": "Alice 住在杭州",
    },
    {
        "kind": "fact", "subject": "Bob", "relation": "allergic_to",
        "object": "花生", "text": "Bob 对花生过敏",
    },
    {
        "kind": "fact", "subject": "项目", "relation": "uses_database",
        "object": "PostgreSQL 16", "text": "项目使用 PostgreSQL 16，主库位于法兰克福",
    },
    {
        "kind": "fact", "subject": "接口", "relation": "error_format",
        "object": "JSON: {code, message}", "text": "接口错误统一返回 JSON: {code, message}",
    },
    {
        "kind": "fact", "subject": "团队", "relation": "review_meeting",
        "object": "周三上午 10 点", "text": "每周迭代评审会安排在周三上午 10 点",
    },
    {
        "kind": "fact", "subject": "设计文档", "relation": "location",
        "object": "Notion Design 空间", "text": "设计文档统一放在 Notion 的 Design 空间",
    },
    {
        "kind": "fact", "subject": "生产发布", "relation": "approval",
        "object": "两位负责人", "text": "生产发布需要两位负责人审批",
    },
    {
        "kind": "fact", "subject": "缓存", "relation": "uses_cache",
        "object": "Redis 7", "text": "缓存使用 Redis 7，默认过期时间 10 分钟",
    },
    {
        "kind": "fact", "subject": "测试环境", "relation": "reset_time",
        "object": "凌晨 2 点", "text": "测试环境每天凌晨 2 点自动重置",
    },
    {
        "kind": "fact", "subject": "日志", "relation": "forbidden_fields",
        "object": "Token、Cookie", "text": "日志中禁止打印 Token 或 Cookie",
    },
    {
        "kind": "fact", "subject": "Alice", "relation": "uses_editor",
        "object": "Vim 键位", "text": "Alice 使用 Vim 键位",
    },
    {
        "kind": "fact", "subject": "Bob", "relation": "timezone",
        "object": "UTC+8", "text": "Bob 所在时区是 UTC+8",
    },
    {
        "kind": "fact", "subject": "日志", "relation": "retention",
        "object": "90 天", "text": "日志保留 90 天后自动删除",
    },
    {
        "kind": "fact", "subject": "前端", "relation": "stack",
        "object": "React、TypeScript", "text": "前端使用 React 和 TypeScript",
    },
    {
        "kind": "fact", "subject": "周报", "relation": "deadline",
        "object": "周五下午 5 点", "text": "周报每周五下午 5 点前提交",
    },
    {
        "kind": "preference", "subject": "Alice", "relation": "prefers_theme",
        "object": "深色主题", "text": "Alice 偏好深色主题",
    },
]

# (query, target index in FACTS, category)
QUERIES = [
    ("Alice 回答风格", 0, "lexical"),
    ("Bob 测试", 1, "lexical"),
    ("SQLite", 2, "lexical"),
    ("回滚脚本", 3, "lexical"),
    ("花生过敏", 7, "lexical"),
    ("PostgreSQL", 8, "lexical"),
    ("评审会 几点", 10, "lexical"),
    ("缓存 过期时间", 13, "lexical"),
    ("Token Cookie", 15, "lexical"),
    ("Vim 键位", 16, "lexical"),
    ("周报 提交", 20, "lexical"),
    ("深色主题", 21, "lexical"),
    ("数据库选型定了吗？", 2, "semantic"),
    ("部署前需要做哪些准备？", 3, "semantic"),
    ("什么时候不能上线？", 4, "semantic"),
    ("客户遇到问题找谁处理？", 5, "semantic"),
    ("她常住哪座城市？", 6, "semantic"),
    ("哪些食物不能碰？", 7, "semantic"),
    ("生产环境的数据用哪个数据库？", 8, "semantic"),
    ("服务端出错时响应体长什么样？", 9, "semantic"),
    ("团队同步会议定在什么时候？", 10, "semantic"),
    ("UI 稿都归档在哪个工具里？", 11, "semantic"),
    ("发版前要谁签字？", 12, "semantic"),
    ("敏感信息能不能写进运行记录？", 15, "semantic"),
    ("历史记录多久清理一次？", 18, "semantic"),
    ("页面层用了哪些框架？", 19, "semantic"),
    ("工作总结最晚何时提交？", 20, "semantic"),
    ("界面外观她倾向哪种？", 21, "semantic"),
]


def run(*args, input_text=None, expect_ok=True):
    command = [sys.executable, str(CLI), "--store", str(STORE), *args]
    proc = subprocess.run(
        command,
        input=input_text,
        text=True,
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        cwd=str(PROJECT_DIR),
    )
    if expect_ok and proc.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(command)}\n{proc.stderr}")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def rank_of(ids, target):
    return ids.index(target) + 1 if target in ids else None


def summarize(rows):
    n = len(rows)

    def at(k):
        return sum(1 for r in rows if r["rank"] is not None and r["rank"] <= k) / n

    mrr = sum((1.0 / r["rank"]) if r["rank"] else 0.0 for r in rows) / n
    return {
        "n": n,
        "recall@1": round(at(1), 3),
        "recall@3": round(at(3), 3),
        "recall@5": round(at(5), 3),
        "mrr": round(mrr, 3),
    }


def main():
    if STORE.exists():
        shutil.rmtree(STORE)
    run("init")
    payload = {
        "episode": {"source": "benchmark:seed", "occurred_at": "2026-12-01", "content": "benchmark seed"},
        "facts": [{**fact, "valid_from": "2026-12-01"} for fact in FACTS],
    }
    seeded = run("retain", "--scope", SCOPE, "--json-file", "-", input_text=json.dumps(payload, ensure_ascii=False))
    if len(seeded["inserted"]) != len(FACTS):
        raise SystemExit(f"seed mismatch: inserted={len(seeded['inserted'])} expected={len(FACTS)}")
    target_ids = seeded["inserted"]

    t0 = time.perf_counter()
    embedded = run("embed", "--scope", SCOPE)
    embed_seconds = round(time.perf_counter() - t0, 2)
    if embedded["embedded"] != len(FACTS):
        raise SystemExit(f"embed mismatch: {embedded}")

    rows = []
    lexical_latencies, hybrid_latencies = [], []
    for query, target_index, category in QUERIES:
        target = target_ids[target_index]
        t0 = time.perf_counter()
        lex = run("recall", query, "--scope", SCOPE, "--as-of", AS_OF, "-k", "5")
        lexical_latencies.append(time.perf_counter() - t0)
        t0 = time.perf_counter()
        hyb = run("recall", query, "--scope", SCOPE, "--as-of", AS_OF, "-k", "5", "--hybrid")
        hybrid_latencies.append(time.perf_counter() - t0)
        if not hyb.get("hybrid_active"):
            raise SystemExit(f"hybrid not active for query {query!r}: {hyb.get('notes')}")
        rows.append(
            {
                "query": query,
                "category": category,
                "target": target,
                "lexical_ids": [item["id"] for item in lex["items"]],
                "hybrid_ids": [item["id"] for item in hyb["items"]],
                "lexical_rank": rank_of([item["id"] for item in lex["items"]], target),
                "hybrid_rank": rank_of([item["id"] for item in hyb["items"]], target),
                "lexical_top": lex["items"][0]["text"] if lex["items"] else None,
                "hybrid_top": hyb["items"][0]["text"] if hyb["items"] else None,
            }
        )

    def metrics_for(method, category=None):
        selected = rows if category is None else [r for r in rows if r["category"] == category]
        return summarize(
            [{"rank": r[f"{method}_rank"]} for r in selected]
        )

    summary = {
        "benchmark": "synthetic local memory recall benchmark (self-authored)",
        "scope": SCOPE,
        "facts": len(FACTS),
        "queries": len(QUERIES),
        "query_categories": {
            "lexical": sum(1 for _, _, c in QUERIES if c == "lexical"),
            "semantic": sum(1 for _, _, c in QUERIES if c == "semantic"),
        },
        "embedding_model": "bge-m3 (Ollama /api/embed)",
        "embed_backfill_seconds": embed_seconds,
        "avg_recall_latency_ms": {
            "lexical": round(1000 * sum(lexical_latencies) / len(lexical_latencies), 1),
            "hybrid": round(1000 * sum(hybrid_latencies) / len(hybrid_latencies), 1),
        },
        "overall": {
            "lexical": metrics_for("lexical"),
            "hybrid": metrics_for("hybrid"),
        },
        "by_category": {
            "lexical": {
                "lexical": metrics_for("lexical", "lexical"),
                "hybrid": metrics_for("hybrid", "lexical"),
            },
            "semantic": {
                "lexical": metrics_for("lexical", "semantic"),
                "hybrid": metrics_for("hybrid", "semantic"),
            },
        },
        "details": rows,
    }
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "details"}, ensure_ascii=False, indent=2))
    print(f"\nSaved details -> {OUT}")


if __name__ == "__main__":
    main()
