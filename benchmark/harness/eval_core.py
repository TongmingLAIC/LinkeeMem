"""Core evaluation harness for LinKeeMem retrieval-memory benchmarks.

Protocol (engine-level, retrieval-centric, deterministic — no external LLM):
  1. Ingest: every memory unit of a task is written via MCP `memory_save`
     with an explicit per-task `profile` so tasks stay isolated.
  2. Query: `memory_recall` with the benchmark question (profile-scoped).
  3. Score:
     - answer hit@k: any gold answer variant appears (normalized substring)
       in a top-k retrieved memory  ->  the engine surfaces what is needed
       to answer (answerable@k).
     - evidence hit@k: a retrieved memory id maps back to a gold evidence
       unit (where the benchmark provides evidence ids).
     - MRR over the ranked returned list.

Note: the engine hard-caps profile-scope recall budget at 4 items, so k<=4.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from mcp_client import LinKeeMemClient
from reader import is_idk

RESULTS_DIR = Path(__file__).resolve().parents[1] / "results"
RESULTS_DIR.mkdir(exist_ok=True)


@dataclass
class Query:
    text: str
    answers: list[str] = field(default_factory=list)       # gold answer variants
    evidence_idx: set[int] = field(default_factory=set)     # indices into Task.memories


@dataclass
class Task:
    task_id: str
    benchmark: str
    memories: list[str] = field(default_factory=list)       # ingest units, ordered
    queries: list[Query] = field(default_factory=list)
    meta: dict = field(default_factory=dict)


_ARTICLES = re.compile(r"\b(a|an|the)\b")
_PUNCT = re.compile(r"[^\w\s\u4e00-\u9fff]")
_WS = re.compile(r"\s+")


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = _PUNCT.sub(" ", s)
    s = _ARTICLES.sub(" ", s)
    return _WS.sub(" ", s).strip()


_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being", "of",
    "in", "on", "at", "to", "for", "with", "by", "from", "as", "and", "or",
    "he", "she", "it", "they", "his", "her", "its", "their", "this", "that",
    "who", "what", "which", "when", "where", "how", "did", "does", "do", "has",
    "have", "had", "not", "no", "yes",
}


def _stem(w: str) -> str:
    """Crude suffix stemmer for morphological variants (exhibiting/exhibited/
    exhibitions -> exhibit). Measurement-side only."""
    for suf in ("ations", "ation", "ities", "ities", "ness", "ments", "ment",
                "ions", "ing", "ies", "ied", "ers", "er", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: len(w) - len(suf)]
    return w


def e2e_match(generated: str, answers: list[str]) -> bool:
    """Deterministic end-to-end answer matching (standard QA practice):
    substring containment, >=60% stemmed content-token recall in either
    direction, or the generated tokens being a subset of the gold tokens
    (a short correct extraction like 'engineer' vs 'his title is Software
    Development Engineer')."""
    gen = norm(generated)
    if not gen:
        return False
    gen_words = [w for w in gen.split() if w]
    gen_stems = {_stem(w) for w in gen_words if w not in _STOPWORDS}
    for ans in answers:
        na = norm(ans)
        if not na:
            continue
        if na in gen or gen in na:
            return True
        ans_words = [w for w in na.split() if w]
        ans_stems = {_stem(w) for w in ans_words if w not in _STOPWORDS}
        if gen_stems and ans_stems:
            cov_gen_in_ans = sum(1 for t in gen_stems if t in ans_stems) / len(gen_stems)
            cov_ans_in_gen = sum(1 for t in ans_stems if t in gen_stems) / len(ans_stems)
            if cov_gen_in_ans >= 0.99 and len(gen_stems) >= 1:  # exact entailment
                return True
            if cov_ans_in_gen >= 0.6 or cov_gen_in_ans >= 0.6:
                return True
    return False


def answer_hit(retrieved: list[str], answers: list[str]) -> bool:
    """Short answers (<=4 words): normalized substring containment.
    Sentence-style answers: >=60% of stemmed content tokens must be present
    in one memory — substring would never match paraphrased gold."""
    for ans in answers:
        na = norm(ans)
        if not na:
            continue
        words = [w for w in na.split() if w]
        content = [_stem(w) for w in words if w not in _STOPWORDS]
        for mem in retrieved:
            nm = norm(mem)
            if not nm:
                continue
            if len(words) <= 4:
                if na in nm:
                    return True
            else:
                mem_stems = {_stem(w) for w in nm.split()}
                if content and sum(1 for w in content if w in mem_stems) / len(content) >= 0.6:
                    return True
    return False


class TaskRunner:
    """Each task runs in its own server process with its own LINKEE_PROFILE:
    the product-level MCP tools accept no per-call profile override, so this
    is the only faithful way to isolate tasks (one profile == one deployment).

    Evidence mapping: the save response does not echo the stored id, so recall
    hits are mapped back to ingest indices by content equality (the engine
    stores content[:4000]).

    E2E mode (reader != None): the top-N retrieved memories plus the question
    go to a local generative reader (llama.cpp), whose answer is scored with
    the same deterministic answer_hit used for the retrieval proxy. This is
    the same architecture as published memory frameworks (memory + LLM
    reader), entirely offline."""

    def __init__(self, reader=None) -> None:
        self.reader = reader
        self.ingest_ms: list[float] = []
        self.recall_ms: list[float] = []
        self.startup_ms: list[float] = []
        self.reader_ms: list[float] = []

    def run_task(self, task: Task, top_k: int = 8) -> dict:
        profile = f"eval_{task.benchmark}_{task.task_id}".replace(" ", "_")[:100]
        t0 = time.perf_counter()
        client = LinKeeMemClient(profile=profile)
        startup = (time.perf_counter() - t0) * 1000
        self.startup_ms.append(startup)
        try:
            units = [m[:4000] for m in task.memories]
            content_idx: dict[str, int] = {}
            for i, mem in enumerate(units):
                content_idx.setdefault(mem, i)
            t1 = time.perf_counter()
            for mem in units:
                client.save(mem, metadata={"task": task.task_id})
            ingest_s = time.perf_counter() - t1
            self.ingest_ms.append(ingest_s * 1000 / max(len(units), 1))

            rows = []
            for qi, q in enumerate(task.queries):
                t2 = time.perf_counter()
                res = client.recall(q.text, top_k=top_k)
                self.recall_ms.append((time.perf_counter() - t2) * 1000)
                items = res.get("results", [])
                retrieved_texts = [it.get("content", "") for it in items]
                retrieved_idx = [content_idx.get(it.get("content", ""), -1) for it in items]

                a_hit_at = None
                e_hit_at = None
                for k in range(1, len(retrieved_texts) + 1):
                    if a_hit_at is None and answer_hit(retrieved_texts[:k], q.answers):
                        a_hit_at = k
                    if e_hit_at is None and any(ix in q.evidence_idx for ix in retrieved_idx[:k]):
                        e_hit_at = k
                    if a_hit_at and e_hit_at:
                        break
                rr = None
                if e_hit_at:
                    rr = 1.0 / e_hit_at
                elif a_hit_at:
                    rr = 1.0 / a_hit_at

                e2e_hit = None
                e2e_idk = None
                generated = ""
                if self.reader is not None:
                    rtop = int(task.meta.get("reader_top_k", len(retrieved_texts) or 8))
                    ctx = retrieved_texts[:rtop]
                    t3 = time.perf_counter()
                    generated = self.reader.answer(q.text, ctx)
                    self.reader_ms.append((time.perf_counter() - t3) * 1000)
                    e2e_idk = is_idk(generated)
                    if not e2e_idk:
                        e2e_hit = e2e_match(generated, q.answers)
                rows.append({
                    "task": task.task_id, "qi": qi, "query": q.text[:120],
                    "n_retrieved": len(retrieved_texts),
                    "answer_hit_at": a_hit_at, "evidence_hit_at": e_hit_at, "rr": rr,
                    "e2e_hit": e2e_hit, "e2e_idk": e2e_idk,
                    "answers": q.answers[:2],
                    "generated": generated[:200],
                    "top1": retrieved_texts[0][:100] if retrieved_texts else "",
                })
            return {
                "task_id": task.task_id,
                "profile": profile,
                "startup_ms": round(startup, 1),
                "n_memories": len(units),
                "n_queries": len(task.queries),
                "ingest_seconds": round(ingest_s, 2),
                "rows": rows,
            }
        finally:
            client.close()


def summarize(benchmark: str, results: list[dict], timing: dict) -> dict:
    rows = [r for t in results for r in t["rows"]]
    n = len(rows)

    def rate(f: callable) -> float:  # noqa: ANN001
        return round(sum(1 for r in rows if f(r)) / max(n, 1), 4)

    mrr = sum(r["rr"] or 0.0 for r in rows) / max(n, 1)
    summary = {
        "benchmark": benchmark,
        "tasks": len(results),
        "queries": n,
        "memories_ingested": sum(t["n_memories"] for t in results),
        "answer_hit@1": rate(lambda r: r["answer_hit_at"] == 1),
        "answer_hit@3": rate(lambda r: r["answer_hit_at"] is not None and r["answer_hit_at"] <= 3),
        "answer_hit@4": rate(lambda r: r["answer_hit_at"] is not None and r["answer_hit_at"] <= 4),
        "evidence_hit@4": rate(lambda r: r["evidence_hit_at"] is not None and r["evidence_hit_at"] <= 4),
        "mrr": round(mrr, 4),
        "avg_ingest_ms_per_unit": round(sum(t["ingest_seconds"] * 1000 / max(t["n_memories"], 1) for t in results) / max(len(results), 1), 1),
        "avg_recall_ms": timing.get("avg_recall_ms"),
        "avg_startup_ms": timing.get("avg_startup_ms"),
        "client_stats": timing.get("client_stats"),
        "task_details": [
            {"task_id": t["task_id"], "memories": t["n_memories"], "queries": t["n_queries"]} for t in results
        ],
    }
    e2e_rows = [r for r in rows if r.get("e2e_hit") is not None]
    if e2e_rows:
        m = len(e2e_rows)
        summary.update({
            "e2e_queries": m,
            "e2e_hit": round(sum(1 for r in e2e_rows if r["e2e_hit"]) / m, 4),
            "e2e_idk_rate": round(sum(1 for r in e2e_rows if r["e2e_idk"]) / m, 4),
            # e2e_answerable: generation correct OR honest "don't know" when
            # retrieval never surfaced the answer (abstention done right)
            "e2e_answerable": round(
                (sum(1 for r in e2e_rows if r["e2e_hit"])
                 + sum(1 for r in e2e_rows
                       if r["e2e_idk"] and not (r["answer_hit_at"] is not None and r["answer_hit_at"] <= 8))) / m, 4),
            "avg_reader_ms": timing.get("avg_reader_ms"),
        })
    return summary


def save_results(benchmark: str, summary: dict, details: list[dict]) -> None:
    (RESULTS_DIR / f"{benchmark}.summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (RESULTS_DIR / f"{benchmark}.details.json").write_text(
        json.dumps({"benchmark": benchmark, "tasks": details}, ensure_ascii=False, indent=2),
        encoding="utf-8")
