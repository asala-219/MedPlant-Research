"""
Evaluate the GraphRAG chatbot against eval/gold_questions.json.

Retrieval (local, no API key needed)
  Runs GraphRAGPipeline.retrieve() for every question and compares the ranked
  plants (top 10, the same list the LLM sees) with the gold plants.
    hit@1 / hit@3 / hit@10  a gold plant appears in the top k
    MRR                     1 / rank of the first gold plant
    precision@10            share of retrieved plants that are gold
    recall@10               gold plants found / min(|gold|, 10)
    nDCG@10                 rank-aware, binary relevance

Answers (needs a running backend, or GEMINI_API_KEY for --answers local)
  Sends a stratified sample of questions to /api/chat/debug and checks each
  reply with deterministic rules (no LLM judge):
    gold coverage       gold plants named in the reply / min(|gold|, 10)
    citation of context gold plants that were retrieved and also named in the reply
    ungrounded plants   dataset plants named in the reply that were NOT retrieved
    language match      reply is in the question's language
    disclaimer          reply carries the research-only disclaimer
    abstention          out-of-scope questions get a "not available" reply

Usage
  python eval/run_eval.py                                  # retrieval only
  python eval/run_eval.py --answers https://medplant-api-88mn.onrender.com
  python eval/run_eval.py --answers local                  # uses GEMINI_API_KEY
Results go to eval/results/<timestamp>/ (results.json + report.md).
"""

import argparse
import json
import math
import random
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import httpx

EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

from graph import DB_PATH  # noqa: E402
from graph_rag import GraphRAGPipeline  # noqa: E402

GOLD_PATH = EVAL_DIR / "gold_questions.json"
TOP_K = 10

ABSTAIN_PATTERNS = [
    r"not available in (our|the) knowledge graph",
    r"no (relevant )?(information|data)",
    r"not (found|present|included|listed|recorded) in",
    r"does not (contain|include|have)",
    r"غير متو?فرة?", r"غير متاحة?", r"لا تتوفر", r"لا توجد", r"لا يوجد",
]
DISCLAIMER_PATTERNS = [
    r"research purposes", r"not (a substitute for|medical advice)", r"consult",
    r"لأغراض البحث", r"للأغراض البحثية", r"استشارة", r"استشر",
]


# ─────────────────────────────────────────────────────────────────────────────
# Retrieval metrics
# ─────────────────────────────────────────────────────────────────────────────

def retrieval_metrics(retrieved: list[str], gold: list[str]) -> dict:
    gold_set = set(gold)
    rel = [1 if p in gold_set else 0 for p in retrieved[:TOP_K]]
    first = next((i for i, r in enumerate(rel) if r), None)
    ideal = min(len(gold_set), TOP_K)
    dcg = sum(r / math.log2(i + 2) for i, r in enumerate(rel))
    idcg = sum(1 / math.log2(i + 2) for i in range(ideal))
    return {
        "hit@1": float(any(rel[:1])),
        "hit@3": float(any(rel[:3])),
        "hit@10": float(any(rel)),
        "mrr": 1 / (first + 1) if first is not None else 0.0,
        "precision@10": sum(rel) / len(rel) if rel else 0.0,
        "recall@10": sum(rel) / ideal if ideal else 0.0,
        "ndcg@10": dcg / idcg if idcg else 0.0,
    }


def run_retrieval(questions: list[dict]) -> list[dict]:
    pipeline = GraphRAGPipeline()
    rows = []
    for q in questions:
        out = pipeline.retrieve(q["question"], top_k=TOP_K)
        retrieved = [p.scientific_name for p in out.plants]
        row = {
            "id": q["id"], "type": q["type"], "lang": q["lang"],
            "question": q["question"], "gold": q["gold_plants"],
            "retrieved": retrieved,
            "intent": out.metadata["intent"],
            "entities": [f"{e.node_type}:{e.label}" for e in out.query_analysis.entities[:5]],
            "latency_ms": out.metadata["retrieval_latency_ms"],
        }
        if q["gold_plants"]:
            row["metrics"] = retrieval_metrics(retrieved, q["gold_plants"])
        rows.append(row)
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Answer checks
# ─────────────────────────────────────────────────────────────────────────────

