#!/usr/bin/env python3
"""Calibrate citation-support thresholds on the real prompt asset corpus.

Reads a local prompt asset corpus (default: ~/prompts/prompts, or
--corpus / MEMORY_CALIBRATION_CORPUS) READ-ONLY and builds proxy-labeled pairs
from real prose:
  positive: a real claim sentence vs the most lexically overlapping chunk from
            the SAME asset (chunk must not contain the sentence);
  negative: the same claim vs the most overlapping chunk from a DIFFERENT
            asset in the same category (hard negative).

Outputs calibration-report.json and calibration-report.md in test-project/.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = PROJECT_DIR.parent / "memory-skill" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import embeddings  # noqa: E402

DEFAULT_CORPUS = Path(
    os.environ.get("MEMORY_CALIBRATION_CORPUS", str(Path.home() / "prompts" / "prompts"))
)
DEFAULT_OUT_JSON = PROJECT_DIR / "calibration-report.json"
DEFAULT_OUT_MD = PROJECT_DIR / "calibration-report.md"


def parse_asset(path: Path):
    text = path.read_text(encoding="utf-8")
    meta = {}
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                if ":" in line and not line.startswith(" "):
                    key, value = line.split(":", 1)
                    meta[key.strip()] = value.strip()
            text = text[end + 5 :]
    title = meta.get("title") or ""
    if not title:
        match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        title = match.group(1).strip() if match else path.stem
    category = f"{meta.get('category', '')}/{meta.get('subcategory', '')}"
    return title, category, text


def clean_text(value: str) -> str:
    value = re.sub(r"```.*?```", " ", value, flags=re.DOTALL)
    value = re.sub(r"^\s*[-*+]\s+", "", value, flags=re.MULTILINE)
    value = re.sub(r"^\s*\|.*\|\s*$", "", value, flags=re.MULTILINE)
    value = value.replace("**", "").replace("`", "").replace("#", " ")
    return re.sub(r"\s+", " ", value).strip()


def tokens(value: str):
    result = set(re.findall(r"[a-zA-Z0-9_]{3,}", value.lower()))
    for seq in re.findall(r"[\u4e00-\u9fff]+", value):
        for i in range(len(seq) - 1):
            result.add(seq[i : i + 2])
    return result


def jaccard(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def load_assets(corpus: Path):
    files = []
    for sub in ("raw", "optimized"):
        root = corpus / sub
        if root.is_dir():
            files.extend(sorted(root.rglob("*.md")))
    assets = []
    for path in files:
        title, category, body = parse_asset(path)
        parts = re.split(r"(?m)^##\s+", body)
        chunks = []
        for index, part in enumerate(parts):
            lines = part.splitlines()
            if not lines:
                continue
            heading = lines[0].strip() if index > 0 else title
            content = clean_text("\n".join(lines[1:]) if index > 0 else part)
            if len(content) >= 50:
                chunks.append({"heading": heading, "text": f"{heading}：{content}"[:700]})
        plain = clean_text(body)
        claims = []
        for sentence in re.split(r"[。！？!?;\n]", plain):
            sentence = sentence.strip()
            if not (18 <= len(sentence) <= 140):
                continue
            if "http" in sentence or sentence.startswith("|"):
                continue
            cjk = len(re.findall(r"[\u4e00-\u9fff]", sentence))
            words = len(re.findall(r"[A-Za-z]+", sentence))
            if cjk >= 6 or words >= 5:
                claims.append(sentence)
        assets.append(
            {
                "path": str(path),
                "title": title,
                "category": category,
                "chunks": chunks,
                "claims": claims,
            }
        )
    return files, assets


def build_pairs(assets, claims_per_asset: int, min_overlap: float):
    pairs = []
    for asset in assets:
        if len(asset["chunks"]) < 2:
            continue
        for claim in asset["claims"][:claims_per_asset]:
            same = [chunk for chunk in asset["chunks"] if claim not in chunk["text"]]
            if not same:
                continue
            overlap, positive = max(
                ((jaccard(claim, chunk["text"]), chunk) for chunk in same),
                key=lambda item: item[0],
            )
            if overlap < min_overlap:
                continue
            pairs.append(
                {
                    "claim": claim,
                    "evidence": positive["text"],
                    "label": 1,
                    "asset": asset["title"],
                    "evidence_asset": asset["title"],
                    "lexical_overlap": round(overlap, 4),
                }
            )
            others = [
                other for other in assets
                if other is not asset and other["category"] == asset["category"] and other["chunks"]
            ]
            if not others:
                others = [other for other in assets if other is not asset and other["chunks"]]
            best = None
            for other in others:
                for chunk in other["chunks"]:
                    score = jaccard(claim, chunk["text"])
                    if best is None or score > best[0]:
                        best = (score, chunk["text"], other["title"])
            if best is not None:
                pairs.append(
                    {
                        "claim": claim,
                        "evidence": best[1],
                        "label": 0,
                        "asset": asset["title"],
                        "evidence_asset": best[2],
                        "lexical_overlap": round(best[0], 4),
                    }
                )
    return pairs


def embed_all(texts, batch_size=16):
    vectors = []
    for index in range(0, len(texts), batch_size):
        vectors.extend(embeddings.embed_texts(texts[index : index + batch_size], model="bge-m3"))
    return vectors


def distribution(values):
    ordered = sorted(values)

    def pct(p):
        if not ordered:
            return None
        return round(ordered[min(len(ordered) - 1, int(p * len(ordered)))], 4)

    return {
        "count": len(ordered),
        "min": round(ordered[0], 4) if ordered else None,
        "p10": pct(0.10),
        "p25": pct(0.25),
        "median": round(statistics.median(ordered), 4) if ordered else None,
        "p75": pct(0.75),
        "p90": pct(0.90),
        "max": round(ordered[-1], 4) if ordered else None,
    }


def choose_thresholds(pos, neg):
    grid = [round(x / 100, 2) for x in range(25, 91)]
    # Low/error threshold: keep false errors on real positives <= 1%, catch maximum negatives.
    feasible_low = [
        low for low in grid
        if sum(1 for score in pos if score < low) / len(pos) <= 0.01
    ]
    low = max(feasible_low) if feasible_low else grid[0]
    # Weak/pass threshold: keep at least 80% of real positives passing, while
    # raising the bar as high as possible to minimize hard negatives silently passing.
    feasible_weak = [
        weak for weak in grid
        if weak > low and sum(1 for score in pos if score >= weak) / len(pos) >= 0.80
    ]
    weak = max(feasible_weak) if feasible_weak else min(grid[-1], low + 0.01)
    tp = sum(1 for score in pos if score >= weak)
    fn = len(pos) - tp
    fp = sum(1 for score in neg if score >= weak)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / len(pos) if pos else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    best = {
        "weak": weak,
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }
    return low, weak, best


def metrics_at(pos, neg, low, weak):
    def rate(values, predicate):
        return round(sum(1 for value in values if predicate(value)) / len(values), 4) if values else 0.0

    return {
        "positive_error_rate": rate(pos, lambda x: x < low),
        "positive_weak_rate": rate(pos, lambda x: low <= x < weak),
        "positive_pass_rate": rate(pos, lambda x: x >= weak),
        "negative_error_rate": rate(neg, lambda x: x < low),
        "negative_weak_rate": rate(neg, lambda x: low <= x < weak),
        "negative_pass_rate": rate(neg, lambda x: x >= weak),
    }


def write_markdown(report, path: Path):
    t = report["thresholds"]
    d = report["distributions"]
    m = report["metrics"]
    lines = [
        "# Real-data Calibration Report (Citation Support Thresholds)",
        "",
        f"- Generated: {report['generated_at']}",
        f"- Corpus (read-only): `{report['corpus']['path']}`",
        f"- Assets: {report['corpus']['assets']}, assets with >=2 chunks: {report['corpus']['assets_with_chunks']}, markdown files: {report['corpus']['files']}",
        f"- Pairs: {report['pairs']['positives']} positives / {report['pairs']['negatives']} hard negatives",
        f"- Method: {report['method']}",
        "",
        "## Score Distributions",
        "",
        "| Class | Count | Min | P10 | P25 | Median | P75 | P90 | Max |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, key in (("Positive (same asset)", "positive"), ("Negative (cross asset)", "negative")):
        row = d[key]
        lines.append(
            f"| {name} | {row['count']} | {row['min']} | {row['p10']} | {row['p25']} | {row['median']} | {row['p75']} | {row['p90']} | {row['max']} |"
        )
    lines += [
        "",
        "## Thresholds",
        "",
        "| Setting | Low/error threshold | Weak/pass threshold |",
        "| --- | ---: | ---: |",
        f"| Previous (synthetic) | {t['previous']['low']} | {t['previous']['weak']} |",
        f"| Calibrated (real corpus) | {t['recommended']['low']} | {t['recommended']['weak']} |",
        "",
        f"Selection rule: {t['selection_rule']}",
        "",
        "## Operating Metrics",
        "",
        "| Setting | Pos error | Pos weak | Pos pass | Neg error | Neg weak | Neg pass |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, key in (("Previous", "previous"), ("Calibrated", "recommended")):
        row = m[key]
        lines.append(
            f"| {name} | {row['positive_error_rate']:.3f} | {row['positive_weak_rate']:.3f} | {row['positive_pass_rate']:.3f} | "
            f"{row['negative_error_rate']:.3f} | {row['negative_weak_rate']:.3f} | {row['negative_pass_rate']:.3f} |"
        )
    lines += ["", "## Examples", ""]
    if report.get("examples_included"):
        lines.append("Lowest-scoring positives:")
        for item in report["examples"]["lowest_positives"]:
            lines.append(f"- `{item['score']}` — {item['claim'][:80]} (evidence asset: {item['asset']})")
        lines.append("")
        lines.append("Highest-scoring hard negatives:")
        for item in report["examples"]["highest_negatives"]:
            lines.append(
                f"- `{item['score']}` — {item['claim'][:80]} (claim asset: {item['asset']} vs evidence: {item['evidence_asset']})"
            )
    else:
        lines.append(
            "Raw corpus examples are omitted from the public report to avoid leaking private asset text. "
            "Run locally with `--include-examples` if you need to inspect them."
        )
    lines += [
        "",
        "## Caveats",
        "",
        "- These are proxy labels from real assets, not human-annotated entailment labels; hard negatives from the same category are genuinely similar, so some overlap is expected.",
        "- The calibration covers citation relevance/support, not logical contradiction detection.",
        "- Regenerate after changing embedding model or corpus; thresholds are model-specific.",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Calibrate citation support thresholds on real corpus")
    parser.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    parser.add_argument("--claims-per-asset", type=int, default=3)
    parser.add_argument("--min-overlap", type=float, default=0.08)
    parser.add_argument("--out-json", default=str(DEFAULT_OUT_JSON))
    parser.add_argument("--out-md", default=str(DEFAULT_OUT_MD))
    parser.add_argument(
        "--include-examples",
        action="store_true",
        help="Include raw corpus excerpts in the report (local review only; do not commit)",
    )
    args = parser.parse_args()

    corpus = Path(args.corpus).expanduser().resolve()
    corpus_display = str(corpus)
    home = str(Path.home())
    if corpus_display.startswith(home):
        corpus_display = "~" + corpus_display[len(home) :]
    files, assets = load_assets(corpus)
    pairs = build_pairs(assets, args.claims_per_asset, args.min_overlap)
    if not any(pair["label"] == 1 for pair in pairs) or not any(pair["label"] == 0 for pair in pairs):
        raise SystemExit("not enough positive/negative pairs generated")
    texts = []
    index = {}
    for pair in pairs:
        for text in (pair["claim"], pair["evidence"]):
            if text not in index:
                index[text] = len(texts)
                texts.append(text)
    started = time.time()
    vectors = embed_all(texts)
    embed_seconds = round(time.time() - started, 2)
    for pair in pairs:
        pair["score"] = round(
            embeddings.cosine(vectors[index[pair["claim"]]], vectors[index[pair["evidence"]]]), 4
        )
    positives = [pair for pair in pairs if pair["label"] == 1]
    negatives = [pair for pair in pairs if pair["label"] == 0]
    pos_scores = [pair["score"] for pair in positives]
    neg_scores = [pair["score"] for pair in negatives]
    low, weak, selection = choose_thresholds(pos_scores, neg_scores)

    recommended_metrics = metrics_at(pos_scores, neg_scores, low, weak)
    previous_metrics = metrics_at(pos_scores, neg_scores, 0.45, 0.60)
    categories = Counter(asset["category"] for asset in assets if asset["chunks"])
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "corpus": {
            "path": corpus_display,
            "files": len(files),
            "assets": len(assets),
            "assets_with_chunks": sum(1 for asset in assets if asset["chunks"]),
            "top_categories": categories.most_common(10),
        },
        "method": (
            "REAL-ONLY proxy labels: claim = real prose sentence from an asset; "
            "positive evidence = best lexically overlapping chunk (Jaccard >= min_overlap) "
            "from the same asset (not containing the sentence); negative evidence = best "
            "lexically overlapping chunk from another asset in the same category (hard negative)."
        ),
        "pairs": {
            "positives": len(positives),
            "negatives": len(negatives),
            "claims_per_asset": args.claims_per_asset,
            "min_overlap": args.min_overlap,
            "embedding_model": "bge-m3",
            "embed_seconds": embed_seconds,
        },
        "distributions": {
            "positive": distribution(pos_scores),
            "negative": distribution(neg_scores),
        },
        "thresholds": {
            "recommended": {"low": low, "weak": weak},
            "previous": {"low": 0.45, "weak": 0.60},
            "selection_rule": (
                "low = largest threshold keeping positive error rate <= 1% "
                "(maximizes negatives flagged as low support); "
                "weak = largest threshold keeping positive pass rate >= 80% "
                "(minimizes hard negatives silently passing); "
                f"selected weak={weak}, F1={selection['f1']}, "
                f"precision={selection['precision']}, recall={selection['recall']}."
            ),
            "selection_detail": selection,
        },
        "metrics": {
            "recommended": recommended_metrics,
            "previous": previous_metrics,
        },
        "examples_included": bool(args.include_examples),
        "examples": (
            {
                "lowest_positives": [
                    {k: pair[k] for k in ("score", "claim", "evidence", "asset", "lexical_overlap")}
                    for pair in sorted(positives, key=lambda p: p["score"])[:5]
                ],
                "highest_negatives": [
                    {k: pair[k] for k in ("score", "claim", "evidence", "asset", "evidence_asset", "lexical_overlap")}
                    for pair in sorted(negatives, key=lambda p: p["score"], reverse=True)[:5]
                ],
            }
            if args.include_examples
            else {
                "note": "Raw corpus examples omitted (public-safe default). Use --include-examples locally for review only."
            }
        ),
    }
    out_json = Path(args.out_json)
    out_md = Path(args.out_md)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_markdown(report, out_md)
    summary = {
        "corpus_files": len(files),
        "assets_with_chunks": report["corpus"]["assets_with_chunks"],
        "pairs": report["pairs"],
        "distributions": report["distributions"],
        "thresholds": report["thresholds"]["recommended"],
        "previous_thresholds": report["thresholds"]["previous"],
        "metrics_recommended": recommended_metrics,
        "metrics_previous": previous_metrics,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\nSaved -> {out_json}\nSaved -> {out_md}")


if __name__ == "__main__":
    main()
