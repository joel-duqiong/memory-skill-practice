#!/usr/bin/env python3
"""Minimal OpenSpec knowledge flywheel ingestion.

Reads an OpenSpec change directory (proposal.md, design.md, tasks.md, specs/)
and stores:
  - full Markdown documents + FTS index
  - requirements -> rule facts
  - scenarios -> test_case facts
  - design Decision / Workflow headings -> decision / workflow facts
  - capability + backticked terms -> entities
  - change record + relations through the existing memory schema

No LLM call is required; the Agent can refine/add decisions later with `retain`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import memory  # noqa: E402

REQ_RE = re.compile(r"^###\s+Requirement\s*[:：]\s*(.+?)\s*$", re.IGNORECASE)
SCEN_RE = re.compile(r"^####\s+Scenario\s*[:：]\s*(.+?)\s*$", re.IGNORECASE)
DELTA_RE = re.compile(r"^##\s+(ADDED|MODIFIED|REMOVED|RENAMED)\s+Requirements\b", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
BACKTICK_RE = re.compile(r"`([^`\n]{2,60})`")


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def slugify(text: str) -> str:
    slug = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "_", (text or "").strip().lower()).strip("_")
    if len(slug) > 64:
        digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:8]
        slug = f"{slug[:44]}_{digest}"
    if not slug:
        slug = hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:10]
    return slug


def strip_md(line: str) -> str:
    s = line.strip()
    if s in {"---", "***", "___"}:
        return ""
    s = re.sub(r"^[-*+]\s+", "", s)
    s = re.sub(r"^\d+[.)]\s+", "", s)
    s = s.replace("**", "").replace("`", "")
    return collapse(s)


def first_heading(text: str, default: str) -> str:
    for line in (text or "").splitlines():
        m = re.match(r"^#\s+(.+?)\s*$", line)
        if m:
            return m.group(1).strip()
    return default


def doc_summary(text: str, limit: int = 200) -> str:
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("```") or s in {"---", "***"}:
            continue
        s = collapse(s.replace("**", "").replace("`", ""))
        if s:
            return s[:limit]
    return ""


def doc_id_for(scope: str, change_id: str, rel_path: str) -> str:
    key = f"{scope}|{change_id}|{rel_path}".encode("utf-8")
    return "D-" + hashlib.sha1(key).hexdigest()[:12]


def change_pk_for(scope: str, change_id: str) -> str:
    key = f"{scope}|{change_id}".encode("utf-8")
    return "CH-" + hashlib.sha1(key).hexdigest()[:12]


def parse_spec_file(text: str, rel_path: Path):
    parts = rel_path.parts
    if "specs" in parts:
        idx = parts.index("specs")
        capability = "/".join(parts[idx + 1 : -1]) or rel_path.stem
    else:
        capability = rel_path.stem

    requirements = []
    delta = "ADDED"
    current_req = None
    current_scen = None

    def flush_scen():
        nonlocal current_scen
        if current_scen is not None and current_req is not None:
            lines = [strip_md(line) for line in current_scen["lines"] if strip_md(line)]
            scenario_text = "；".join(lines) if lines else current_scen["name"]
            current_req["scenarios"].append({"name": current_scen["name"], "text": scenario_text})
        current_scen = None

    def flush_req():
        nonlocal current_req
        flush_scen()
        if current_req is not None:
            lines = [strip_md(line) for line in current_req["body"] if strip_md(line)]
            current_req["statement"] = " ".join(lines) if lines else current_req["title"]
            requirements.append(current_req)
        current_req = None

    for raw in (text or "").splitlines():
        line = raw.rstrip()
        m = DELTA_RE.match(line)
        if m:
            flush_req()
            delta = m.group(1).upper()
            continue
        m = REQ_RE.match(line)
        if m:
            flush_req()
            current_req = {"delta": delta, "title": m.group(1).strip(), "body": [], "scenarios": []}
            continue
        m = SCEN_RE.match(line)
        if m and current_req is not None:
            flush_scen()
            current_scen = {"name": m.group(1).strip(), "lines": []}
            continue
        if re.match(r"^#{1,4}\s+", line):
            if current_scen is not None:
                flush_scen()
            if line.startswith("## "):
                flush_req()
            continue
        if current_req is not None:
            if current_scen is not None:
                current_scen["lines"].append(line)
            else:
                current_req["body"].append(line)
    flush_req()
    return capability, requirements


def parse_spec_facts(text: str, rel_path: Path, change_id: str, effective_date: str):
    capability, requirements = parse_spec_file(text, rel_path)
    facts, removed = [], []
    for req in requirements:
        title = req["title"]
        req_slug = slugify(title)
        if req["delta"] == "REMOVED":
            removed.append({"capability": capability, "title": title, "slug": req_slug})
            continue
        statement = collapse(req["statement"]) or title
        facts.append(
            {
                "kind": "rule",
                "subject": capability,
                "relation": f"requirement:{req_slug}",
                "object": statement,
                "text": f"{capability} 规则「{title}」：{statement}",
                "valid_from": effective_date,
                "confidence": 0.85,
                "importance": 0.80,
                "source_trust": 0.80,
                "functional": True,
            }
        )
        for scenario in req["scenarios"]:
            scen_slug = slugify(scenario["name"])
            scen_text = collapse(scenario["text"]) or scenario["name"]
            facts.append(
                {
                    "kind": "test_case",
                    "subject": capability,
                    "relation": f"scenario:{req_slug}:{scen_slug}",
                    "object": scen_text,
                    "text": f"{capability} 测试场景「{scenario['name']}」：{scen_text}",
                    "valid_from": effective_date,
                    "confidence": 0.85,
                    "importance": 0.75,
                    "source_trust": 0.80,
                    "functional": True,
                }
            )
    return capability, facts, removed


def parse_markdown_sections(text: str):
    sections = []
    current = None
    for line in (text or "").splitlines():
        m = HEADING_RE.match(line)
        if m:
            if current is not None:
                sections.append(current)
            current = {"level": len(m.group(1)), "title": m.group(2).strip(), "lines": []}
        elif current is not None:
            current["lines"].append(line)
    if current is not None:
        sections.append(current)
    return sections


def parse_design_facts(text: str, change_id: str, effective_date: str):
    facts = []
    for section in parse_markdown_sections(text):
        title = section["title"]
        kind = None
        if re.match(r"^(decision|adr|architecture decision)\b\s*[:：-]?\s*", title, re.IGNORECASE) or title.startswith("决策"):
            kind = "decision"
        elif re.match(r"^(workflow|flow)\b\s*[:：-]?\s*", title, re.IGNORECASE) or title.startswith("流程"):
            kind = "workflow"
        if kind is None:
            continue
        body = collapse(" ".join(strip_md(line) for line in section["lines"] if strip_md(line)))
        if not body:
            continue
        name = re.sub(
            r"^(Decision|ADR|Architecture Decision|Workflow|Flow|决策|流程)\s*[:：-]?\s*",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip() or kind
        slug = slugify(name)
        facts.append(
            {
                "kind": kind,
                "subject": change_id,
                "relation": f"{kind}:{slug}",
                "object": body,
                "text": f"{change_id} {kind}「{name}」：{body}",
                "valid_from": effective_date,
                "confidence": 0.80,
                "importance": 0.75,
                "source_trust": 0.80,
                "functional": True,
            }
        )
    return facts


def collect_backtick_entities(texts):
    terms = set()
    for text in texts:
        for raw in BACKTICK_RE.findall(text or ""):
            term = raw.strip()
            if not term or len(term) > 60 or re.search(r"\s", term):
                continue
            if term.startswith(("http://", "https://", "/")):
                continue
            if term.casefold() in {"when", "then", "given", "and", "or", "shalls"}:
                continue
            terms.add(term)
    return sorted(terms)


def _parse_change_meta(change_dir: Path):
    name = change_dir.name
    parts = [p.lower() for p in change_dir.parts]
    m = re.match(r"^(\d{4}-\d{2}-\d{2})-(.+)$", name)
    if m and "archive" in parts:
        return m.group(2), True, m.group(1)
    return name, False, None


def extract_anchors(rel_path: str, text: str):
    anchors = []
    seen = {}
    for line in (text or "").splitlines():
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not m:
            continue
        title = m.group(2).strip()
        base = f"{rel_path}#{title}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        anchor_id = base if count == 1 else f"{base} [{count}]"
        anchors.append({"id": anchor_id, "level": len(m.group(1)), "title": title})
    if not anchors:
        anchors.append({"id": f"{rel_path}#(document)", "level": 0, "title": "(document)"})
    return anchors


def build_bundle(change_dir: Path):
    if not change_dir.is_dir():
        raise memory.SkillError(f"OpenSpec change dir not found: {change_dir}")
    change_id, archived, archived_date = _parse_change_meta(change_dir)
    effective = archived_date or memory.today()
    doc_files = []
    for fname in ("proposal.md", "design.md", "tasks.md"):
        path = change_dir / fname
        if path.is_file():
            doc_files.append((path, fname, fname[:-3]))
    specs_dir = change_dir / "specs"
    if specs_dir.is_dir():
        for path in sorted(specs_dir.rglob("*.md")):
            if path.is_file():
                doc_files.append((path, path.relative_to(change_dir).as_posix(), "spec"))
    if not doc_files:
        raise memory.SkillError(f"no OpenSpec markdown files found in {change_dir}")
    documents = []
    for path, rel, doc_type in doc_files:
        text = path.read_text(encoding="utf-8")
        documents.append(
            {
                "rel_path": rel,
                "doc_type": doc_type,
                "title": first_heading(text, path.stem),
                "summary": doc_summary(text),
                "content": text,
                "anchors": extract_anchors(rel, text),
            }
        )
    instructions = (
        "Read the OpenSpec documents and extract durable project knowledge as JSON "
        "{\"facts\": [...]}. Every fact MUST include source_ref copied from the "
        "document anchors (e.g. 'specs/order/spec.md#Requirement: Order cancellation'). "
        "Cover every Requirement (kind=rule), Scenario (kind=test_case), and any "
        "Decision/Workflow heading with matching facts. "
        "Prefer rule for requirements/acceptance rules, test_case for scenarios, "
        "decision for design rationale/trade-offs, workflow for multi-step "
        "processes/SOP, experience for lessons learned, fact for stable facts. "
        "Keep text self-contained, include valid_from, and never store secrets. "
        "Validate with: memory.py validate-extraction --bundle <bundle.json> --extraction <facts.json>; "
        "save with: memory.py retain --scope <scope> --json-file -"
    )
    fact_schema = {
        "facts": [
            {
                "kind": "rule | test_case | decision | workflow | experience | fact",
                "subject": "entity/capability or null",
                "relation": "short snake_case slot or null",
                "object": "value or null",
                "text": "self-contained sentence",
                "valid_from": effective,
                "confidence": 0.8,
                "importance": 0.7,
                "source_trust": 0.8,
                "functional": True,
                "source_ref": "rel_path#Heading, copied from document anchors",
            }
        ]
    }
    return {
        "change_dir": str(change_dir),
        "change_id": change_id,
        "archived": archived,
        "effective_date": effective,
        "documents": documents,
        "instructions": instructions,
        "fact_schema": fact_schema,
    }


def discover_change_dirs(openspec_dir: Path, include_active: bool = False):
    changes_dir = openspec_dir / "changes"
    if not changes_dir.is_dir():
        raise memory.SkillError(f"OpenSpec changes dir not found: {changes_dir}")
    ordered = []
    if include_active:
        for child in sorted(changes_dir.iterdir()):
            if child.is_dir() and child.name != "archive":
                ordered.append(child)
    archive_dir = changes_dir / "archive"
    if archive_dir.is_dir():
        for child in sorted(archive_dir.iterdir()):
            if child.is_dir():
                ordered.append(child)
    return ordered


def ingest(store: Path, scope: str, change_dir: Path, effective_date=None):
    if not change_dir.is_dir():
        raise memory.SkillError(f"OpenSpec change dir not found: {change_dir}")
    change_id, archived, archived_date = _parse_change_meta(change_dir)
    effective = memory.norm_date(effective_date or archived_date or memory.today(), "effective_date")

    doc_files = []
    for fname in ("proposal.md", "design.md", "tasks.md"):
        path = change_dir / fname
        if path.is_file():
            doc_files.append((path, fname, fname[:-3]))
    specs_dir = change_dir / "specs"
    if specs_dir.is_dir():
        for path in sorted(specs_dir.rglob("*.md")):
            if path.is_file():
                rel = path.relative_to(change_dir).as_posix()
                doc_files.append((path, rel, "spec"))
    if not doc_files:
        raise memory.SkillError(f"no OpenSpec markdown files found in {change_dir}")

    docs_data = []
    spec_facts = []
    design_facts = []
    removed = []
    entity_terms = set()
    all_texts = []
    proposal_title = None

    for path, rel, doc_type in doc_files:
        text = path.read_text(encoding="utf-8")
        all_texts.append(text)
        title = first_heading(text, path.stem)
        if doc_type == "proposal" and proposal_title is None:
            proposal_title = title
        docs_data.append(
            {
                "rel_path": rel,
                "doc_type": doc_type,
                "title": title,
                "content": text,
                "summary": doc_summary(text),
            }
        )
        if doc_type == "spec":
            capability, facts, removed_items = parse_spec_facts(text, Path(rel), change_id, effective)
            spec_facts.extend(facts)
            removed.extend(removed_items)
            entity_terms.add(capability)
        elif doc_type == "design":
            design_facts.extend(parse_design_facts(text, change_id, effective))
    entity_terms.update(collect_backtick_entities(all_texts))
    facts = spec_facts + design_facts
    change_title = proposal_title or change_id
    status = "archived" if archived else "active"

    conn = memory.connect(store)
    now = memory.now_iso()
    change_pk = change_pk_for(scope, change_id)
    existing_change = conn.execute(
        "SELECT * FROM changes WHERE scope=? AND change_id=?", (scope, change_id)
    ).fetchone()
    if existing_change:
        conn.execute(
            "UPDATE changes SET title=?, status=?, archived_at=?, source_path=?, updated_at=? WHERE id=?",
            (change_title, status, archived_date, str(change_dir), now, existing_change["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO changes(id, scope, change_id, title, status, archived_at, source_path, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (change_pk, scope, change_id, change_title, status, archived_date, str(change_dir), now, now),
        )

    doc_ids = []
    for doc in docs_data:
        did = doc_id_for(scope, change_id, doc["rel_path"])
        doc_ids.append(did)
        existing = conn.execute("SELECT * FROM documents WHERE id=?", (did,)).fetchone()
        if existing:
            verification = existing["verification_status"]
            if existing["content"] != doc["content"]:
                verification = "unverified"
            conn.execute(
                "UPDATE documents SET change_id=?, doc_type=?, title=?, path=?, content=?, summary=?, "
                "verification_status=?, updated_at=? WHERE id=?",
                (
                    change_id,
                    doc["doc_type"],
                    doc["title"],
                    doc["rel_path"],
                    doc["content"],
                    doc["summary"],
                    verification,
                    now,
                    did,
                ),
            )
            conn.execute("DELETE FROM documents_fts WHERE doc_id=?", (did,))
            conn.execute(
                "INSERT INTO documents_fts(doc_id, title, content) VALUES(?,?,?)",
                (did, doc["title"], doc["content"]),
            )
        else:
            conn.execute(
                "INSERT INTO documents(id, scope, change_id, doc_type, title, path, content, summary, "
                "verification_status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    did,
                    scope,
                    change_id,
                    doc["doc_type"],
                    doc["title"],
                    doc["rel_path"],
                    doc["content"],
                    doc["summary"],
                    "unverified",
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO documents_fts(doc_id, title, content) VALUES(?,?,?)",
                (did, doc["title"], doc["content"]),
            )

    for term in sorted(entity_terms):
        if term:
            memory.ensure_entity(conn, scope, term, None, now)

    removed_ids = []
    for item in removed:
        subject_key = memory.norm_key(item["capability"])
        req_relation = memory.norm_key(f"requirement:{item['slug']}")
        scen_prefix = memory.norm_key(f"scenario:{item['slug']}:") + "%"
        rows = conn.execute(
            "SELECT * FROM facts WHERE scope=? AND subject_key=? AND status='active' "
            "AND (relation_key=? OR relation_key LIKE ?)",
            (scope, subject_key, req_relation, scen_prefix),
        ).fetchall()
        for row in rows:
            valid_to = row["valid_to"]
            if valid_to is None or valid_to > effective:
                valid_to = effective
            conn.execute(
                "UPDATE facts SET status='invalidated', valid_to=?, verification_note=?, updated_at=? WHERE id=?",
                (valid_to, f"removed by openspec:{change_id}", now, row["id"]),
            )
            removed_ids.append(row["id"])
    conn.commit()
    conn.close()

    retain_summary = {"inserted": [], "duplicates": [], "superseded": []}
    if facts:
        payload = {
            "episode": {
                "source": f"openspec:{change_id}",
                "occurred_at": effective,
                "content": f"OpenSpec change {change_id} ({len(docs_data)} docs)",
            },
            "facts": facts,
        }
        command = [
            sys.executable,
            str(SCRIPT_DIR / "memory.py"),
            "--store",
            str(store),
            "retain",
            "--scope",
            scope,
            "--json-file",
            "-",
        ]
        proc = subprocess.run(
            command,
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        if proc.returncode != 0:
            raise memory.SkillError(f"retain failed: {proc.stderr.strip() or proc.stdout.strip()}")
        out = json.loads(proc.stdout)
        retain_summary = {key: out.get(key, []) for key in ("inserted", "duplicates", "superseded")}

    memory.append_event(
        store,
        "openspec_ingest",
        {
            "scope": scope,
            "change_id": change_id,
            "docs": len(doc_ids),
            "inserted": retain_summary["inserted"],
            "superseded": retain_summary["superseded"],
            "removed": removed_ids,
        },
    )
    return {
        "ok": True,
        "command": "ingest-openspec",
        "store": str(store),
        "scope": scope,
        "change_id": change_id,
        "change_title": change_title,
        "change_status": status,
        "archived": archived,
        "effective_date": effective,
        "docs": len(doc_ids),
        "doc_ids": doc_ids,
        "entities": len([t for t in entity_terms if t]),
        "facts": retain_summary,
        "removed_fact_ids": removed_ids,
    }