def plant_name_patterns() -> dict[str, re.Pattern]:
    """Scientific name → regex matching it in a reply (full or 'G. species')."""
    con = sqlite3.connect(DB_PATH)
    names = [r[0] for r in con.execute("SELECT scientific_name FROM plants")]
    con.close()
    pats = {}
    for name in names:
        parts = name.split()
        alts = [re.escape(name)]
        if len(parts) >= 2:
            alts.append(re.escape(f"{parts[0][0]}. {' '.join(parts[1:])}"))
        pats[name] = re.compile(r"(?<!\w)(" + "|".join(alts) + r")(?!\w)", re.IGNORECASE)
    return pats


def reply_language(text: str) -> str:
    arabic = len(re.findall(r"[؀-ۿ]", text))
    latin = len(re.findall(r"[a-zA-Z]", text))
    return "ar" if arabic > latin * 0.5 else "en"


def answer_checks(reply: str, q: dict, retrieved: list[str], pats: dict[str, re.Pattern]) -> dict:
    mentioned = sorted(n for n, p in pats.items() if p.search(reply))
    gold = set(q["gold_plants"])
    retrieved_set = set(retrieved)
    ideal = min(len(gold), TOP_K)
    gold_retrieved = gold & retrieved_set
    checks = {
        "mentioned_plants": mentioned,
        "ungrounded_plants": sorted(set(mentioned) - retrieved_set),
        "language_match": reply_language(reply) == q["lang"],
        "disclaimer": any(re.search(p, reply, re.IGNORECASE) for p in DISCLAIMER_PATTERNS),
        "abstained": any(re.search(p, reply, re.IGNORECASE) for p in ABSTAIN_PATTERNS),
    }
    if gold:
        checks["gold_coverage"] = len(gold & set(mentioned)) / ideal
        checks["context_citation"] = (
            len(gold_retrieved & set(mentioned)) / len(gold_retrieved) if gold_retrieved else None
        )
    return checks


def ask_remote(base_url: str, question: str) -> dict:
    url = base_url.rstrip("/") + "/api/chat/debug"
    for attempt in range(4):
        try:
            r = httpx.post(url, json={"message": question, "history": []}, timeout=180)
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code}: {r.text[:200]}"
        except httpx.HTTPError as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(15 * (attempt + 1))
    raise RuntimeError(err)


def ask_local(question: str) -> dict:
    from chatbot import chat_with_debug
    return chat_with_debug(question)


