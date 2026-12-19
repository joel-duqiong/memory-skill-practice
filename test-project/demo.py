#!/usr/bin/env python3
"""Demo: exercise memory-skill from a separate project directory.

All data is written to test-project/demo-memory; nothing is written to the
primary prompt workspace.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
SKILL_CLI = PROJECT_DIR.parent / "memory-skill" / "scripts" / "memory.py"
STORE = PROJECT_DIR / "demo-memory"


def run(*args, input_text=None):
    command = [sys.executable, str(SKILL_CLI), "--store", str(STORE), *args]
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


def retain_json(scope, facts, episode):
    payload = {"episode": episode, "facts": facts}
    return run(
        "retain", "--scope", scope, "--json-file", "-",
        input_text=json.dumps(payload, ensure_ascii=False),
    )


def main():
    if STORE.exists():
        shutil.rmtree(STORE)
    run("init")
    summary = {"store": str(STORE), "steps": []}

    first = retain_json(
        "project:demo-app",
        [
            {
                "kind": "preference",
                "subject": "Alice",
                "relation": "prefers_answer_style",
                "object": "详细解释",
                "text": "Alice 偏好详细解释，每一步都说明原因",
                "valid_from": "2026-11-20",
                "confidence": 0.9,
                "importance": 0.8,
            }
        ],
        {"source": "chat:2026-11-20", "occurred_at": "2026-11-20", "content": "Alice 希望回答详细解释"},
    )
    f_old = first["inserted"][0]
    summary["steps"].append({"step": "retain_old_preference", "id": f_old})

    heuristics = run(
        "retain",
        "--scope", "project:demo-app",
        "--source", "chat:2026-12-01",
        "--occurred-at", "2026-12-01",
        "--text", "Bob 喜欢先写测试再写代码。Bob 决定采用 SQLite。",
    )
    summary["steps"].append({"step": "retain_heuristic_text", "inserted": heuristics["inserted"]})

    new = retain_json(
        "project:demo-app",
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
                "functional": True,
            }
        ],
        {"source": "chat:2026-12-15", "occurred_at": "2026-12-15", "content": "Alice 改为偏好简洁回答"},
    )
    f_new = new["inserted"][0]
    summary["steps"].append(
        {"step": "retain_new_preference", "id": f_new, "superseded": new["superseded"]}
    )

    current = run(
        "recall", "Alice 回答风格", "--scope", "project:demo-app", "--as-of", "2026-12-19"
    )
    historical = run(
        "recall", "Alice 回答风格", "--scope", "project:demo-app",
        "--mode", "as_of", "--as-of", "2026-12-01",
    )
    changed = run(
        "recall", "Alice", "--scope", "project:demo-app",
        "--mode", "changed", "--since", "2026-12-14", "--as-of", "2026-12-19",
    )
    summary["steps"].append(
        {
            "step": "recall_current",
            "ids": [item["id"] for item in current["items"]],
            "top_text": current["items"][0]["text"] if current["items"] else None,
        }
    )
    summary["steps"].append(
        {
            "step": "recall_as_of_2026-12-01",
            "ids": [item["id"] for item in historical["items"]],
            "top_text": historical["items"][0]["text"] if historical["items"] else None,
        }
    )
    summary["steps"].append(
        {"step": "recall_changed_since_2026-12-14", "ids": [item["id"] for item in changed["items"]]}
    )

    bob = run("recall", "Bob 测试", "--scope", "project:demo-app", "--as-of", "2026-12-19")
    summary["steps"].append(
        {"step": "recall_bob", "ids": [item["id"] for item in bob["items"]],
         "top_text": bob["items"][0]["text"] if bob["items"] else None}
    )

    bundle = run("reflect", "--scope", "project:demo-app", "--topic", "Alice", "--as-of", "2026-12-19")
    obs = run(
        "reflect", "--scope", "project:demo-app",
        "--kind", "observation", "--topic", "回答风格",
        "--text", "Alice 的协作偏好是结论先行、表达简洁",
        "--evidence", f_new,
    )
    obs_id = obs["observation"]["id"]
    obs_recall = run(
        "recall", "协作偏好", "--scope", "project:demo-app", "--as-of", "2026-12-19"
    )
    summary["steps"].append(
        {
            "step": "reflect_and_recall_observation",
            "evidence_bundle_ids": [item["id"] for item in bundle["evidence"]],
            "observation_id": obs_id,
            "top_layer": obs_recall["items"][0]["layer"] if obs_recall["items"] else None,
            "top_text": obs_recall["items"][0]["text"] if obs_recall["items"] else None,
        }
    )

    provenance = run("evidence", f_old)
    summary["steps"].append(
        {
            "step": "evidence_old_fact",
            "status": provenance["fact"]["status"],
            "superseded_by": provenance["fact"]["superseded_by"],
            "source": provenance["episode"]["source"] if provenance["episode"] else None,
        }
    )

    export_path = STORE / "memory.md"
    run("export", "--out", str(export_path))
    summary["steps"].append({"step": "export", "path": str(export_path)})
    summary["checks"] = {
        "current_uses_new_fact": [item["id"] for item in current["items"]] == [f_new],
        "historical_uses_old_fact": [item["id"] for item in historical["items"]] == [f_old],
        "changed_sees_both": set(item["id"] for item in changed["items"]) == {f_old, f_new},
        "observation_recalled_first": bool(obs_recall["items"]) and obs_recall["items"][0]["id"] == obs_id,
        "export_exists": export_path.exists(),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not all(summary["checks"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
