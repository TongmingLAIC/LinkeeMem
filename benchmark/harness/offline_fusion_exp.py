"""Offline scoring-variant experiment: reuse round-1 stored embeddings.

Loads each task's rows (content + embedding) from the eval SQLite DBs and
the same deterministic task queries from the adapters, then replays several
hybrid scoring formulas and reports answer/evidence hit rates. No server
round trips — the point is to pick the best fusion before a full rerun.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from adapters import LOADERS  # noqa: E402
from eval_core import answer_hit, norm  # noqa: E402

DATA_ROOT = Path(__file__).resolve().parents[1] / "data"
STORAGE = Path(__file__).resolve().parents[2] / "data" / "memory" / "storage"

import math
import re

_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

def tokenize(text):
    toks = _WORD_RE.findall(text.lower())
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            toks.append(run)
        else:
            toks.extend(run[i:i+2] for i in range(len(run)-1))
    return toks

K1, B = 1.2, 0.75

def lexical_scores(contents, query):
    q_tokens = tokenize(query)
    if not q_tokens:
        return [0.0]*len(contents)
    doc_tokens = [tokenize(c or "") for c in contents]
    doc_sets = [set(t) for t in doc_tokens]
    n = len(contents)
    df = {}
    for s in doc_sets:
        for t in s:
            df[t] = df.get(t, 0) + 1
    avg = sum(len(t) for t in doc_tokens)/n or 1.0
    idf = {t: math.log(1 + (n - d + 0.5)/(d + 0.5)) for t, d in df.items()}
    total = sum(idf.get(t, 0.0) for t in set(q_tokens)) or 1.0
    q_norm = re.sub(r"\s+", " ", query.lower()).strip()
    out = []
    for i, toks in enumerate(doc_tokens):
        s = doc_sets[i]
        bm = 0.0
        for t in set(q_tokens):
            if t in s:
                tf = toks.count(t)
                bm += idf[t]*(tf*(K1+1))/(tf + K1*(1 - B + B*len(toks)/avg))
        cov = min(bm/total, 1.5)/1.5
        bonus = 0.15 if q_norm and q_norm in (contents[i] or "").lower() else 0.0
        out.append(min(cov+bonus, 1.0))
    return out

def cosine(a, b):
    dot = sum(x*y for x, y in zip(a, b))
    na = math.sqrt(sum(x*x for x in a)) or 1.0
    nb = math.sqrt(sum(x*x for x in b)) or 1.0
    return dot/(na*nb)

def unpack(blob):
    import struct
    n = len(blob)//4
    return list(struct.unpack(f"<{n}f", blob))

def rrf_fuse(rank_lists, k=60):
    votes = {}
    for order in rank_lists:
        for rank, idx in enumerate(order):
            votes[idx] = votes.get(idx, 0.0) + 1.0/(k+rank+1)
    return votes

def run_task(contents, embs, queries, variant):
    lex = None
    results = []
    for q in queries:
        lex = lexical_scores(contents, q.text)
        qv = None  # query embedding unavailable offline -> use stored score? no
        # offline: no embedding model here; emulate cosine via ... we cannot embed query offline
        results.append(None)
    return results

def main():
    # We need query embeddings: load the ONNX model via the engine provider.
    import asyncio
    from linkeemem.engine.capabilities.embedding.providers.local_onnx import LocalOnnxEmbedding
    emb_model = LocalOnnxEmbedding(model=str(Path(__file__).resolve().parents[2] / "models" / "bge-small-en-v1.5"))

    variants = {
        "rrf60": lambda lex, cos: rrf_fuse([sorted(range(len(lex)), key=lambda i: -lex[i]),
                                             sorted([i for i in range(len(cos)) if cos[i] is not None],
                                                    key=lambda i: -cos[i])]),
        "rrf30": lambda lex, cos: rrf_fuse([sorted(range(len(lex)), key=lambda i: -lex[i]),
                                             sorted([i for i in range(len(cos)) if cos[i] is not None],
                                                    key=lambda i: -cos[i])], k=30),
        "wrrf": lambda lex, cos: _wrrf(lex, cos),
        "lin_6_4": lambda lex, cos: {i: 0.6*(cos[i] or 0) + 0.4*lex[i] for i in range(len(lex))},
        "lin_8_2": lambda lex, cos: {i: 0.8*(cos[i] or 0) + 0.2*lex[i] for i in range(len(lex))},
        "lex_only": lambda lex, cos: {i: lex[i] for i in range(len(lex))},
        "cos_only": lambda lex, cos: {i: (cos[i] or 0) for i in range(len(lex))},
        "cos_sub": lambda lex, cos: _cos_sub(lex, cos),
    }

    def _wrrf(lex, cos):
        votes = {}
        for rank, i in enumerate(sorted(range(len(lex)), key=lambda i: -lex[i])):
            votes[i] = votes.get(i, 0.0) + 1.0/(60+rank+1)
        for rank, i in enumerate(sorted([i for i in range(len(cos)) if cos[i] is not None],
                                        key=lambda i: -cos[i])):
            votes[i] = votes.get(i, 0.0) + 1.5/(60+rank+1)  # cosine vote weighted 1.5x
        return votes

    def _cos_sub(lex, cos):
        return {i: (cos[i] or 0) + 0.1*lex[i] for i in range(len(lex))}

    agg = {v: {"a1": 0, "a4": 0, "e4": 0, "n": 0} for v in variants}
    per_bench: dict[str, dict[str, dict]] = {}

    for bench, loader in LOADERS.items():
        try:
            tasks = loader()
        except Exception:
            continue
        bench_agg = {v: {"a1": 0, "a4": 0, "e4": 0, "n": 0} for v in variants}
        for t in tasks:
            db = STORAGE / f"eval_{bench}_{t.task_id}".replace(" ", "_")[:100] / "memory.db"
            if not db.exists():
                continue
            conn = sqlite3.connect(db)
            rows = conn.execute(
                "SELECT content, embedding FROM memory_v2 WHERE status='active' ORDER BY rowid"
            ).fetchall()
            conn.close()
            contents = [r[0] for r in rows]
            embs = [unpack(r[1]) if r[1] else None for r in rows]
            if len(contents) != len(t.memories):
                continue
            # map content -> idx (harness truncates to 4000 like the engine)
            cidx = {}
            for i, m in enumerate(t.memories):
                cidx.setdefault(m[:4000], i)
            for q in t.queries:
                qv = asyncio.run(emb_model.embed_query(q.text))
                lex = lexical_scores(contents, q.text)
                cos = [cosine(qv, e) if e else None for e in embs]
                gold_texts = [t.memories[i] for i in q.evidence_idx] if q.evidence_idx else []
                for vname, fn in variants.items():
                    votes = fn(lex, cos)
                    order = sorted(votes, key=lambda i: -votes[i])
                    top4 = [contents[i] for i in order[:4]]
                    top1 = top4[:1]
                    agg[vname]["n"] += 1
                    bench_agg[vname]["n"] += 1
                    if answer_hit(top1, q.answers):
                        agg[vname]["a1"] += 1
                        bench_agg[vname]["a1"] += 1
                    if answer_hit(top4, q.answers):
                        agg[vname]["a4"] += 1
                        bench_agg[vname]["a4"] += 1
                    if q.evidence_idx and any(cidx.get(c, -1) in q.evidence_idx for c in top4):
                        agg[vname]["e4"] += 1
                        bench_agg[vname]["e4"] += 1
        if any(s["n"] for s in bench_agg.values()):
            per_bench[bench] = bench_agg

    print(f"{'variant':10s} {'ans@1':>7s} {'ans@4':>7s} {'ev@4':>7s}  n")
    for v, s in agg.items():
        if s["n"] == 0:
            continue
        print(f"{v:10s} {s['a1']/s['n']:7.3f} {s['a4']/s['n']:7.3f} {s['e4']/s['n']:7.3f}  {s['n']}")
    print()
    for bench, ba in per_bench.items():
        n = ba["rrf60"]["n"] or 1
        print(f"== {bench} (n={n})")
        for v, s in ba.items():
            if s["n"] == 0:
                continue
            print(f"   {v:10s} a1={s['a1']/s['n']:.3f} a4={s['a4']/s['n']:.3f} e4={s['e4']/s['n']:.3f}")

if __name__ == "__main__":
    main()