def sample_for_answers(questions: list[dict], per_type: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    by_type: dict[str, list[dict]] = defaultdict(list)
    for q in questions:
        by_type[q["type"]].append(q)
    picked = []
    for qtype, qs in by_type.items():
        picked += qs if qtype == "out_of_scope" else rng.sample(qs, min(per_type, len(qs)))
    return picked


def run_answers(questions: list[dict], target: str, delay: float) -> list[dict]:
    pats = plant_name_patterns()
    rows = []
    for i, q in enumerate(questions, 1):
        print(f"  [{i}/{len(questions)}] {q['id']}", flush=True)
        try:
            res = ask_local(q["question"]) if target == "local" else ask_remote(target, q["question"])
        except Exception as e:  # keep going; record the failure
            rows.append({"id": q["id"], "type": q["type"], "lang": q["lang"],
                         "question": q["question"], "error": str(e)})
            continue
        retrieved = [p["scientific_name"] for p in res["retrieval"]["plants_retrieved"]]
        rows.append({
            "id": q["id"], "type": q["type"], "lang": q["lang"],
            "question": q["question"], "gold": q["gold_plants"],
            "retrieved": retrieved, "reply": res["reply"],
            "checks": answer_checks(res["reply"], q, retrieved, pats),
        })
        time.sleep(delay)
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Reporting
# ─────────────────────────────────────────────────────────────────────────────

def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else float("nan")


def summarize_retrieval(rows: list[dict]) -> dict:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if "metrics" in r:
            groups[r["type"]].append(r)
            groups["ALL"].append(r)
    keys = ["hit@1", "hit@3", "hit@10", "mrr", "precision@10", "recall@10", "ndcg@10"]
    return {
        g: {"n": len(rs), **{k: mean([r["metrics"][k] for r in rs]) for k in keys}}
        for g, rs in groups.items()
    }


def summarize_answers(rows: list[dict]) -> dict:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if "checks" in r:
            groups[r["type"]].append(r)
            groups["ALL"].append(r)
    out = {}
    for g, rs in groups.items():
        in_scope = [r for r in rs if r["type"] != "out_of_scope"]
        oos = [r for r in rs if r["type"] == "out_of_scope"]
        cited = [r["checks"]["context_citation"] for r in in_scope
                 if r["checks"].get("context_citation") is not None]
        out[g] = {
            "n": len(rs),
            "gold_coverage": mean([r["checks"]["gold_coverage"] for r in in_scope]),
            "context_citation": mean(cited),
            "replies_with_ungrounded": mean([float(bool(r["checks"]["ungrounded_plants"])) for r in rs]),
            "language_match": mean([float(r["checks"]["language_match"]) for r in rs]),
            "disclaimer": mean([float(r["checks"]["disclaimer"]) for r in rs]),
            "abstention_oos": mean([float(r["checks"]["abstained"]) for r in oos]),
        }
    out["_errors"] = sum(1 for r in rows if "error" in r)
    return out


def fmt(x) -> str:
    if isinstance(x, float):
        return "–" if math.isnan(x) else f"{x:.2f}"
    return str(x)


def table(summary: dict, cols: list[str]) -> str:
    groups = [g for g in summary if not g.startswith("_")]
    groups.sort(key=lambda g: (g == "ALL", g))
    lines = ["| type | " + " | ".join(cols) + " |", "|---" * (len(cols) + 1) + "|"]
    for g in groups:
        lines.append(f"| {'**ALL**' if g == 'ALL' else g} | "
                     + " | ".join(fmt(summary[g].get(c)) for c in cols) + " |")
    return "\n".join(lines)


def failures(rows: list[dict], limit: int = 15) -> str:
    misses = [r for r in rows if "metrics" in r and r["metrics"]["hit@10"] == 0]
    lines = [f"{len(misses)} questions retrieved no gold plant in the top {TOP_K}.", ""]
    for r in misses[:limit]:
        lines.append(f"- `{r['id']}` {r['question']} — linked: {', '.join(r['entities']) or 'nothing'}")
    return "\n".join(lines)


def write_report(out_dir: Path, ret_rows, ret_sum, ans_rows, ans_sum, target) -> Path:
    md = [f"# Chatbot evaluation — {datetime.now():%Y-%m-%d %H:%M}", ""]
    md += [f"Gold set: {len(ret_rows)} questions from `omani_ethno.db`. Top-k = {TOP_K}.", ""]
    md += ["## Retrieval", "", table(ret_sum, ["n", "hit@1", "hit@3", "hit@10", "mrr",
                                               "precision@10", "recall@10", "ndcg@10"]), ""]
    md += ["### Misses", "", failures(ret_rows), ""]
    if ans_rows is not None:
        md += [f"## Answers ({target})", "",
               table(ans_sum, ["n", "gold_coverage", "context_citation", "replies_with_ungrounded",
                               "language_match", "disclaimer", "abstention_oos"]), "",
               f"Request errors: {ans_sum['_errors']}", ""]
        bad = [r for r in ans_rows if "checks" in r and r["checks"]["ungrounded_plants"]]
        if bad:
            md += ["### Replies naming plants that were not retrieved", ""]
            md += [f"- `{r['id']}` {r['question']} → {', '.join(r['checks']['ungrounded_plants'])}"
                   for r in bad]
            md += [""]
    path = out_dir / "report.md"
    path.write_text("\n".join(md), encoding="utf-8")
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--answers", metavar="URL|local",
                    help="also evaluate LLM answers via this backend URL, or 'local'")
    ap.add_argument("--per-type", type=int, default=4,
                    help="questions per type for the answer sample (default 4; out-of-scope: all)")
    ap.add_argument("--delay", type=float, default=6.0,
                    help="seconds between chat requests (default 6, for Gemini rate limits)")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    questions = json.loads(GOLD_PATH.read_text(encoding="utf-8"))
    out_dir = EVAL_DIR / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Retrieval: {len(questions)} questions")
    ret_rows = run_retrieval(questions)
    ret_sum = summarize_retrieval(ret_rows)

    ans_rows = ans_sum = None
    if args.answers:
        sample = sample_for_answers(questions, args.per_type, args.seed)
        print(f"Answers: {len(sample)} questions via {args.answers}")
        ans_rows = run_answers(sample, args.answers, args.delay)
        ans_sum = summarize_answers(ans_rows)

    (out_dir / "results.json").write_text(json.dumps({
        "retrieval": {"summary": ret_sum, "rows": ret_rows},
        "answers": {"summary": ans_sum, "rows": ans_rows} if ans_rows is not None else None,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    report = write_report(out_dir, ret_rows, ret_sum, ans_rows, ans_sum, args.answers)
    print(report.read_text(encoding="utf-8"))
    print(f"\nSaved to {out_dir}")


if __name__ == "__main__":
    main()
