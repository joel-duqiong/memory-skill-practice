#!/usr/bin/env python3
"""Local-first temporal memory CLI for the memory-skill package.

No MCP, no server, no third-party dependencies. Data lives in a local store:
  - memory.sqlite3   main index (facts, entities, episodes, observations, FTS5)
  - events.jsonl     append-only audit log
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

FACT_KINDS = {"fact", "preference", "decision", "experience", "rule", "workflow", "test_case"}
OBS_KINDS = {"observation", "mental_model"}
ALL_KINDS = FACT_KINDS | OBS_KINDS
# Calibrated on real prompt-asset corpus (test-project/calibration-report.json).
SUPPORT_LOW_THRESHOLD = float(os.environ.get("MEMORY_SUPPORT_LOW_THRESHOLD", "0.58"))
SUPPORT_WEAK_THRESHOLD = float(os.environ.get("MEMORY_SUPPORT_WEAK_THRESHOLD", "0.70"))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
ASCII_RE = re.compile(r"[a-zA-Z0-9_]{2,}")
CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


class SkillError(Exception):
    pass


def today() -> str:
    return datetime.now().astimezone().date().isoformat()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_date(value, field: str = "date"):
    if value is None or value == "":
        return None
    s = str(value).strip()
    if s in ("now", "today"):
        return today()
    m = DATE_RE.match(s)
    if not m:
        raise SkillError(f"{field} must be YYYY-MM-DD or ISO datetime, got: {value!r}")
    try:
        date.fromisoformat(m.group(0))
    except ValueError as exc:
        raise SkillError(f"invalid {field}: {value!r}") from exc
    return m.group(0)


def norm_key(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def clean_text(value):
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def clamp01(value, default: float) -> float:
    if value is None or value == "":
        return default
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise SkillError(f"numeric value expected, got: {value!r}") from exc
    return max(0.0, min(1.0, f))


def gen_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def resolve_store(args) -> Path:
    raw = getattr(args, "store", None) or os.environ.get("MEMORY_DIR") or str(Path.cwd() / ".memory")
    return Path(raw).expanduser().resolve()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS episodes (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  source TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  content TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  name TEXT NOT NULL,
  canonical_name TEXT NOT NULL,
  aliases TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(scope, canonical_name)
);

CREATE TABLE IF NOT EXISTS facts (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'fact',
  subject TEXT,
  subject_key TEXT,
  relation TEXT,
  relation_key TEXT,
  object TEXT,
  text TEXT NOT NULL,
  valid_from TEXT NOT NULL,
  valid_to TEXT,
  recorded_at TEXT NOT NULL,
  source TEXT NOT NULL,
  episode_id TEXT,
  confidence REAL NOT NULL DEFAULT 0.8,
  importance REAL NOT NULL DEFAULT 0.5,
  status TEXT NOT NULL DEFAULT 'active',
  superseded_by TEXT,
  functional INTEGER NOT NULL DEFAULT 1,
  verification_status TEXT NOT NULL DEFAULT 'unverified',
  verified_at TEXT,
  verification_note TEXT,
  source_trust REAL NOT NULL DEFAULT 0.7,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS observations (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'observation',
  topic TEXT,
  text TEXT NOT NULL,
  evidence_ids TEXT NOT NULL DEFAULT '[]',
  confidence REAL NOT NULL DEFAULT 0.7,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT
);

CREATE TABLE IF NOT EXISTS embeddings (
  object_id TEXT NOT NULL,
  model TEXT NOT NULL,
  object_type TEXT NOT NULL,
  dim INTEGER NOT NULL,
  vector BLOB NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (object_id, model)
);

CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  change_id TEXT,
  doc_type TEXT NOT NULL,
  title TEXT NOT NULL,
  path TEXT NOT NULL,
  content TEXT NOT NULL,
  summary TEXT,
  verification_status TEXT NOT NULL DEFAULT 'unverified',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changes (
  id TEXT PRIMARY KEY,
  scope TEXT NOT NULL,
  change_id TEXT NOT NULL,
  title TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  archived_at TEXT,
  source_path TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(scope, change_id)
);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
  doc_id UNINDEXED,
  title,
  content,
  tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
  fact_id UNINDEXED,
  text,
  subject,
  relation,
  object,
  tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS observations_fts USING fts5(
  obs_id UNINDEXED,
  text,
  topic,
  tokenize='trigram'
);

CREATE INDEX IF NOT EXISTS idx_facts_scope ON facts(scope);
CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(scope, subject_key, relation_key);
CREATE INDEX IF NOT EXISTS idx_facts_status ON facts(status);
CREATE INDEX IF NOT EXISTS idx_observations_scope ON observations(scope);
CREATE INDEX IF NOT EXISTS idx_documents_scope ON documents(scope);
CREATE INDEX IF NOT EXISTS idx_documents_change ON documents(scope, change_id);
"""


FACT_MIGRATIONS = [
    ("verification_status", "TEXT NOT NULL DEFAULT 'unverified'"),
    ("verified_at", "TEXT"),
    ("verification_note", "TEXT"),
    ("source_trust", "REAL NOT NULL DEFAULT 0.7"),
]


