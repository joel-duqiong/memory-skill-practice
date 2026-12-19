#!/usr/bin/env python3
"""Fact extraction helpers for memory-skill.

- heuristic_extract: offline, deterministic, for demos/simple sentences.
- llm_extract: optional OpenAI-compatible chat-completions extractor.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request


CN_PATTERNS = [
    (r"^(?P<s>.+?)(?:现在|目前)?(?:非常)?(?:偏好|喜欢)(?P<o>.+)$", "preference", "prefers"),
    (r"^(?P<s>.+?)(?:决定采用|决定使用|决定)(?P<o>.+)$", "decision", "decided"),
    (r"^(?P<s>.+?)住在(?P<o>.+)$", "fact", "lives_in"),
    (r"^(?P<s>.+?)在(?P<o>.+?)工作$", "fact", "works_at"),
    (r"^(?P<s>.+?)(?:使用|采用)(?P<o>.+)$", "fact", "uses"),
]

EN_PATTERNS = [
    (r"^(?P<s>.+?)\s+(?:prefers|likes)\s+(?P<o>.+)$", "preference", "prefers"),
    (r"^(?P<s>.+?)\s+works at\s+(?P<o>.+)$", "fact", "works_at"),
    (r"^(?P<s>.+?)\s+lives in\s+(?P<o>.+)$", "fact", "lives_in"),
    (r"^(?P<s>.+?)\s+decided to\s+(?P<o>.+)$", "decision", "decided"),
    (r"^(?P<s>.+?)\s+uses\s+(?P<o>.+)$", "fact", "uses"),
]


def _strip_subject(value: str) -> str:
    return value.strip().strip("，,：: .").strip()


def _strip_object(value: str) -> str:
    return value.strip().strip("，,。；;：: .").strip()


def _split_sentences(text: str):
    sentences = []
    for chunk in re.split(r"[。！？!?;；\n]+", text or ""):
        chunk = chunk.strip()
        if not chunk:
            continue
        for part in re.split(r"(?<=[.!?])\s+", chunk):
            part = part.strip().rstrip(".").strip()
            if part:
                sentences.append(part)
    return sentences


def heuristic_extract(text: str):
    sentences = _split_sentences(text)
    facts = []
    for sentence in sentences:
        matched = False
        for pattern, kind, relation in CN_PATTERNS:
            m = re.match(pattern, sentence)
            if not m:
                continue
            subject = _strip_subject(m.group("s"))
            obj = _strip_object(m.group("o"))
            if subject and obj:
                facts.append(
                    {
                        "kind": kind,
                        "subject": subject,
                        "relation": relation,
                        "object": obj,
                        "text": sentence,
                        "confidence": 0.65,
                        "importance": 0.55,
                        "extractor": "heuristic",
                    }
                )
                matched = True
                break
        if matched:
            continue
        for pattern, kind, relation in EN_PATTERNS:
            m = re.match(pattern, sentence, flags=re.IGNORECASE)
            if not m:
                continue
            subject = _strip_subject(m.group("s"))
            obj = _strip_object(m.group("o"))
            if subject and obj:
                facts.append(
                    {
                        "kind": kind,
                        "subject": subject,
                        "relation": relation,
                        "object": obj,
                        "text": sentence,
                        "confidence": 0.65,
                        "importance": 0.55,
                        "extractor": "heuristic",
                    }
                )
                matched = True
                break
        if not matched:
            facts.append(
                {
                    "kind": "fact",
                    "text": sentence,
                    "confidence": 0.55,
                    "importance": 0.45,
                    "extractor": "heuristic",
                }
            )
    return facts


LLM_SYSTEM_PROMPT = """You extract durable, reusable memory facts from a user/agent interaction.
Return JSON only, with this exact shape:
{
  "facts": [
    {
      "kind": "fact | preference | decision | experience",
      "subject": "entity name or null",
      "relation": "short snake_case slot, e.g. prefers_answer_style | works_at | decided",
      "object": "value or null",
      "text": "self-contained sentence",
      "valid_from": "YYYY-MM-DD or null",
      "valid_to": "YYYY-MM-DD or null",
      "confidence": 0.0,
      "importance": 0.0,
      "functional": true
    }
  ]
}
Rules:
- Extract durable facts/preferences/decisions/experiences, not small talk.
- Use the same relation only for the same single-valued slot when functional=true.
- Do not invent dates; use null when unknown.
- Never include passwords, tokens, cookies, or private keys.
- Output JSON only, no markdown fences."""


def _strip_code_fences(content: str) -> str:
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    return content.strip()


def llm_extract(text: str, source: str | None = None):
    base = os.environ.get("MEMORY_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    api_key = os.environ.get("MEMORY_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
    model = os.environ.get("MEMORY_LLM_MODEL", "gpt-4o-mini")
    if not api_key:
        raise RuntimeError("MEMORY_LLM_API_KEY or OPENAI_API_KEY is not set")
    user_content = text if not source else f"source: {source}\n\n{text}"
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }
    request = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(f"LLM extraction request failed: {exc}") from exc
    content = data["choices"][0]["message"]["content"]
    parsed = json.loads(_strip_code_fences(content))
    facts = parsed.get("facts") if isinstance(parsed, dict) else parsed
    if not isinstance(facts, list):
        raise RuntimeError("LLM extraction did not return a facts array")
    return facts


def main(argv=None):
    parser = argparse.ArgumentParser(description="Extract memory facts from text")
    parser.add_argument("--text", required=True)
    parser.add_argument("--mode", choices=["heuristic", "llm"], default="heuristic")
    args = parser.parse_args(argv)
    try:
        facts = llm_extract(args.text) if args.mode == "llm" else heuristic_extract(args.text)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, "facts": facts}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