def migrate_schema(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(facts)").fetchall()}
    changed = False
    for name, ddl in FACT_MIGRATIONS:
        if name not in columns:
            conn.execute(f"ALTER TABLE facts ADD COLUMN {name} {ddl}")
            changed = True
    if changed:
        conn.commit()


def connect(store: Path) -> sqlite3.Connection:
    store.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(store / "memory.sqlite3"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    migrate_schema(conn)
    return conn


def append_event(store: Path, event: str, payload: dict):
    store.mkdir(parents=True, exist_ok=True)
    record = {"ts": now_iso(), "event": event, **payload}
    with open(store / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def ensure_entity(conn, scope: str, name, aliases=None, now=None):
    name = clean_text(name)
    if not name:
        return None
    key = norm_key(name)
    now = now or now_iso()
    row = conn.execute(
        "SELECT * FROM entities WHERE scope=? AND canonical_name=?", (scope, key)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO entities(id, scope, name, canonical_name, aliases, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (gen_id("E"), scope, name, key, json.dumps(aliases or [], ensure_ascii=False), now, now),
        )
        return key
    existing = json.loads(row["aliases"] or "[]")
    changed = False
    for alias in aliases or []:
        alias = clean_text(alias)
        if alias and alias not in existing:
            existing.append(alias)
            changed = True
    if changed:
        conn.execute(
            "UPDATE entities SET aliases=?, updated_at=? WHERE id=?",
            (json.dumps(existing, ensure_ascii=False), now, row["id"]),
        )
    return key


def create_episode(conn, scope: str, source: str, occurred_at: str, content: str) -> str:
    eid = gen_id("EP")
    conn.execute(
        "INSERT INTO episodes(id, scope, source, occurred_at, content, created_at) VALUES(?,?,?,?,?,?)",
        (eid, scope, source, occurred_at, content or "", now_iso()),
    )
    return eid


def merge_source(existing: str, new: str) -> str:
    parts = [p.strip() for p in (existing or "").split(";") if p.strip()]
    new = (new or "").strip()
    if new and new not in parts:
        parts.append(new)
    return "; ".join(parts)


def overlaps(a_from, a_to, b_from, b_to) -> bool:
    a_from = a_from or "0000-01-01"
    b_from = b_from or "0000-01-01"
    return (a_to is None or b_from < a_to) and (b_to is None or a_from < b_to)


def serialize_fact(row) -> dict:
    d = dict(row)
    for key in ("subject_key", "relation_key", "functional"):
        d.pop(key, None)
    d.setdefault("verification_status", "unverified")
    d.setdefault("source_trust", 0.7)
    return d


def serialize_obs(row) -> dict:
    d = dict(row)
    d["evidence_ids"] = json.loads(d.get("evidence_ids") or "[]")
    return d


def add_fact_fts(conn, fact_id: str, text, subject, relation, obj):
    conn.execute(
        "INSERT INTO facts_fts(fact_id, text, subject, relation, object) VALUES(?,?,?,?,?)",
        (fact_id, text or "", subject or "", relation or "", obj or ""),
    )


def add_obs_fts(conn, obs_id: str, text, topic):
    conn.execute(
        "INSERT INTO observations_fts(obs_id, text, topic) VALUES(?,?,?)",
        (obs_id, text or "", topic or ""),
    )


def normalize_retain_payload(data):
    episode = {}
    if isinstance(data, list):
        facts = data
    elif isinstance(data, dict):
        if "facts" in data:
            facts = data["facts"]
            if isinstance(data.get("episode"), dict):
                episode = data["episode"]
            else:
                episode = {k: data[k] for k in ("source", "occurred_at", "content") if k in data}
        elif any(k in data for k in ("text", "subject", "object", "relation")):
            facts = [data]
        else:
            raise SkillError("JSON payload must contain 'facts' or a single fact object")
    else:
        raise SkillError("JSON payload must be an object or array")
    if not isinstance(facts, list):
        raise SkillError("'facts' must be an array")
    return facts, episode


def cmd_init(args):
    store = resolve_store(args)
    conn = connect(store)
    conn.close()
    (store / "events.jsonl").touch(exist_ok=True)
    emit({"ok": True, "command": "init", "store": str(store), "db": str(store / "memory.sqlite3")})


def cmd_retain(args):
    store = resolve_store(args)
    conn = connect(store)
    episode_meta = {}
    if args.json_file:
        raw = sys.stdin.read() if args.json_file == "-" else Path(args.json_file).read_text(encoding="utf-8")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SkillError(f"invalid JSON payload: {exc}") from exc
        facts, episode_meta = normalize_retain_payload(data)
        content = args.text or episode_meta.get("content") or json.dumps(data, ensure_ascii=False)
    elif args.text:
        if args.extract == "llm":
            from extract import llm_extract

            facts = llm_extract(args.text, source=args.source or "llm")
        else:
            from extract import heuristic_extract

            facts = heuristic_extract(args.text)
        content = args.text
    else:
        raise SkillError("retain requires --json-file or --text")
    if not facts:
        raise SkillError("no facts to retain")

    scope = clean_text(args.scope) or clean_text(episode_meta.get("scope")) or "default"
    source = clean_text(args.source) or clean_text(episode_meta.get("source")) or "manual"
    occurred_at = norm_date(
        args.occurred_at or episode_meta.get("occurred_at") or today(), "occurred_at"
    )
    eid = create_episode(conn, scope, source, occurred_at, content)
    now = now_iso()
    inserted, duplicates, superseded = [], [], []

    for raw_fact in facts:
        if not isinstance(raw_fact, dict):
            raise SkillError("each fact must be a JSON object")
        text = clean_text(raw_fact.get("text"))
        subject = clean_text(raw_fact.get("subject") or raw_fact.get("entity"))
        relation = clean_text(raw_fact.get("relation") or raw_fact.get("predicate"))
        obj = clean_text(raw_fact.get("object") or raw_fact.get("value"))
        if not text:
            if subject and relation and obj:
                text = f"{subject} {relation} {obj}"
            else:
                raise SkillError("fact.text is required")
        kind = clean_text(raw_fact.get("kind") or args.kind) or "fact"
        if kind not in ALL_KINDS:
            raise SkillError(f"unsupported fact kind: {kind!r}")
        if kind in OBS_KINDS:
            raise SkillError("observations/mental models must be written with the 'reflect' command")
        valid_from = norm_date(
            raw_fact.get("valid_from") or args.valid_from or occurred_at, "valid_from"
        )
        vt_raw = raw_fact.get("valid_to") if "valid_to" in raw_fact else args.valid_to
        valid_to = norm_date(vt_raw, "valid_to") if vt_raw else None
        if valid_from is None:
            valid_from = occurred_at
        if valid_to is not None and valid_to <= valid_from:
            raise SkillError(f"valid_to ({valid_to}) must be after valid_from ({valid_from})")
        confidence = clamp01(raw_fact.get("confidence", args.confidence), 0.8)
        importance = clamp01(raw_fact.get("importance"), 0.5)
        verification_status = clean_text(raw_fact.get("verification_status")) or "unverified"
        if verification_status != "unverified":
            raise SkillError(
                "retain can only write unverified facts; use `verify` or `dispute` afterwards"
            )
        verification_note = clean_text(raw_fact.get("verification_note"))
        verified_at = None
        source_trust = clamp01(raw_fact.get("source_trust", getattr(args, "source_trust", None)), 0.7)
        functional = bool(raw_fact.get("functional", True)) if relation else False
        subject_key = norm_key(subject) or None
        relation_key = norm_key(relation) or None
        object_key = norm_key(obj) or ""
        new_id = gen_id("F")

        duplicate_row = None
        if subject_key and relation_key:
            rows = conn.execute(
                "SELECT * FROM facts WHERE scope=? AND subject_key=? AND relation_key=? "
                "AND status NOT IN ('forgotten', 'invalidated')",
                (scope, subject_key, relation_key),
            ).fetchall()
            for row in rows:
                if norm_key(row["object"]) == object_key and overlaps(
                    valid_from, valid_to, row["valid_from"], row["valid_to"]
                ):
                    duplicate_row = row
                    break
        else:
            rows = conn.execute(
                "SELECT * FROM facts WHERE scope=? AND (subject_key IS NULL OR subject_key='') "
                "AND status NOT IN ('forgotten', 'invalidated')",
                (scope,),
            ).fetchall()
            for row in rows:
                if norm_key(row["text"]) == norm_key(text) and overlaps(
                    valid_from, valid_to, row["valid_from"], row["valid_to"]
                ):
                    duplicate_row = row
                    break

        if duplicate_row is not None:
            merged_conf = max(float(duplicate_row["confidence"]), confidence)
            merged_imp = max(float(duplicate_row["importance"]), importance)
            merged_src = merge_source(duplicate_row["source"], source)
            merged_vs = duplicate_row["verification_status"] or "unverified"
            merged_va = duplicate_row["verified_at"]
            if verification_status == "verified" and merged_vs != "verified":
                merged_vs = "verified"
                merged_va = now
            elif verification_status == "disputed" and merged_vs == "unverified":
                merged_vs = "disputed"
            merged_note = verification_note or duplicate_row["verification_note"]
            merged_trust = max(float(duplicate_row["source_trust"] or 0.7), source_trust)
            conn.execute(
                "UPDATE facts SET confidence=?, importance=?, source=?, updated_at=?, "
                "verification_status=?, verified_at=?, verification_note=?, source_trust=? WHERE id=?",
                (
                    merged_conf,
                    merged_imp,
                    merged_src,
                    now,
                    merged_vs,
                    merged_va,
                    merged_note,
                    merged_trust,
                    duplicate_row["id"],
                ),
            )
            duplicates.append(duplicate_row["id"])
            continue

        status = "active"
        new_valid_to = valid_to
        superseded_by = None
        if subject_key and relation_key and functional:
            rows = conn.execute(
                "SELECT * FROM facts WHERE scope=? AND subject_key=? AND relation_key=? "
                "AND status NOT IN ('forgotten', 'invalidated')",
                (scope, subject_key, relation_key),
            ).fetchall()
            for row in rows:
                if norm_key(row["object"]) == object_key:
                    continue
                if not overlaps(valid_from, valid_to, row["valid_from"], row["valid_to"]):
                    continue
                if row["valid_from"] <= valid_from:
                    if row["valid_to"] is None or row["valid_to"] > valid_from:
                        conn.execute(
                            "UPDATE facts SET valid_to=?, status='superseded', superseded_by=?, updated_at=? WHERE id=?",
                            (valid_from, new_id, now, row["id"]),
                        )
                        superseded.append(row["id"])
                else:
                    # Backdated fact: keep it valid only until the existing fact starts.
                    if new_valid_to is None or row["valid_from"] < new_valid_to:
                        new_valid_to = row["valid_from"]
                        status = "superseded"
                        superseded_by = row["id"]

        if subject:
            ensure_entity(conn, scope, subject, raw_fact.get("aliases"), now)

        conn.execute(
            "INSERT INTO facts(id, scope, kind, subject, subject_key, relation, relation_key, object, text, "
            "valid_from, valid_to, recorded_at, source, episode_id, confidence, importance, status, "
            "superseded_by, functional, created_at, updated_at, verification_status, verified_at, "
            "verification_note, source_trust) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id,
                scope,
                kind,
                subject,
                subject_key,
                relation,
                relation_key,
                obj,
                text,
                valid_from,
                new_valid_to,
                now,
                source,
                eid,
                confidence,
                importance,
                status,
                superseded_by,
                1 if functional else 0,
                now,
                now,
                verification_status,
                verified_at,
                verification_note,
                source_trust,
            ),
        )
        add_fact_fts(conn, new_id, text, subject, relation, obj)
        inserted.append(new_id)

    conn.commit()
    conn.close()
    append_event(
        store,
        "retain",
        {
            "scope": scope,
            "episode_id": eid,
            "inserted": inserted,
            "duplicates": duplicates,
            "superseded": superseded,
        },
    )
    emit(
        {
            "ok": True,
            "command": "retain",
            "store": str(store),
            "scope": scope,
            "episode_id": eid,
            "inserted": inserted,
            "duplicates": duplicates,
            "superseded": superseded,
            "count": len(inserted),
        }
    )


def query_tokens(query: str):
    q = (query or "").casefold()
    tokens = set(ASCII_RE.findall(q))
    for seq in CJK_RE.findall(q):
        if len(seq) <= 4:
            tokens.add(seq)
        for i in range(len(seq) - 1):
            tokens.add(seq[i : i + 2])
        for i in range(len(seq) - 2):
            tokens.add(seq[i : i + 3])
    return [t for t in tokens if t]


def lexical_score(query: str, fields) -> float:
    q = (query or "").strip().casefold()
    if not q:
        return 1.0
    hay = " ".join((f or "") for f in fields).casefold()
    tokens = query_tokens(q)
    if not tokens:
        return 1.0 if q in hay else 0.0
    matched = sum(1 for t in tokens if t in hay)
    score = matched / len(tokens)
    if q in hay:
        score = min(1.0, score + 0.3)
    return min(1.0, score)


def chunk_markdown(content: str, max_chars: int = 1200):
    sections = []
    heading = ""
    lines = []
    for line in (content or "").splitlines():
        m = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if m:
            if any(l.strip() for l in lines):
                sections.append((heading, "\n".join(lines).strip()))
            heading = m.group(1).strip()
            lines = [line]
        else:
            lines.append(line)
    if any(l.strip() for l in lines):
        sections.append((heading, "\n".join(lines).strip()))
    chunks = []
    for heading, text in sections:
        if len(text) <= max_chars:
            chunks.append({"heading": heading, "text": text})
            continue
        buf = ""
        for para in re.split(r"\n\s*\n", text):
            if buf and len(buf) + len(para) + 2 > max_chars:
                chunks.append({"heading": heading, "text": buf.strip()})
                buf = para
            else:
                buf = f"{buf}\n\n{para}".strip() if buf else para
        if buf.strip():
            chunks.append({"heading": heading, "text": buf.strip()})
    if not chunks and (content or "").strip():
        chunks.append({"heading": "", "text": content.strip()})
    return chunks


NEGATIVE_CN = ("禁止", "不得", "不允许", "不能", "不可", "拒绝", "严禁", "无需", "不必")
POSITIVE_CN = ("允许", "可以", "必须", "需要", "应该", "应当")
NEGATIVE_EN = ("must not", "shall not", "cannot", "can't", "not allowed", "disallow", "forbid", "forbidden", "never", "prohibited")
POSITIVE_EN = ("shall", "must", "may", "allow", "allows", "allowed", "require", "requires", "permit", "permits", "enable", "enables")


def text_polarity(text: str) -> str:
    low = (text or "").casefold()
    if any(word in low for word in NEGATIVE_CN) or any(
        re.search(rf"\b{re.escape(word)}\b", low) for word in NEGATIVE_EN
    ):
        return "negative"
    if any(word in low for word in POSITIVE_CN) or any(
        re.search(rf"\b{re.escape(word)}\b", low) for word in POSITIVE_EN
    ):
        return "positive"
    return "unknown"


SEMANTIC_CONDITION_THRESHOLD = 0.85
SEMANTIC_ACTION_THRESHOLD = 0.85
POLARITY_MARKERS = tuple(
    sorted(
        {
            *NEGATIVE_CN,
            *POSITIVE_CN,
            *NEGATIVE_EN,
            *POSITIVE_EN,
        },
        key=len,
        reverse=True,
    )
)


def split_rule_condition_action(text: str):
    text = text or ""
    low = text.casefold()
    best = None
    for marker in POLARITY_MARKERS:
        if re.search(r"[\u4e00-\u9fff]", marker):
            idx = low.find(marker)
            if idx >= 0:
                candidate = (idx, len(marker))
            else:
                candidate = None
        else:
            match = re.search(rf"\b{re.escape(marker)}\b", low)
            candidate = (match.start(), match.end() - match.start()) if match else None
        if candidate is not None and (best is None or candidate[0] < best[0]):
            best = candidate
    if best is None:
        return text.strip(), ""
    start, length = best
    before = text[:start].strip(" ，,。.;；:：")
    after = text[start + length :].strip(" ，,。.;；:：")
    return before, after


def semantic_rule_conflicts(rows, model=None, base_url=None):
    import embeddings

    rules = [
        row for row in rows
        if row["kind"] == "rule" and (row["verification_status"] or "unverified") != "disputed"
    ]
    splits = {row["id"]: split_rule_condition_action(row["text"]) for row in rules}
    pairs = []
    for i in range(len(rules)):
        for j in range(i + 1, len(rules)):
            a, b = rules[i], rules[j]
            if a["scope"] != b["scope"]:
                continue
            pa, pb = text_polarity(a["text"]), text_polarity(b["text"])
            if "unknown" in (pa, pb) or pa == pb:
                continue
            ca, aa = splits[a["id"]]
            cb, ab = splits[b["id"]]
            if not (ca and aa and cb and ab):
                continue
            pairs.append((a, b, pa, pb))
    if not pairs:
        return []
    components = set()
    for a, b, _, _ in pairs:
        for row in (a, b):
            condition, action = splits[row["id"]]
            components.add(condition)
            components.add(action)
    component_texts = sorted(components)
    vectors = embeddings.embed_texts(component_texts, model=model, base_url=base_url)
    vec_map = {text: vec for text, vec in zip(component_texts, vectors)}
    conflicts = []
    for a, b, pa, pb in pairs:
        cond_a, act_a = splits[a["id"]]
        cond_b, act_b = splits[b["id"]]
        cond_cos = embeddings.cosine(vec_map[cond_a], vec_map[cond_b])
        act_cos = embeddings.cosine(vec_map[act_a], vec_map[act_b])
        if cond_cos < SEMANTIC_CONDITION_THRESHOLD or act_cos < SEMANTIC_ACTION_THRESHOLD:
            continue
        ta = set(query_tokens(a["text"]))
        tb = set(query_tokens(b["text"]))
        union = ta | tb
        lex = len(ta & tb) / len(union) if union else 0.0
        conflicts.append(
            {
                "type": "potential_rule_conflict",
                "scope": a["scope"],
                "fact_ids": [a["id"], b["id"]],
                "similarity": round(lex, 3),
                "lexical_similarity": round(lex, 3),
                "semantic_condition_cosine": round(cond_cos, 3),
                "semantic_action_cosine": round(act_cos, 3),
                "semantic_similarity": round((cond_cos + act_cos) / 2.0, 3),
                "polarity": [pa, pb],
                "method": "semantic",
                "texts": [a["text"], b["text"]],
                "reason": "opposite polarity with semantically equivalent condition and action; needs review",
            }
        )
    return conflicts


def potential_rule_conflicts(rows, emb_map=None):
    rules = [
        row for row in rows
        if row["kind"] == "rule" and (row["verification_status"] or "unverified") != "disputed"
    ]
    conflicts = []
    for i in range(len(rules)):
        for j in range(i + 1, len(rules)):
            a, b = rules[i], rules[j]
            if a["scope"] != b["scope"]:
                continue
            pa, pb = text_polarity(a["text"]), text_polarity(b["text"])
            if "unknown" in (pa, pb) or pa == pb:
                continue
            ta = set(query_tokens(a["text"]))
            tb = set(query_tokens(b["text"]))
            union = ta | tb
            if not union:
                continue
            similarity = len(ta & tb) / len(union)
            if similarity >= 0.35:
                conflicts.append(
                    {
                        "type": "potential_rule_conflict",
                        "scope": a["scope"],
                        "fact_ids": [a["id"], b["id"]],
                        "similarity": round(similarity, 3),
                        "lexical_similarity": round(similarity, 3),
                        "polarity": [pa, pb],
                        "method": "lexical",
                        "texts": [a["text"], b["text"]],
                        "reason": "opposite polarity with high lexical overlap; needs review",
                    }
                )
    return conflicts


def recency_score(date_str, at: str) -> float:
    try:
        ref = date.fromisoformat((date_str or "")[:10])
        base = date.fromisoformat((at or today())[:10])
        days = max(0, (base - ref).days)
        return 1.0 / (1.0 + days / 90.0)
    except ValueError:
        return 0.5


def match_entity_keys(conn, scope: str, query: str):
    q = (query or "").casefold()
    if not q:
        return set()
    keys = set()
    for row in conn.execute(
        "SELECT canonical_name, name, aliases FROM entities WHERE scope=?", (scope,)
    ).fetchall():
        aliases = []
        try:
            aliases = json.loads(row["aliases"] or "[]")
        except json.JSONDecodeError:
            pass
        names = [row["canonical_name"], row["name"], *aliases]
        for name in names:
            name = (name or "").strip().casefold()
            if name and name in q:
                keys.add(row["canonical_name"])
                break
    return keys


def fts_query_ids(conn, table: str, id_column: str, query: str):
    q = (query or "").strip()
    if not q:
        return set()
    terms = []
    for term in re.split(r"\s+", q):
        term = term.strip()
        if len(term) >= 3:
            terms.append('"' + term.replace('"', '""') + '"')
    if not terms:
        return set()
    match = " OR ".join(terms)
    try:
        rows = conn.execute(
            f"SELECT {id_column} AS id FROM {table} WHERE {table} MATCH ?", (match,)
        ).fetchall()
        return {row["id"] for row in rows}
    except sqlite3.OperationalError:
        return set()


def cmd_embed(args):
    import embeddings

    store = resolve_store(args)
    conn = connect(store)
    scope = clean_text(args.scope)
    model = args.model or embeddings.get_model()
    base_url = args.base_url or embeddings.get_base_url()
    where = ""
    params = []
    if scope:
        where = "WHERE scope=?"
        params = [scope]
    facts = conn.execute(
        f"SELECT id, scope, text, subject, relation, object FROM facts {where}", tuple(params)
    ).fetchall()
    obs = conn.execute(f"SELECT id, scope, text, topic FROM observations {where}", tuple(params)).fetchall()
    existing = {
        row["object_id"]: row["updated_at"]
        for row in conn.execute("SELECT object_id, updated_at FROM embeddings WHERE model=?", (model,)).fetchall()
    }
    targets = []
    for row in facts:
        if not args.force and row["id"] in existing:
            continue
        targets.append((row["id"], "fact", row["text"]))
    for row in obs:
        if not args.force and row["id"] in existing:
            continue
        text = f"{row['topic']}：{row['text']}" if row["topic"] else row["text"]
        targets.append((row["id"], "observation", text))
    documents = conn.execute(
        f"SELECT id, scope, title, content, updated_at FROM documents {where}", tuple(params)
    ).fetchall()
    for row in documents:
        chunks = chunk_markdown(row["content"])
        chunk_ids = [f"{row['id']}#{i}" for i in range(len(chunks))]
        needs_embedding = args.force or any(
            cid not in existing or (existing.get(cid) or "") < (row["updated_at"] or "")
            for cid in chunk_ids
        )
        if not needs_embedding:
            continue
        conn.execute(
            "DELETE FROM embeddings WHERE model=? AND object_id LIKE ?",
            (model, f"{row['id']}#%"),
        )
        for i, chunk in enumerate(chunks):
            cid = f"{row['id']}#{i}"
            text = f"{row['title']}\n{chunk['heading']}\n{chunk['text']}".strip()
            targets.append((cid, "document_chunk", text))
    if not targets:
        conn.close()
        emit({"ok": True, "command": "embed", "store": str(store), "scope": scope, "model": model, "embedded": 0})
        return

    vectors = embeddings.embed_texts([t[2] for t in targets], model=model, base_url=base_url)
    now = now_iso()
    for (object_id, object_type, _), vector in zip(targets, vectors):
        conn.execute(
            "INSERT INTO embeddings(object_id, model, object_type, dim, vector, updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(object_id, model) DO UPDATE SET object_type=excluded.object_type, "
            "dim=excluded.dim, vector=excluded.vector, updated_at=excluded.updated_at",
            (object_id, model, object_type, len(vector), embeddings.pack_vector(vector), now),
        )
    conn.commit()
    conn.close()
    append_event(store, "embed", {"scope": scope, "model": model, "embedded": len(targets)})
    emit(
        {
            "ok": True,
            "command": "embed",
            "store": str(store),
            "scope": scope,
            "model": model,
            "embedded": len(targets),
            "ids": [t[0] for t in targets],
        }
    )


def cmd_recall(args):
    scope = clean_text(args.scope)
    if not scope:
        raise SkillError("--scope is required")
    query = (args.query or "").strip()
    mode = args.mode
    if mode == "as_of" and not args.as_of:
        raise SkillError("--mode as_of requires --as-of YYYY-MM-DD")
    if mode == "changed" and not args.since:
        raise SkillError("--mode changed requires --since YYYY-MM-DD")
    at = norm_date(args.as_of, "as_of") or today()
    since = norm_date(args.since, "since") if args.since else None
    kinds = None
    if args.kind:
        kinds = {k.strip() for k in args.kind.split(",") if k.strip()}
        bad = kinds - ALL_KINDS
        if bad:
            raise SkillError(f"unsupported kind filter: {sorted(bad)}")
    limit = max(1, int(args.limit))
    exclude_disputed = bool(getattr(args, "exclude_disputed", False))

    store = resolve_store(args)
    conn = connect(store)

    notes = []
    hybrid_requested = bool(getattr(args, "hybrid", False))
    hybrid_active = False
    query_vec = None
    embed_model = None
    emb_map = {}
    if hybrid_requested and query:
        import embeddings

        embed_model = getattr(args, "embed_model", None) or embeddings.get_model()
        embed_url = getattr(args, "embed_url", None) or embeddings.get_base_url()
        try:
            query_vec = embeddings.embed_texts([query], model=embed_model, base_url=embed_url)[0]
            hybrid_active = True
            for row in conn.execute(
                "SELECT object_id, vector FROM embeddings WHERE model=?", (embed_model,)
            ).fetchall():
                emb_map[row["object_id"]] = embeddings.unpack_vector(row["vector"])
            if not emb_map:
                notes.append("no stored embeddings for this model; run `memory.py embed --scope ...` first")
                hybrid_active = False
        except Exception as exc:  # noqa: BLE001
            notes.append(f"hybrid embedding unavailable, fallback to lexical: {exc}")
            hybrid_active = False

    if mode == "changed":
        fact_rows = conn.execute(
            "SELECT * FROM facts WHERE scope=? AND status NOT IN ('forgotten') "
            "AND valid_from <= ? "
            "AND ((valid_from > ?) OR (valid_to IS NOT NULL AND valid_to > ? AND valid_to <= ?))",
            (scope, at, since, since, at),
        ).fetchall()
    else:
        fact_rows = conn.execute(
            "SELECT * FROM facts WHERE scope=? AND status IN ('active', 'superseded') "
            "AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)",
            (scope, at, at),
        ).fetchall()

    entity_keys = match_entity_keys(conn, scope, query)
    fts_facts = fts_query_ids(conn, "facts_fts", "fact_id", query)
    fts_obs = fts_query_ids(conn, "observations_fts", "obs_id", query)

    def semantic_of(object_id):
        if not hybrid_active:
            return 0.0, 0.0
        vec = emb_map.get(object_id)
        if vec is None:
            return 0.0, 0.0
        raw = embeddings.cosine(query_vec, vec)
        mapped = max(0.0, min(1.0, (raw - 0.25) / 0.55))
        return raw, mapped

    items = []
    fact_meta = {}
    for row in fact_rows:
        if kinds is not None and row["kind"] not in kinds:
            continue
        verification_status = row["verification_status"] or "unverified"
        if exclude_disputed and verification_status == "disputed":
            continue
        lex = lexical_score(query, [row["text"], row["subject"], row["relation"], row["object"]])
        entity = 1.0 if (row["subject_key"] and row["subject_key"] in entity_keys) else 0.0
        if query and row["id"] in fts_facts:
            lex = min(1.0, lex + 0.15) if lex > 0.0 else 0.30
        sem_raw, sem = semantic_of(row["id"])
        if query and lex == 0.0 and entity == 0.0 and not (hybrid_active and sem_raw >= 0.35):
            continue
        rec = recency_score(row["valid_from"] or row["recorded_at"], at)
        conf = (float(row["confidence"]) + float(row["importance"])) / 2.0
        kind_bonus = 1.0 if row["kind"] in ("preference", "decision") else 0.8
        if hybrid_active and query:
            score = 0.30 * lex + 0.30 * sem + 0.15 * entity + 0.08 * rec + 0.12 * conf + 0.05 * kind_bonus
        else:
            score = 0.50 * lex + 0.20 * entity + 0.10 * rec + 0.15 * conf + 0.05 * kind_bonus
        source_trust = float(row["source_trust"] if row["source_trust"] is not None else 0.7)
        score += 0.03 * (source_trust - 0.7)
        if verification_status == "disputed":
            score -= 0.20
        elif verification_status == "verified":
            score += 0.02
        item = serialize_fact(row)
        item["layer"] = "fact"
        item["score"] = round(score, 4)
        if hybrid_active:
            item["semantic_cosine"] = round(sem_raw, 4)
        items.append(item)
        fact_meta[row["id"]] = (
            row["subject_key"],
            row["relation_key"],
            row["subject"],
            row["relation"],
            norm_key(row["object"]),
            bool(row["functional"]),
        )

    want_obs = kinds is None or bool(kinds & OBS_KINDS)
    if want_obs:
        if mode == "changed":
            obs_rows = conn.execute(
                "SELECT * FROM observations WHERE scope=? AND substr(updated_at, 1, 10) > ? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (scope, since, at),
            ).fetchall()
        else:
            obs_rows = conn.execute(
                "SELECT * FROM observations WHERE scope=? AND (expires_at IS NULL OR expires_at > ?)",
                (scope, at),
            ).fetchall()
        obs_kinds = OBS_KINDS if kinds is None else (kinds & OBS_KINDS)
        for row in obs_rows:
            if row["kind"] not in obs_kinds:
                continue
            lex = lexical_score(query, [row["text"], row["topic"]])
            if query and row["id"] in fts_obs:
                lex = min(1.0, lex + 0.15) if lex > 0.0 else 0.30
            sem_raw, sem = semantic_of(row["id"])
            if query and lex == 0.0 and not (hybrid_active and sem_raw >= 0.35):
                continue
            rec = recency_score((row["updated_at"] or "")[:10], at)
            conf = float(row["confidence"])
            evidence = json.loads(row["evidence_ids"] or "[]")
            bonus = 1.0 if row["kind"] == "mental_model" else 0.8
            if hybrid_active and query:
                score = (
                    0.35 * lex
                    + 0.30 * sem
                    + 0.12 * rec
                    + 0.10 * conf
                    + 0.08 * min(len(evidence), 5) / 5.0
                    + 0.05 * bonus
                )
            else:
                score = 0.55 * lex + 0.15 * rec + 0.15 * conf + 0.10 * min(len(evidence), 5) / 5.0 + 0.05 * bonus
            item = serialize_obs(row)
            item["layer"] = "observation"
            item["score"] = round(score, 4)
            if hybrid_active:
                item["semantic_cosine"] = round(sem_raw, 4)
            items.append(item)

    items.sort(key=lambda x: (-x["score"], x.get("updated_at", ""), x["id"]))

    # Find remaining conflicts among facts that are simultaneously valid at `at`.
    groups = {}
    for item in items:
        if item.get("layer") != "fact" or item["id"] not in fact_meta:
            continue
        s_key, r_key, subject, relation, object_key, functional = fact_meta[item["id"]]
        if not s_key or not r_key or not functional:
            continue
        group = groups.setdefault((s_key, r_key), {"subject": subject, "relation": relation, "objects": set(), "fact_ids": []})
        group["objects"].add(object_key)
        group["fact_ids"].append(item["id"])
    conflicts = [
        {"subject": g["subject"], "relation": g["relation"], "fact_ids": g["fact_ids"]}
        for g in groups.values()
        if len(g["objects"]) > 1
    ]

    trimmed = items[:limit]
    conn.close()
    warnings = []
    for item in trimmed:
        if item.get("layer") == "fact" and item.get("verification_status") == "disputed":
            note = item.get("verification_note") or "needs review"
            warnings.append(f"{item['id']} is disputed ({note})")
    emit(
        {
            "ok": True,
            "command": "recall",
            "store": str(store),
            "scope": scope,
            "query": query,
            "mode": mode,
            "as_of": at,
            "since": since,
            "hybrid_requested": hybrid_requested,
            "hybrid_active": hybrid_active,
            "embedding_model": embed_model,
            "notes": notes,
            "warnings": warnings,
            "count": len(trimmed),
            "items": trimmed,
            "conflicts": conflicts,
        }
    )


def make_snippet(content, query, width: int = 240) -> str:
    text = re.sub(r"\s+", " ", content or "").strip()
    if not text:
        return ""
    q = (query or "").strip().casefold()
    if q:
        low = text.casefold()
        positions = []
        for token in [q, *query_tokens(q)]:
            idx = low.find(token)
            if idx >= 0:
                positions.append(idx)
        if positions:
            pos = min(positions)
            start = max(0, pos - 60)
            end = min(len(text), start + width)
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(text) else ""
            return f"{prefix}{text[start:end]}{suffix}"
    return text[:width] + ("…" if len(text) > width else "")


def cmd_search_docs(args):
    store = resolve_store(args)
    conn = connect(store)
    query = (args.query or "").strip()
    scope = clean_text(getattr(args, "scope", None))
    doc_type = clean_text(getattr(args, "doc_type", None))
    where, params = [], []
    if scope:
        where.append("scope=?")
        params.append(scope)
    if doc_type:
        where.append("doc_type=?")
        params.append(doc_type)
    sql = "SELECT * FROM documents" + (" WHERE " + " AND ".join(where) if where else "")
    rows = conn.execute(sql, tuple(params)).fetchall()
    fts_docs = fts_query_ids(conn, "documents_fts", "doc_id", query)

    notes = []
    hybrid_requested = bool(getattr(args, "hybrid", False))
    hybrid_active = False
    query_vec = None
    embed_model = None
    emb_map = {}
    if hybrid_requested and query:
        import embeddings

        embed_model = getattr(args, "embed_model", None) or embeddings.get_model()
        embed_url = getattr(args, "embed_url", None) or embeddings.get_base_url()
        try:
            query_vec = embeddings.embed_texts([query], model=embed_model, base_url=embed_url)[0]
            for row in conn.execute(
                "SELECT object_id, vector FROM embeddings WHERE model=? AND object_id LIKE '%#%'",
                (embed_model,),
            ).fetchall():
                emb_map[row["object_id"]] = embeddings.unpack_vector(row["vector"])
            if emb_map:
                hybrid_active = True
            else:
                notes.append("no stored document embeddings; run `memory.py embed --scope ...` first")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"hybrid embedding unavailable, fallback to lexical: {exc}")

    items = []
    for row in rows:
        chunks = chunk_markdown(row["content"])
        if not chunks:
            continue
        rec = recency_score((row["updated_at"] or "")[:10], today())
        verification_bonus = 1.0 if row["verification_status"] == "verified" else 0.7
        best = None
        for i, chunk in enumerate(chunks):
            chunk_id = f"{row['id']}#{i}"
            lex = lexical_score(query, [row["title"], chunk["heading"], chunk["text"]])
            if query and row["id"] in fts_docs:
                lex = min(1.0, lex + 0.15) if lex > 0.0 else 0.30
            sem_raw = 0.0
            sem = 0.0
            if hybrid_active and query:
                vec = emb_map.get(chunk_id)
                if vec is not None:
                    sem_raw = embeddings.cosine(query_vec, vec)
                    sem = max(0.0, min(1.0, (sem_raw - 0.25) / 0.55))
            if query and lex == 0.0 and not (hybrid_active and sem_raw >= 0.35):
                continue
            if hybrid_active and query:
                score = 0.50 * lex + 0.35 * sem + 0.075 * rec + 0.075 * verification_bonus
            else:
                score = 0.75 * lex + 0.15 * rec + 0.10 * verification_bonus
            candidate = {
                "id": row["id"],
                "layer": "document",
                "scope": row["scope"],
                "change_id": row["change_id"],
                "doc_type": row["doc_type"],
                "title": row["title"],
                "path": row["path"],
                "summary": row["summary"],
                "verification_status": row["verification_status"],
                "updated_at": row["updated_at"],
                "heading": chunk["heading"],
                "snippet": make_snippet(chunk["text"], query) or chunk["text"][:240],
                "score": round(score, 4),
            }
            if hybrid_active:
                candidate["semantic_cosine"] = round(sem_raw, 4)
            if best is None or candidate["score"] > best["score"]:
                best = candidate
        if best is not None:
            items.append(best)
    items.sort(key=lambda x: (-x["score"], x.get("updated_at", ""), x["id"]))
    trimmed = items[: max(1, int(args.limit))]
    conn.close()
    emit(
        {
            "ok": True,
            "command": "search-docs",
            "store": str(store),
            "scope": scope,
            "query": query,
            "doc_type": doc_type,
            "hybrid_requested": hybrid_requested,
            "hybrid_active": hybrid_active,
            "embedding_model": embed_model,
            "notes": notes,
            "count": len(trimmed),
            "items": trimmed,
        }
    )


def cmd_openspec_bundle(args):
    import openspec_ingest

    change_dir = Path(args.change_dir).expanduser().resolve()
    bundle = openspec_ingest.build_bundle(change_dir)
    emit({"ok": True, "command": "openspec-bundle", **bundle})


def cmd_sync_openspec(args):
    import openspec_ingest

    store = resolve_store(args)
    scope = clean_text(args.scope)
    if not scope:
        raise SkillError("--scope is required")
    openspec_dir = Path(args.openspec_dir).expanduser().resolve()
    dirs = openspec_ingest.discover_change_dirs(openspec_dir, include_active=bool(args.include_active))
    results = []
    for change_dir in dirs:
        results.append(
            openspec_ingest.ingest(
                store=store,
                scope=scope,
                change_dir=change_dir,
                effective_date=None,
            )
        )
    emit(
        {
            "ok": True,
            "command": "sync-openspec",
            "store": str(store),
            "scope": scope,
            "openspec_dir": str(openspec_dir),
            "include_active": bool(args.include_active),
            "count": len(results),
            "changes": results,
        }
    )


def cmd_ingest_openspec(args):
    import openspec_ingest

    store = resolve_store(args)
    scope = clean_text(args.scope)
    if not scope:
        raise SkillError("--scope is required")
    change_dir = Path(args.change_dir).expanduser().resolve()
    result = openspec_ingest.ingest(
        store=store,
        scope=scope,
        change_dir=change_dir,
        effective_date=args.effective_date,
    )
    emit(result)


def cmd_evidence(args):
    store = resolve_store(args)
    conn = connect(store)
    fact_id = args.fact_id.strip()
    if fact_id.startswith("O-"):
        row = conn.execute("SELECT * FROM observations WHERE id=?", (fact_id,)).fetchone()
        if row is None:
            raise SkillError(f"observation not found: {fact_id}")
        obs = serialize_obs(row)
        evidence = []
        for fid in obs["evidence_ids"]:
            f = conn.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
            if f:
                evidence.append(serialize_fact(f))
        conn.close()
        emit({"ok": True, "command": "evidence", "observation": obs, "evidence": evidence})
        return
    row = conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone()
    if row is None:
        raise SkillError(f"fact not found: {fact_id}")
    fact = serialize_fact(row)
    episode = None
    if row["episode_id"]:
        ep = conn.execute("SELECT * FROM episodes WHERE id=?", (row["episode_id"],)).fetchone()
        if ep:
            episode = dict(ep)
    related_obs = []
    for obs in conn.execute("SELECT * FROM observations WHERE scope=?", (row["scope"],)).fetchall():
        o = serialize_obs(obs)
        if fact_id in o["evidence_ids"]:
            related_obs.append(o)
    conn.close()
    emit(
        {
            "ok": True,
            "command": "evidence",
            "fact": fact,
            "episode": episode,
            "observations": related_obs,
        }
    )


def cmd_forget(args):
    store = resolve_store(args)
    conn = connect(store)
    now = now_iso()
    forgotten, missing = [], []
    for fact_id in args.ids:
        row = conn.execute("SELECT id, scope FROM facts WHERE id=?", (fact_id,)).fetchone()
        if row is None:
            missing.append(fact_id)
            continue
        conn.execute(
            "UPDATE facts SET status='forgotten', updated_at=? WHERE id=?", (now, fact_id)
        )
        forgotten.append(fact_id)
    conn.commit()
    conn.close()
    append_event(store, "forget", {"ids": forgotten, "missing": missing})
    emit({"ok": True, "command": "forget", "forgotten": forgotten, "missing": missing})


def cmd_correct(args):
    store = resolve_store(args)
    conn = connect(store)
    old = conn.execute("SELECT * FROM facts WHERE id=?", (args.fact_id,)).fetchone()
    if old is None:
        raise SkillError(f"fact not found: {args.fact_id}")
    if old["status"] in ("forgotten", "invalidated"):
        raise SkillError(f"cannot correct fact with status={old['status']}: {args.fact_id}")
    new_from = norm_date(args.valid_from or today(), "valid_from")
    source = clean_text(args.source) or "manual-correction"
    new_object = clean_text(args.object) if args.object is not None else old["object"]
    subject = old["subject"]
    relation = old["relation"]
    new_text = clean_text(args.text)
    if not new_text:
        if subject and relation and new_object:
            new_text = f"{subject} {relation} {new_object}"
        else:
            raise SkillError("--text is required when the old fact has no structured triple")
    new_id = gen_id("F")
    now = now_iso()
    old_valid_to = old["valid_to"]
    if old_valid_to is None or old_valid_to > new_from:
        old_valid_to = new_from
    conn.execute(
        "UPDATE facts SET status='invalidated', valid_to=?, superseded_by=?, updated_at=? WHERE id=?",
        (old_valid_to, new_id, now, old["id"]),
    )
    eid = create_episode(
        conn,
        old["scope"],
        source,
        new_from,
        args.text or f"correction of {old['id']}: {new_text}",
    )
    confidence = clamp01(args.confidence, float(old["confidence"]))
    conn.execute(
        "INSERT INTO facts(id, scope, kind, subject, subject_key, relation, relation_key, object, text, "
        "valid_from, valid_to, recorded_at, source, episode_id, confidence, importance, status, "
        "superseded_by, functional, created_at, updated_at, verification_status, verified_at, "
        "verification_note, source_trust) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            new_id,
            old["scope"],
            old["kind"],
            subject,
            old["subject_key"],
            relation,
            old["relation_key"],
            new_object,
            new_text,
            new_from,
            None,
            now,
            source,
            eid,
            confidence,
            float(old["importance"]),
            "active",
            None,
            old["functional"],
            now,
            now,
            "unverified",
            None,
            f"corrected from {old['id']}",
            float(old["source_trust"] if old["source_trust"] is not None else 0.7),
        ),
    )
    add_fact_fts(conn, new_id, new_text, subject, relation, new_object)
    conn.commit()
    conn.close()
    append_event(store, "correct", {"old_id": old["id"], "new_id": new_id, "source": source})
    emit(
        {
            "ok": True,
            "command": "correct",
            "store": str(store),
            "old_id": old["id"],
            "new_id": new_id,
            "valid_from": new_from,
            "episode_id": eid,
        }
    )


def _fact_or_error(conn, fact_id: str):
    row = conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone()
    if row is None:
        raise SkillError(f"fact not found: {fact_id}")
    return row


def cmd_verify(args):
    store = resolve_store(args)
    conn = connect(store)
    row = _fact_or_error(conn, args.fact_id)
    if row["status"] in ("forgotten", "invalidated"):
        raise SkillError(f"cannot verify fact with status={row['status']}: {args.fact_id}")
    now = now_iso()
    old_trust = float(row["source_trust"] if row["source_trust"] is not None else 0.7)
    trust = clamp01(args.source_trust, old_trust)
    note = clean_text(args.note) if args.note is not None else row["verification_note"]
    conn.execute(
        "UPDATE facts SET verification_status='verified', verified_at=?, verification_note=?, "
        "source_trust=?, updated_at=? WHERE id=?",
        (now, note, trust, now, row["id"]),
    )
    conn.commit()
    updated = _fact_or_error(conn, row["id"])
    conn.close()
    append_event(store, "verify", {"id": row["id"], "scope": row["scope"], "source_trust": trust})
    emit({"ok": True, "command": "verify", "store": str(store), "fact": serialize_fact(updated)})


def cmd_dispute(args):
    store = resolve_store(args)
    conn = connect(store)
    row = _fact_or_error(conn, args.fact_id)
    if row["status"] in ("forgotten", "invalidated"):
        raise SkillError(f"cannot dispute fact with status={row['status']}: {args.fact_id}")
    now = now_iso()
    reason = clean_text(args.reason) or "disputed"
    conn.execute(
        "UPDATE facts SET verification_status='disputed', verified_at=NULL, "
        "verification_note=?, updated_at=? WHERE id=?",
        (reason, now, row["id"]),
    )
    conn.commit()
    updated = _fact_or_error(conn, row["id"])
    conn.close()
    append_event(store, "dispute", {"id": row["id"], "scope": row["scope"], "reason": reason})
    emit({"ok": True, "command": "dispute", "store": str(store), "fact": serialize_fact(updated)})


def _needs_review(row) -> bool:
    status = row["verification_status"] or "unverified"
    confidence = float(row["confidence"])
    trust = float(row["source_trust"] if row["source_trust"] is not None else 0.7)
    if status == "disputed":
        return True
    if status == "unverified" and (confidence < 0.75 or trust < 0.5):
        return True
    return False


def cmd_review(args):
    store = resolve_store(args)
    conn = connect(store)
    scope = clean_text(args.scope)
    sql = "SELECT * FROM facts WHERE status='active'"
    params = []
    if scope:
        sql += " AND scope=?"
        params.append(scope)
    rows = conn.execute(sql, tuple(params)).fetchall()

    def verification_of(row):
        return row["verification_status"] or "unverified"

    if args.status == "disputed":
        selected = [r for r in rows if verification_of(r) == "disputed"]
    elif args.status == "unverified":
        selected = [r for r in rows if verification_of(r) == "unverified"]
    elif args.status == "all":
        selected = list(rows)
    else:
        selected = [r for r in rows if _needs_review(r)]

    selected.sort(
        key=lambda r: (
            0 if verification_of(r) == "disputed" else 1,
            float(r["confidence"]),
            float(r["source_trust"] if r["source_trust"] is not None else 0.7),
            r["id"],
        )
    )

    groups = {}
    for row in rows:
        if not row["subject_key"] or not row["relation_key"] or not row["functional"]:
            continue
        group = groups.setdefault(
            (row["subject_key"], row["relation_key"]),
            {"subject": row["subject"], "relation": row["relation"], "objects": set(), "fact_ids": []},
        )
        group["objects"].add(norm_key(row["object"]))
        group["fact_ids"].append(row["id"])
    conflicts = [
        {"subject": g["subject"], "relation": g["relation"], "fact_ids": g["fact_ids"]}
        for g in groups.values()
        if len(g["objects"]) > 1
    ]

    limit = max(1, int(args.limit))
    items = [serialize_fact(r) for r in selected[:limit]]
    possible = potential_rule_conflicts(
        [r for r in rows if (r["verification_status"] or "unverified") != "disputed"]
    )
    semantic_requested = bool(getattr(args, "semantic", False))
    semantic_note = None
    if semantic_requested:
        import embeddings

        try:
            semantic_items = semantic_rule_conflicts(
                rows,
                model=embeddings.get_model(),
                base_url=embeddings.get_base_url(),
            )
            by_pair = {frozenset(item["fact_ids"]): item for item in possible}
            for item in semantic_items:
                key = frozenset(item["fact_ids"])
                if key in by_pair:
                    existing = by_pair[key]
                    existing["method"] = "lexical+semantic"
                    existing["semantic_condition_cosine"] = item["semantic_condition_cosine"]
                    existing["semantic_action_cosine"] = item["semantic_action_cosine"]
                    existing["semantic_similarity"] = item["semantic_similarity"]
                else:
                    by_pair[key] = item
            possible = list(by_pair.values())
        except Exception as exc:  # noqa: BLE001
            semantic_note = f"semantic conflict check unavailable: {exc}"
    conn.close()
    emit(
        {
            "ok": True,
            "command": "review",
            "store": str(store),
            "scope": scope,
            "filter": args.status,
            "semantic_requested": semantic_requested,
            "semantic_note": semantic_note,
            "count": len(items),
            "items": items,
            "conflicts": conflicts,
            "potential_rule_conflicts": possible,
        }
    )


SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
RELATION_RE = re.compile(r"^[0-9A-Za-z_.:\-\u4e00-\u9fff]+$")
ALLOWED_EXTRACTION_KEYS = {
    "kind", "subject", "relation", "object", "text", "valid_from", "valid_to",
    "confidence", "importance", "source_trust", "functional", "source_ref",
    "aliases", "verification_status",
}


def read_json_arg(value: str, label: str):
    if value == "-":
        raw = sys.stdin.read()
    else:
        path = Path(value).expanduser()
        if not path.is_file():
            raise SkillError(f"{label} file not found: {value}")
        raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SkillError(f"invalid JSON in {label}: {exc}") from exc


def collect_validate_extraction(args):
    import openspec_ingest

    if args.bundle == "-" and args.extraction == "-":
        raise SkillError("--bundle and --extraction cannot both be '-'")
    bundle = read_json_arg(args.bundle, "bundle")
    extraction = read_json_arg(args.extraction, "extraction")
    errors, warnings = [], []

    if not isinstance(bundle, dict) or not isinstance(bundle.get("documents"), list) or not bundle["documents"]:
        raise SkillError("bundle must contain a non-empty documents array")

    anchor_ids = set()
    required = []
    for doc in bundle["documents"]:
        if not isinstance(doc, dict):
            continue
        rel = clean_text(doc.get("rel_path"))
        content = doc.get("content") or ""
        if not rel:
            continue
        anchors = doc.get("anchors")
        if not isinstance(anchors, list) or not anchors:
            anchors = openspec_ingest.extract_anchors(rel, content)
        by_title = {}
        for anchor in anchors:
            if not isinstance(anchor, dict) or not anchor.get("id"):
                continue
            anchor_ids.add(anchor["id"])
            by_title.setdefault(anchor.get("title", ""), anchor["id"])
        doc_type = doc.get("doc_type")
        if doc_type == "spec":
            try:
                _, requirements = openspec_ingest.parse_spec_file(content, Path(rel))
            except Exception:  # noqa: BLE001
                requirements = []
            for req in requirements:
                if req.get("delta") == "REMOVED":
                    continue
                req_anchor = by_title.get(f"Requirement: {req['title']}")
                if req_anchor:
                    required.append(
                        {"anchor": req_anchor, "required_kind": "rule", "reason": "OpenSpec Requirement"}
                    )
                for scenario in req.get("scenarios", []):
                    scen_anchor = by_title.get(f"Scenario: {scenario['name']}")
                    if scen_anchor:
                        required.append(
                            {"anchor": scen_anchor, "required_kind": "test_case", "reason": "OpenSpec Scenario"}
                        )
        elif doc_type == "design":
            for anchor in anchors:
                title = anchor.get("title") or ""
                aid = anchor.get("id")
                if not aid:
                    continue
                if re.match(r"^(Decision|ADR|Architecture Decision)\b", title, re.IGNORECASE) or title.startswith("决策"):
                    required.append({"anchor": aid, "required_kind": "decision", "reason": "design Decision"})
                elif re.match(r"^(Workflow|Flow)\b", title, re.IGNORECASE) or title.startswith("流程"):
                    required.append({"anchor": aid, "required_kind": "workflow", "reason": "design Workflow"})

    if not anchor_ids:
        errors.append({"code": "no_anchors", "message": "bundle has no usable document anchors"})

    if not isinstance(extraction, dict) or not isinstance(extraction.get("facts"), list):
        errors.append(
            {"code": "invalid_extraction_shape", "message": "extraction must be an object with a facts array"}
        )
        facts = []
    else:
        facts = extraction["facts"]
        if not facts:
            errors.append({"code": "empty_extraction", "message": "facts array is empty"})

    covered = set()
    covered_by_kind = set()
    for index, fact in enumerate(facts):
        prefix = f"facts[{index}]"
        if not isinstance(fact, dict):
            errors.append({"code": "invalid_fact", "message": f"{prefix} must be an object"})
            continue
        unknown = sorted(set(fact.keys()) - ALLOWED_EXTRACTION_KEYS)
        if unknown:
            errors.append(
                {"code": "unknown_fields", "message": f"{prefix} has unknown fields: {', '.join(unknown)}"}
            )
        kind = fact.get("kind")
        if kind not in FACT_KINDS:
            errors.append(
                {"code": "invalid_kind", "message": f"{prefix}.kind must be one of {sorted(FACT_KINDS)}"}
            )
        text = fact.get("text")
        if not isinstance(text, str) or not text.strip():
            errors.append({"code": "missing_text", "message": f"{prefix}.text is required"})
            text = ""
        elif len(text) > 2000:
            errors.append({"code": "text_too_long", "message": f"{prefix}.text exceeds 2000 chars"})
        elif SECRET_RE.search(text):
            errors.append({"code": "secret_detected", "message": f"{prefix}.text looks like it contains a secret"})
        for field in ("subject", "object"):
            value = fact.get(field)
            if value is not None and (not isinstance(value, str) or len(value) > 500):
                errors.append(
                    {"code": "invalid_field", "message": f"{prefix}.{field} must be a string <= 500 chars"}
                )
        aliases = fact.get("aliases")
        if aliases is not None and (
            not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases)
        ):
            errors.append({"code": "invalid_aliases", "message": f"{prefix}.aliases must be an array of strings"})
        relation = fact.get("relation")
        if relation is not None:
            if not isinstance(relation, str) or not relation.strip() or len(relation) > 120 or not RELATION_RE.match(relation):
                errors.append(
                    {
                        "code": "invalid_relation",
                        "message": f"{prefix}.relation must match {RELATION_RE.pattern} and be <= 120 chars",
                    }
                )
        valid_from = None
        valid_to = None
        if fact.get("valid_from") in (None, ""):
            errors.append({"code": "missing_valid_from", "message": f"{prefix}.valid_from is required"})
        else:
            try:
                valid_from = norm_date(fact["valid_from"], f"{prefix}.valid_from")
            except SkillError as exc:
                errors.append({"code": "invalid_valid_from", "message": str(exc)})
        if fact.get("valid_to") not in (None, ""):
            try:
                valid_to = norm_date(fact["valid_to"], f"{prefix}.valid_to")
            except SkillError as exc:
                errors.append({"code": "invalid_valid_to", "message": str(exc)})
        if valid_from and valid_to and valid_to <= valid_from:
            errors.append(
                {"code": "invalid_validity", "message": f"{prefix}.valid_to must be after valid_from"}
            )
        for field in ("confidence", "importance", "source_trust"):
            if field in fact and fact[field] is not None:
                value = fact[field]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0.0 <= float(value) <= 1.0):
                    errors.append(
                        {"code": "invalid_number", "message": f"{prefix}.{field} must be a number in [0, 1]"}
                    )
        if "functional" in fact and not isinstance(fact["functional"], bool):
            errors.append({"code": "invalid_functional", "message": f"{prefix}.functional must be a boolean"})
        if "verification_status" in fact and fact.get("verification_status") not in (None, "unverified"):
            errors.append(
                {
                    "code": "self_claimed_verification",
                    "message": f"{prefix}.verification_status must be omitted or 'unverified'; use `verify` after review",
                }
            )
        source_ref = fact.get("source_ref")
        if not isinstance(source_ref, str) or not source_ref.strip():
            errors.append({"code": "missing_source_ref", "message": f"{prefix}.source_ref is required"})
        elif source_ref not in anchor_ids:
            errors.append(
                {
                    "code": "unknown_source_ref",
                    "message": f"{prefix}.source_ref is not a bundle anchor: {source_ref}",
                }
            )
        else:
            covered.add(source_ref)
            if kind in FACT_KINDS:
                covered_by_kind.add((source_ref, kind))

    missing = []
    if not args.no_coverage:
        for target in required:
            if (target["anchor"], target["required_kind"]) not in covered_by_kind:
                missing.append(target)
        required_count = len(required)
        covered_required = sum(
            1 for target in required if (target["anchor"], target["required_kind"]) in covered_by_kind
        )
        coverage_ratio = round(covered_required / required_count, 4) if required_count else 1.0
    else:
        required_count = 0
        covered_required = 0
        coverage_ratio = 1.0

    ok = not errors and not missing
    result = {
        "ok": ok,
        "command": "validate-extraction",
        "change_id": bundle.get("change_id"),
        "facts_count": len(facts),
        "anchors_total": len(anchor_ids),
        "anchors_covered": len(covered),
        "coverage_required": not args.no_coverage,
        "required_count": required_count,
        "covered_required": covered_required,
        "coverage_ratio": coverage_ratio,
        "missing": missing,
        "errors": errors,
        "warnings": warnings,
    }
    return result


def cmd_validate_extraction(args):
    result = collect_validate_extraction(args)
    emit(result)
    if not result["ok"]:
        raise SystemExit(2)


CITATION_RE = re.compile(r"\b((?:F|O|D)-[0-9a-f]{12})\b")
DISPUTE_MARKERS = ("有争议", "待确认", "待核实", "未确认", "不确定", "disputed", "needs review")
CONFLICT_MARKERS = ("冲突", "不一致", "待确认", "conflict")


def cmd_check_answer(args):
    store = resolve_store(args)
    conn = connect(store)
    scope = clean_text(getattr(args, "scope", None))
    if args.text is not None:
        text = args.text
    else:
        path = Path(args.file).expanduser()
        if not path.is_file():
            raise SkillError(f"answer file not found: {args.file}")
        text = path.read_text(encoding="utf-8")

    errors, warnings, citations = [], [], []
    evidence_by_id = {}
    citation_ids = sorted(set(CITATION_RE.findall(text or "")))
    disputed_ids = []
    for cid in citation_ids:
        if cid.startswith("F-"):
            row = conn.execute("SELECT * FROM facts WHERE id=?", (cid,)).fetchone()
            if row is None:
                errors.append({"code": "unknown_citation", "id": cid})
                continue
            item = {
                "id": cid,
                "type": "fact",
                "scope": row["scope"],
                "status": row["status"],
                "verification_status": row["verification_status"] or "unverified",
                "text": row["text"],
            }
            citations.append(item)
            evidence_by_id[cid] = [row["text"]]
            if scope and row["scope"] != scope:
                warnings.append({"code": "out_of_scope_citation", "id": cid, "scope": row["scope"]})
            if row["status"] in ("forgotten", "invalidated"):
                errors.append({"code": "inactive_citation", "id": cid, "status": row["status"]})
            elif row["status"] == "superseded":
                warnings.append({"code": "cites_superseded_fact", "id": cid})
            if (row["verification_status"] or "unverified") == "disputed":
                disputed_ids.append(cid)
        elif cid.startswith("O-"):
            row = conn.execute("SELECT * FROM observations WHERE id=?", (cid,)).fetchone()
            if row is None:
                errors.append({"code": "unknown_citation", "id": cid})
                continue
            citations.append(
                {
                    "id": cid,
                    "type": "observation",
                    "scope": row["scope"],
                    "status": "expired" if (row["expires_at"] and row["expires_at"] <= today()) else "active",
                    "verification_status": "unverified",
                    "text": row["text"],
                }
            )
            evidence_by_id[cid] = [row["text"]]
            if scope and row["scope"] != scope:
                warnings.append({"code": "out_of_scope_citation", "id": cid, "scope": row["scope"]})
            if row["expires_at"] and row["expires_at"] <= today():
                warnings.append({"code": "cites_expired_observation", "id": cid, "expires_at": row["expires_at"]})
        else:  # D-
            row = conn.execute("SELECT * FROM documents WHERE id=?", (cid,)).fetchone()
            if row is None:
                errors.append({"code": "unknown_citation", "id": cid})
                continue
            citations.append(
                {
                    "id": cid,
                    "type": "document",
                    "scope": row["scope"],
                    "status": "active",
                    "verification_status": row["verification_status"] or "unverified",
                    "title": row["title"],
                    "doc_type": row["doc_type"],
                }
            )
            chunks = chunk_markdown(row["content"])
            evidence_by_id[cid] = [
                f"{row['title']}\n{chunk['heading']}\n{chunk['text']}" for chunk in chunks[:30]
            ] or [row["title"]]
            if scope and row["scope"] != scope:
                warnings.append({"code": "out_of_scope_citation", "id": cid, "scope": row["scope"]})

    lowered = (text or "").casefold()
    has_dispute_marker = any(marker.casefold() in lowered for marker in DISPUTE_MARKERS)
    if disputed_ids and not has_dispute_marker:
        for cid in disputed_ids:
            errors.append(
                {
                    "code": "disputed_citation_without_warning",
                    "id": cid,
                    "message": "answer cites a disputed fact without a dispute/needs-review marker",
                }
            )
    if not citation_ids:
        warnings.append({"code": "no_citations", "message": "answer contains no fact/observation/document citations"})

    semantic_requested = bool(getattr(args, "semantic", False))
    semantic_note = None
    if semantic_requested and citations:
        import embeddings

        try:
            sentences = [s.strip() for s in re.split(r"[。！？!?;\n]+", text or "") if s.strip()]
            texts_to_embed = []
            citation_targets = {}
            for item in citations:
                cid = item["id"]
                claim_sentences = [s for s in sentences if cid in s]
                claim = " ".join(claim_sentences) if claim_sentences else (text or "")
                claim = re.sub(CITATION_RE, "", claim).strip() or item.get("text") or item.get("title") or ""
                claim_index = len(texts_to_embed)
                texts_to_embed.append(claim)
                evidence_indices = []
                for evidence in evidence_by_id.get(cid, []):
                    evidence_indices.append(len(texts_to_embed))
                    texts_to_embed.append(evidence)
                citation_targets[cid] = (claim_index, evidence_indices)
            vectors = embeddings.embed_texts(
                texts_to_embed,
                model=embeddings.get_model(),
                base_url=embeddings.get_base_url(),
            )
            for item in citations:
                claim_index, evidence_indices = citation_targets[item["id"]]
                if not evidence_indices:
                    continue
                best = max(
                    embeddings.cosine(vectors[claim_index], vectors[index])
                    for index in evidence_indices
                )
                item["support_cosine"] = round(best, 4)
                if best < SUPPORT_LOW_THRESHOLD:
                    errors.append(
                        {
                            "code": "citation_low_support",
                            "id": item["id"],
                            "support_cosine": round(best, 4),
                            "message": "cited evidence is semantically unrelated to the answer sentence",
                        }
                    )
                elif best < SUPPORT_WEAK_THRESHOLD:
                    warnings.append(
                        {
                            "code": "citation_weak_support",
                            "id": item["id"],
                            "support_cosine": round(best, 4),
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            semantic_note = f"semantic support check unavailable: {exc}"
            warnings.append({"code": "semantic_support_unavailable", "message": semantic_note})

    if scope:
        rows = conn.execute("SELECT * FROM facts WHERE scope=? AND status='active'", (scope,)).fetchall()
        groups = {}
        for row in rows:
            if not row["subject_key"] or not row["relation_key"] or not row["functional"]:
                continue
            key = (row["subject_key"], row["relation_key"])
            group = groups.setdefault(key, {"objects": set(), "fact_ids": []})
            group["objects"].add(norm_key(row["object"]))
            group["fact_ids"].append(row["id"])
        conflict_groups = [g for g in groups.values() if len(g["objects"]) > 1]
        if conflict_groups and not any(marker.casefold() in lowered for marker in CONFLICT_MARKERS):
            warnings.append(
                {
                    "code": "unresolved_conflict_in_scope",
                    "message": "scope has active conflicts but answer does not mention a conflict",
                    "fact_ids": [fid for g in conflict_groups for fid in g["fact_ids"]],
                }
            )

    conn.close()
    ok = not errors
    result = {
        "ok": ok,
        "command": "check-answer",
        "store": str(store),
        "scope": scope,
        "citation_count": len(citations),
        "citations": citations,
        "semantic_requested": semantic_requested,
        "semantic_note": semantic_note,
        "support_thresholds": {
            "low": SUPPORT_LOW_THRESHOLD,
            "weak": SUPPORT_WEAK_THRESHOLD,
        },
        "disputed_citation_ids": disputed_ids,
        "errors": errors,
        "warnings": warnings,
    }
    emit(result)
    if not ok:
        raise SystemExit(2)


def collect_check(store: Path, scope=None):
    db_file = store / "memory.sqlite3"
    if not db_file.exists():
        raise SkillError(f"memory store is not initialized: {db_file}")
    conn = connect(store)
    errors, warnings = [], []

    def issue(bucket, code, message, **extra):
        item = {"code": code, "message": message}
        item.update(extra)
        bucket.append(item)

    integrity_rows = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
    if integrity_rows != ["ok"]:
        issue(errors, "sqlite_integrity", "SQLite integrity_check failed", details=integrity_rows[:10])
    fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_rows:
        issue(
            errors,
            "foreign_key_violation",
            "foreign_key_check reported violations",
            details=[dict(row) for row in fk_rows[:20]],
        )

    scope = clean_text(scope)
    scope_sql = " AND scope=?" if scope else ""
    scope_params = [scope] if scope else []

    dangling_episodes = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM facts WHERE episode_id IS NOT NULL AND episode_id != '' "
            "AND episode_id NOT IN (SELECT id FROM episodes)" + scope_sql,
            tuple(scope_params),
        ).fetchall()
    ]
    if dangling_episodes:
        issue(
            errors,
            "dangling_episode_id",
            f"{len(dangling_episodes)} fact(s) reference a missing episode",
            fact_ids=dangling_episodes[:20],
            count=len(dangling_episodes),
        )

    dangling_superseded = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM facts WHERE superseded_by IS NOT NULL AND superseded_by != '' "
            "AND superseded_by NOT IN (SELECT id FROM facts)" + scope_sql,
            tuple(scope_params),
        ).fetchall()
    ]
    if dangling_superseded:
        issue(
            errors,
            "dangling_superseded_by",
            f"{len(dangling_superseded)} fact(s) reference a missing superseded_by fact",
            fact_ids=dangling_superseded[:20],
            count=len(dangling_superseded),
        )

    obs_sql = "SELECT id, evidence_ids FROM observations" + (" WHERE scope=?" if scope else "")
    dangling_obs_evidence = []
    for row in conn.execute(obs_sql, tuple(scope_params)).fetchall():
        try:
            evidence_ids = json.loads(row["evidence_ids"] or "[]")
        except json.JSONDecodeError:
            issue(errors, "invalid_observation_evidence", "observation evidence_ids is not valid JSON", observation_id=row["id"])
            continue
        missing_ids = [
            eid for eid in evidence_ids
            if not conn.execute("SELECT 1 FROM facts WHERE id=?", (eid,)).fetchone()
        ]
        if missing_ids:
            dangling_obs_evidence.append({"observation_id": row["id"], "missing_fact_ids": missing_ids})
    if dangling_obs_evidence:
        issue(
            errors,
            "dangling_observation_evidence",
            f"{len(dangling_obs_evidence)} observation(s) reference missing facts",
            details=dangling_obs_evidence[:20],
            count=len(dangling_obs_evidence),
        )

    all_fact_ids = {row["id"] for row in conn.execute("SELECT id FROM facts").fetchall()}
    scoped_fact_ids = {
        row["id"]
        for row in conn.execute(
            "SELECT id FROM facts" + (" WHERE scope=?" if scope else ""), tuple(scope_params)
        ).fetchall()
    }
    fts_fact_ids = {row["fact_id"] for row in conn.execute("SELECT fact_id FROM facts_fts").fetchall()}
    missing_fact_fts = sorted(scoped_fact_ids - fts_fact_ids)
    if missing_fact_fts:
        issue(
            errors,
            "missing_fact_fts",
            f"{len(missing_fact_fts)} fact(s) have no FTS row",
            fact_ids=missing_fact_fts[:20],
            count=len(missing_fact_fts),
        )
    if not scope:
        dangling_fact_fts = sorted(fts_fact_ids - all_fact_ids)
        if dangling_fact_fts:
            issue(
                errors,
                "dangling_fact_fts",
                f"{len(dangling_fact_fts)} FTS row(s) reference missing facts",
                fact_ids=dangling_fact_fts[:20],
                count=len(dangling_fact_fts),
            )

    all_doc_ids = {row["id"] for row in conn.execute("SELECT id FROM documents").fetchall()}
    scoped_doc_ids = {
        row["id"]
        for row in conn.execute(
            "SELECT id FROM documents" + (" WHERE scope=?" if scope else ""), tuple(scope_params)
        ).fetchall()
    }
    fts_doc_ids = {row["doc_id"] for row in conn.execute("SELECT doc_id FROM documents_fts").fetchall()}
    missing_doc_fts = sorted(scoped_doc_ids - fts_doc_ids)
    if missing_doc_fts:
        issue(
            errors,
            "missing_document_fts",
            f"{len(missing_doc_fts)} document(s) have no FTS row",
            document_ids=missing_doc_fts[:20],
            count=len(missing_doc_fts),
        )
    if not scope:
        dangling_doc_fts = sorted(fts_doc_ids - all_doc_ids)
        if dangling_doc_fts:
            issue(
                errors,
                "dangling_document_fts",
                f"{len(dangling_doc_fts)} FTS row(s) reference missing documents",
                document_ids=dangling_doc_fts[:20],
                count=len(dangling_doc_fts),
            )

    conflict_rows = conn.execute(
        "SELECT * FROM facts WHERE status='active' AND functional=1 "
        "AND subject_key IS NOT NULL AND relation_key IS NOT NULL" + scope_sql,
        tuple(scope_params),
    ).fetchall()
    groups = {}
    for row in conflict_rows:
        key = (row["scope"], row["subject_key"], row["relation_key"])
        group = groups.setdefault(
            key,
            {
                "scope": row["scope"],
                "subject": row["subject"],
                "relation": row["relation"],
                "objects": set(),
                "fact_ids": [],
            },
        )
        group["objects"].add(norm_key(row["object"]))
        group["fact_ids"].append(row["id"])
    active_conflicts = [
        {
            "scope": group["scope"],
            "subject": group["subject"],
            "relation": group["relation"],
            "fact_ids": group["fact_ids"],
        }
        for group in groups.values()
        if len(group["objects"]) > 1
    ]
    if active_conflicts:
        issue(
            errors,
            "active_conflict",
            f"{len(active_conflicts)} active functional conflict(s)",
            conflicts=active_conflicts[:20],
            count=len(active_conflicts),
        )

    bad_verified = [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM facts WHERE verification_status='verified' "
            "AND (verified_at IS NULL OR verified_at='')" + scope_sql,
            tuple(scope_params),
        ).fetchall()
    ]
    if bad_verified:
        issue(
            errors,
            "verified_without_timestamp",
            f"{len(bad_verified)} verified fact(s) missing verified_at",
            fact_ids=bad_verified[:20],
            count=len(bad_verified),
        )

    orphan_docs_sql = (
        "SELECT d.id FROM documents d LEFT JOIN changes c "
        "ON c.scope=d.scope AND c.change_id=d.change_id "
        "WHERE d.change_id IS NOT NULL AND d.change_id != '' AND c.id IS NULL"
    )
    if scope:
        orphan_docs_sql += " AND d.scope=?"
    orphan_docs = [row["id"] for row in conn.execute(orphan_docs_sql, tuple(scope_params)).fetchall()]
    if orphan_docs:
        issue(
            errors,
            "orphan_document",
            f"{len(orphan_docs)} document(s) reference a missing change",
            document_ids=orphan_docs[:20],
            count=len(orphan_docs),
        )

    all_obs_ids = {row["id"] for row in conn.execute("SELECT id FROM observations").fetchall()}
    dangling_embeddings = []
    for row in conn.execute("SELECT object_id, object_type, model FROM embeddings").fetchall():
        object_id = row["object_id"]
        object_type = row["object_type"]
        exists = True
        if object_type == "fact":
            exists = object_id in all_fact_ids
        elif object_type == "observation":
            exists = object_id in all_obs_ids
        elif object_type == "document_chunk":
            exists = object_id.split("#", 1)[0] in all_doc_ids
        else:
            warnings.append(
                {"code": "unknown_embedding_type", "message": f"unknown embedding object_type={object_type}", "object_id": object_id}
            )
            continue
        if not exists:
            dangling_embeddings.append(
                {"object_id": object_id, "object_type": object_type, "model": row["model"]}
            )
    if dangling_embeddings:
        issue(
            errors,
            "dangling_embedding",
            f"{len(dangling_embeddings)} embedding(s) reference missing objects",
            details=dangling_embeddings[:20],
            count=len(dangling_embeddings),
        )

    events_file = store / "events.jsonl"
    if events_file.exists():
        bad_lines = []
        for lineno, line in enumerate(events_file.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                json.loads(line)
            except json.JSONDecodeError:
                bad_lines.append(lineno)
        if bad_lines:
            issue(errors, "invalid_event_log", "events.jsonl has invalid JSON lines", lines=bad_lines[:20])
    else:
        warnings.append({"code": "missing_event_log", "message": "events.jsonl is missing"})

    rule_rows = conn.execute(
        "SELECT * FROM facts WHERE status='active' AND kind='rule' AND verification_status != 'disputed'"
        + scope_sql,
        tuple(scope_params),
    ).fetchall()
    possible = potential_rule_conflicts(rule_rows)
    if possible:
        warnings.append(
            {
                "code": "potential_rule_conflict",
                "message": f"{len(possible)} potential rule conflict(s) need review",
                "conflicts": possible[:20],
                "count": len(possible),
            }
        )

    counts = {}
    for table in ("facts", "observations", "documents", "changes", "embeddings", "episodes", "entities"):
        counts[table] = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    conn.close()
    ok = not errors
    result = {
        "ok": ok,
        "command": "check",
        "store": str(store),
        "db": str(db_file),
        "scope": scope,
        "counts": counts,
        "errors": errors,
        "warnings": warnings,
    }
    return result


def cmd_check(args):
    store = resolve_store(args)
    result = collect_check(store, clean_text(getattr(args, "scope", None)))
    emit(result)
    if not result["ok"]:
        raise SystemExit(2)


def _run_self_json(store: Path, *args):
    command = [sys.executable, str(Path(__file__).resolve()), "--store", str(store), *args]
    proc = subprocess.run(
        command,
        text=True,
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    data = None
    if proc.stdout.strip():
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            data = None
    return proc, data


def cmd_gate(args):
    store = resolve_store(args)
    scope = clean_text(args.scope)
    if not scope:
        raise SkillError("--scope is required")
    checks = []

    db_result = collect_check(store, scope)
    checks.append(
        {
            "name": "db_check",
            "ok": db_result["ok"],
            "errors": db_result["errors"],
            "warnings": db_result["warnings"],
            "counts": db_result["counts"],
        }
    )

    if bool(args.bundle) != bool(args.extraction):
        raise SkillError("--bundle and --extraction must be provided together")
    if args.bundle and args.extraction:
        validation = collect_validate_extraction(
            argparse.Namespace(bundle=args.bundle, extraction=args.extraction, no_coverage=False)
        )
        checks.append(
            {
                "name": "extraction_validation",
                "ok": validation["ok"],
                "coverage_ratio": validation["coverage_ratio"],
                "missing": validation["missing"],
                "errors": validation["errors"],
            }
        )

    review_args = ["review", "--scope", scope]
    if args.semantic:
        review_args.append("--semantic")
    proc, review = _run_self_json(store, *review_args)
    if review is None:
        checks.append(
            {
                "name": "conflict_review",
                "ok": False,
                "errors": [
                    {
                        "code": "review_failed",
                        "message": proc.stderr.strip() or proc.stdout.strip() or "review returned no JSON",
                    }
                ],
            }
        )
    else:
        errors = []
        ok = True
        if args.semantic and review.get("semantic_note"):
            ok = False
            errors.append({"code": "semantic_unavailable", "message": review["semantic_note"]})
        checks.append(
            {
                "name": "conflict_review",
                "ok": ok,
                "semantic_requested": bool(args.semantic),
                "semantic_note": review.get("semantic_note"),
                "conflicts": review.get("conflicts", []),
                "potential_rule_conflicts": review.get("potential_rule_conflicts", []),
                "errors": errors,
            }
        )

    if args.answer_text is not None or args.answer_file is not None:
        answer_args = ["check-answer", "--scope", scope]
        if args.semantic:
            answer_args.append("--semantic")
        if args.answer_text is not None:
            answer_args += ["--text", args.answer_text]
        else:
            answer_args += ["--file", args.answer_file]
        proc, answer = _run_self_json(store, *answer_args)
        if answer is None:
            checks.append(
                {
                    "name": "answer_check",
                    "ok": False,
                    "errors": [
                        {
                            "code": "check_answer_failed",
                            "message": proc.stderr.strip() or proc.stdout.strip() or "check-answer returned no JSON",
                        }
                    ],
                }
            )
        else:
            checks.append(
                {
                    "name": "answer_check",
                    "ok": answer["ok"],
                    "errors": answer["errors"],
                    "warnings": answer["warnings"],
                    "citation_count": answer.get("citation_count"),
                    "disputed_citation_ids": answer.get("disputed_citation_ids", []),
                }
            )
    else:
        checks.append(
            {
                "name": "answer_check",
                "ok": True,
                "skipped": True,
                "note": "no --answer-text/--answer-file provided",
            }
        )

    ok = all(check["ok"] for check in checks)
    result = {
        "ok": ok,
        "command": "gate",
        "store": str(store),
        "scope": scope,
        "checks": checks,
    }
    emit(result)
    if not ok:
        raise SystemExit(2)


def cmd_reflect(args):
    scope = clean_text(args.scope)
    if not scope:
        raise SkillError("--scope is required")
    store = resolve_store(args)
    conn = connect(store)
    at = norm_date(args.as_of, "as_of") or today()

    if args.text:
        kind = args.kind or "observation"
        if kind not in OBS_KINDS:
            raise SkillError("--kind for reflect must be observation or mental_model")
        evidence_ids = []
        if args.evidence:
            evidence_ids = [x.strip() for x in args.evidence.split(",") if x.strip()]
        topic = clean_text(args.topic)
        confidence = clamp01(args.confidence, 0.75)
        expires_at = norm_date(args.expires_at, "expires_at") if args.expires_at else None
        oid = gen_id("O")
        now = now_iso()
        conn.execute(
            "INSERT INTO observations(id, scope, kind, topic, text, evidence_ids, confidence, created_at, updated_at, expires_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (oid, scope, kind, topic, args.text.strip(), json.dumps(evidence_ids, ensure_ascii=False), confidence, now, now, expires_at),
        )
        add_obs_fts(conn, oid, args.text.strip(), topic or "")
        conn.commit()
        row = conn.execute("SELECT * FROM observations WHERE id=?", (oid,)).fetchone()
        conn.close()
        append_event(store, "reflect", {"scope": scope, "observation_id": oid, "kind": kind})
        emit({"ok": True, "command": "reflect", "store": str(store), "observation": serialize_obs(row)})
        return

    rows = conn.execute(
        "SELECT * FROM facts WHERE scope=? AND status IN ('active', 'superseded') "
        "AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?) ORDER BY valid_from DESC, updated_at DESC",
        (scope, at, at),
    ).fetchall()
    evidence = []
    topic = clean_text(args.topic) or ""
    for row in rows:
        if (row["verification_status"] or "unverified") == "disputed":
            continue
        if topic and lexical_score(topic, [row["text"], row["subject"], row["relation"], row["object"]]) == 0.0:
            continue
        evidence.append(serialize_fact(row))
        if len(evidence) >= int(args.limit or 20):
            break
    conn.close()
    emit(
        {
            "ok": True,
            "command": "reflect",
            "mode": "evidence_bundle",
            "store": str(store),
            "scope": scope,
            "topic": topic,
            "as_of": at,
            "count": len(evidence),
            "evidence": evidence,
            "hint": "Synthesize an observation from this evidence, then call reflect --text ... --evidence ID1,ID2 to save it.",
        }
    )


def cmd_export(args):
    store = resolve_store(args)
    conn = connect(store)
    where = "WHERE scope=?" if args.scope else ""
    params = (args.scope,) if args.scope else ()
    facts = conn.execute(
        f"SELECT * FROM facts {where} ORDER BY scope, kind, status, valid_from, id", params
    ).fetchall()
    obs = conn.execute(
        f"SELECT * FROM observations {where} ORDER BY scope, kind, updated_at, id", params
    ).fetchall()
    conn.close()

    lines = ["# Local Memory Export", "", f"- Store: `{store}`", f"- Generated: {now_iso()}", "", "## Facts", ""]
    current_scope = None
    for row in facts:
        if row["scope"] != current_scope:
            current_scope = row["scope"]
            lines += [f"### {current_scope}", ""]
        valid = f"{row['valid_from']}..{row['valid_to'] or 'open'}"
        lines.append(
            f"- **[{row['id']}] {row['kind']}** ({valid}, status={row['status']}, "
            f"verification={row['verification_status']}, confidence={row['confidence']:.2f}, "
            f"source={row['source']}): {row['text']}"
        )
    if not facts:
        lines += ["(no facts)", ""]
    if obs:
        lines += ["", "## Observations / Mental Models", ""]
        current_scope = None
        for row in obs:
            if row["scope"] != current_scope:
                current_scope = row["scope"]
                lines += [f"### {current_scope}", ""]
            evidence = ", ".join(json.loads(row["evidence_ids"] or "[]")) or "none"
            lines.append(
                f"- **[{row['id']}] {row['kind']}** (topic={row['topic'] or '-'}, "
                f"updated={row['updated_at']}, evidence={evidence}): {row['text']}"
            )
    markdown = "\n".join(lines) + "\n"
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
        emit({"ok": True, "command": "export", "out": str(out), "facts": len(facts), "observations": len(obs)})
    else:
        print(markdown, end="")


def cmd_stats(args):
    store = resolve_store(args)
    conn = connect(store)
    facts = conn.execute("SELECT kind, status, COUNT(*) AS n FROM facts GROUP BY kind, status").fetchall()
    scopes = conn.execute(
        "SELECT scope, COUNT(*) AS n FROM facts GROUP BY scope ORDER BY scope"
    ).fetchall()
    obs = conn.execute("SELECT kind, COUNT(*) AS n FROM observations GROUP BY kind").fetchall()
    verification = conn.execute(
        "SELECT verification_status, COUNT(*) AS n FROM facts GROUP BY verification_status"
    ).fetchall()
    episode_count = conn.execute("SELECT COUNT(*) AS n FROM episodes").fetchone()["n"]
    entity_count = conn.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"]
    embedding_count = conn.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"]
    embedding_models = conn.execute(
        "SELECT model, COUNT(*) AS n FROM embeddings GROUP BY model ORDER BY model"
    ).fetchall()
    document_count = conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"]
    change_count = conn.execute("SELECT COUNT(*) AS n FROM changes").fetchone()["n"]
    conn.close()
    emit(
        {
            "ok": True,
            "command": "stats",
            "store": str(store),
            "db": str(store / "memory.sqlite3"),
            "facts_by_kind_status": [dict(r) for r in facts],
            "facts_by_scope": [dict(r) for r in scopes],
            "observations_by_kind": [dict(r) for r in obs],
            "facts_by_verification": [dict(r) for r in verification],
            "episodes": episode_count,
            "entities": entity_count,
            "embeddings": embedding_count,
            "embedding_models": [dict(r) for r in embedding_models],
            "documents": document_count,
            "changes": change_count,
        }
    )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="memory.py",
        description="Local-first temporal memory skill CLI (SQLite + JSONL, no MCP/server).",
    )
    parser.add_argument("--store", help="Memory directory (default: $MEMORY_DIR or ./.memory)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="Initialize a local memory store")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("retain", help="Store extracted facts")
    p.add_argument("--scope", required=True)
    p.add_argument("--source")
    p.add_argument("--text", help="Raw text; extract with heuristic (or llm) extractor")
    p.add_argument("--json-file", dest="json_file", help="Structured JSON payload, or '-' for stdin")
    p.add_argument("--extract", choices=["heuristic", "llm"], default="heuristic")
    p.add_argument("--occurred-at", dest="occurred_at")
    p.add_argument("--valid-from", dest="valid_from")
    p.add_argument("--valid-to", dest="valid_to")
    p.add_argument("--confidence", type=float)
    p.add_argument("--source-trust", dest="source_trust", type=float)
    p.add_argument("--kind")
    p.set_defaults(func=cmd_retain)

    p = sub.add_parser("recall", help="Retrieve current or historical memories")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--scope", required=True)
    p.add_argument("--as-of", dest="as_of")
    p.add_argument("--mode", choices=["current", "as_of", "changed"], default="current")
    p.add_argument("--since")
    p.add_argument("--kind")
    p.add_argument("-k", "--limit", type=int, default=8)
    p.add_argument("--hybrid", action="store_true", help="Blend local embeddings; requires `embed` first")
    p.add_argument("--embed-model", dest="embed_model")
    p.add_argument("--embed-url", dest="embed_url")
    p.add_argument("--exclude-disputed", dest="exclude_disputed", action="store_true")
    p.set_defaults(func=cmd_recall)

    p = sub.add_parser("embed", help="Backfill local embeddings for stored facts/observations (Ollama)")
    p.add_argument("--scope")
    p.add_argument("--model")
    p.add_argument("--base-url", dest="base_url")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_embed)

    p = sub.add_parser("search-docs", help="Search ingested long documents (OpenSpec proposal/design/tasks/specs)")
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--scope")
    p.add_argument("--doc-type", dest="doc_type")
    p.add_argument("-k", "--limit", type=int, default=5)
    p.add_argument("--hybrid", action="store_true", help="Blend local document-chunk embeddings")
    p.add_argument("--embed-model", dest="embed_model")
    p.add_argument("--embed-url", dest="embed_url")
    p.set_defaults(func=cmd_search_docs)

    p = sub.add_parser("ingest-openspec", help="Ingest an OpenSpec change directory into local memory")
    p.add_argument("--scope", required=True)
    p.add_argument("--change-dir", dest="change_dir", required=True)
    p.add_argument("--effective-date", dest="effective_date")
    p.set_defaults(func=cmd_ingest_openspec)

    p = sub.add_parser("openspec-bundle", help="Print an OpenSpec change as an Agent extraction bundle")
    p.add_argument("--change-dir", dest="change_dir", required=True)
    p.set_defaults(func=cmd_openspec_bundle)

    p = sub.add_parser("evidence", help="Show provenance for a fact or observation")
    p.add_argument("fact_id")
    p.set_defaults(func=cmd_evidence)

    p = sub.add_parser("forget", help="Mark facts as forgotten so they are not recalled")
    p.add_argument("ids", nargs="+")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("correct", help="Invalidate an old fact and append a corrected fact")
    p.add_argument("fact_id")
    p.add_argument("--text")
    p.add_argument("--object")
    p.add_argument("--source")
    p.add_argument("--valid-from", dest="valid_from")
    p.add_argument("--confidence", type=float)
    p.set_defaults(func=cmd_correct)

    p = sub.add_parser("verify", help="Mark a fact as verified and optionally set source trust")
    p.add_argument("fact_id")
    p.add_argument("--note")
    p.add_argument("--source-trust", dest="source_trust", type=float)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("dispute", help="Mark a fact as disputed (kept for history, down-weighted in recall)")
    p.add_argument("fact_id")
    p.add_argument("--reason")
    p.set_defaults(func=cmd_dispute)

    p = sub.add_parser("review", help="List facts needing review and active conflicts")
    p.add_argument("--scope")
    p.add_argument("--status", choices=["needs-review", "disputed", "unverified", "all"], default="needs-review")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--semantic", action="store_true", help="Also run local bge-m3 condition/action semantic conflict check")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("validate-extraction", help="Gate Agent extraction JSON: schema, anchors, coverage")
    p.add_argument("--bundle", required=True, help="openspec-bundle JSON file or '-'")
    p.add_argument("--extraction", required=True, help="Agent extraction JSON file or '-'")
    p.add_argument("--no-coverage", dest="no_coverage", action="store_true")
    p.set_defaults(func=cmd_validate_extraction)

    p = sub.add_parser("check", help="Health check: integrity, dangling refs, FTS, conflicts, events")
    p.add_argument("--scope")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("check-answer", help="Validate citations and disputed warnings in an Agent answer")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--text")
    group.add_argument("--file")
    p.add_argument("--scope")
    p.add_argument("--semantic", action="store_true", help="Use local bge-m3 to check cited evidence relevance")
    p.set_defaults(func=cmd_check_answer)

    p = sub.add_parser("sync-openspec", help="Ingest archived (and optionally active) OpenSpec changes")
    p.add_argument("--scope", required=True)
    p.add_argument("--openspec-dir", dest="openspec_dir", required=True)
    p.add_argument("--include-active", dest="include_active", action="store_true")
    p.set_defaults(func=cmd_sync_openspec)

    p = sub.add_parser("gate", help="Run all gates in one command (db, extraction, conflicts, answer)")
    p.add_argument("--scope", required=True)
    p.add_argument("--bundle")
    p.add_argument("--extraction")
    p.add_argument("--answer-text", dest="answer_text")
    p.add_argument("--answer-file", dest="answer_file")
    p.add_argument("--semantic", action="store_true")
    p.set_defaults(func=cmd_gate)

    p = sub.add_parser("reflect", help="Get an evidence bundle or save an observation/mental model")
    p.add_argument("--scope", required=True)
    p.add_argument("--topic")
    p.add_argument("--text")
    p.add_argument("--evidence", help="Comma-separated fact IDs used as evidence")
    p.add_argument("--kind", help="observation (default) or mental_model")
    p.add_argument("--confidence", type=float)
    p.add_argument("--expires-at", dest="expires_at")
    p.add_argument("--as-of", dest="as_of")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_reflect)

    p = sub.add_parser("export", help="Export facts and observations as Markdown")
    p.add_argument("--scope")
    p.add_argument("--out")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("stats", help="Show store statistics")
    p.set_defaults(func=cmd_stats)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except SkillError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
