"""Per-benchmark adapters: raw dataset files -> list[Task].

Every adapter samples a bounded, reproducible slice (documented per adapter)
to keep MCP round-trips tractable; sampling uses fixed seeds/indices.
"""
from __future__ import annotations

import json
import random
import re
from pathlib import Path

from eval_core import Query, Task

DATA = Path(__file__).resolve().parents[1] / "data"


def _chunks(seq: list, n: int) -> list[list]:
    return [seq[i:i + n] for i in range(0, len(seq), n)]


# ------------------------------------------------------------------ MemoryAgentBench

def load_memoryagentbench(max_rows_per_file: int = 2, max_queries_per_row: int = 8) -> list[Task]:
    import pyarrow.parquet as pq

    tasks: list[Task] = []
    folder = DATA / "memoryagentbench"
    for f in sorted(folder.glob("*.parquet")):
        tname = f.stem.split("-")[0]
        table = pq.read_table(f)
        rows = table.slice(0, max_rows_per_file).to_pylist()
        for ri, row in enumerate(rows):
            ctx = row["context"]
            # split "Document N:" sections; fall back to paragraph chunks
            parts = re.split(r"\n(?=Document \d+:)", ctx)
            units = [p.strip() for p in parts if p.strip()]
            if len(units) <= 2:
                units = [p.strip() for p in re.split(r"\n\s*\n", ctx) if p.strip()]
                # merge tiny paragraphs into ~1500-char units
                merged: list[str] = []
                for p in units:
                    if merged and len(merged[-1]) + len(p) < 1500:
                        merged[-1] += "\n" + p
                    else:
                        merged.append(p)
                units = merged
            if len(units) <= 2 and len(ctx) > 3000:
                # no paragraph structure at all: fixed-window chunking
                units = [ctx[i:i + 1500] for i in range(0, len(ctx), 1500)]
            if not units:
                continue
            # cap ingest volume: keep first 400 documents
            units = units[:400]
            qs = []
            for q, a in zip(row["questions"][:max_queries_per_row],
                            row["answers"][:max_queries_per_row]):
                variants = [x for x in a if isinstance(x, str) and x.strip()]
                if not variants:
                    continue
                # evidence = units containing any answer variant
                low_variants = [v.lower() for v in variants]
                ev = {i for i, u in enumerate(units) if any(v in u.lower() for v in low_variants)}
                qs.append(Query(text=q, answers=variants, evidence_idx=ev))
            if qs:
                tasks.append(Task(
                    task_id=f"{tname}_r{ri}",
                    benchmark="memoryagentbench",
                    memories=units,
                    queries=qs,
                    meta={"subtype": tname, "ctx_len": len(ctx)},
                ))
    return tasks


# ------------------------------------------------------------------ GroupMemBench

def load_groupmembench(max_tasks: int = 4, max_queries: int = 8) -> list[Task]:
    """Decision-point recall: the release ships multi-party channels with
    decision-point annotations but no QA set, so we evaluate whether the
    engine surfaces the message where a group decision was made."""
    tasks: list[Task] = []
    folder = DATA / "groupmembench"
    for f in sorted(folder.glob("*.json")):
        domain = f.stem.replace("synthetic_domain_channels_rolevariants_", "")
        data = json.loads(f.read_text(encoding="utf-8"))
        for channel, msgs in list(data.items())[:1]:
            units: list[str] = []
            decision_idx: list[int] = []
            decision_meta: list[dict] = []
            for m in msgs:
                if len(units) >= 400:
                    break
                text = m.get("content") or ""
                if not text or not text.strip():
                    continue
                author = m.get("author") or "?"
                phase = m.get("phase_name") or ""
                unit = f"[{channel}][{phase}] {author}: {text}"
                if m.get("is_decision_point"):
                    decision_idx.append(len(units))
                    decision_meta.append({
                        "phase": phase, "dtype": m.get("decision_type"),
                        "label": m.get("decision_label"),
                    })
                units.append(unit)
            if not decision_idx:
                continue
            rng = random.Random(42 + len(domain))
            picked = rng.sample(decision_idx, min(max_queries, len(decision_idx)))
            qs = []
            for i in picked:
                meta = decision_meta[decision_idx.index(i)]
                q = f"In the {channel} channel, what was decided about {meta['phase']}?"
                gold_label = str(meta.get("label") or "")
                answers = [gold_label] if gold_label else []
                qs.append(Query(text=q, answers=answers, evidence_idx={i}))
            if qs:
                tasks.append(Task(
                    task_id=f"{domain}_{channel[:20]}".replace(" ", "_"),
                    benchmark="groupmembench",
                    memories=units,
                    queries=qs,
                    meta={"domain": domain, "channel": channel,
                          "protocol": "decision-point recall", "reader_top_k": 20},
                ))
        if len(tasks) >= max_tasks:
            break
    return tasks[:max_tasks]


# ------------------------------------------------------------------ PerLTQA

def load_perltqa(max_chars: int = 2, max_queries_per_char: int = 10) -> list[Task]:
    mem = json.loads((DATA / "perltqa" / "perltmem_en_v2.json").read_text(encoding="utf-8"))
    qa_list = json.loads((DATA / "perltqa" / "perltqa_en_v2.json").read_text(encoding="utf-8"))
    qa_by_char: dict[str, dict] = {}
    for block in qa_list:
        if isinstance(block, dict):
            for ch, sections in block.items():
                qa_by_char[ch] = sections

    tasks = []
    for ch, sections in list(mem.items())[:max_chars]:
        units: list[str] = []
        for key, val in (sections.get("profile") or {}).items():
            units.append(f"{ch} {key}: {val}")
        for sid, rel in (sections.get("social_relationship") or {}).items():
            if isinstance(rel, dict):
                desc = rel.get("Description") or rel.get("description") or ""
                who = rel.get("Supporting Characters") or rel.get("supporting_characters") or ""
                if desc:
                    units.append(f"{ch} relationship {who}: {desc}")
        for eid, ev in (sections.get("events") or {}).items():
            if isinstance(ev, dict):
                content = ev.get("content") or ""
                if content:
                    units.append(f"{ch} event: {content}")
        units = [u for u in units if u and u.strip()][:400]
        if not units:
            continue

        qsections = qa_by_char.get(ch, {})
        qs = []
        for sec_name, qitems in qsections.items():
            if not isinstance(qitems, list):
                continue
            for item in qitems:
                if len(qs) >= max_queries_per_char:
                    break
                if not isinstance(item, dict):
                    continue
                q = str(item.get("Question") or "")
                ans = str(item.get("Answer") or "")
                if not q or not ans:
                    continue
                # Gold evidence = every unit that could ground the answer:
                # (a) covers >=60% of the answer's content tokens, or
                # (b) contains one of the answer's rarest content tokens
                #     (appearing in <=2 units). Field-style questions ground
                #     in the profile field unit ("Nickname: X"), which the
                #     pure-overlap rule alone can miss.
                # answer tokens via regex so quoted/punctuated words survive
                words = re.findall(r"[a-z0-9]+", ans.lower())
                stop = {"the", "a", "an", "is", "of", "in", "on", "at", "to",
                        "for", "with", "by", "from", "as", "and", "or", "he",
                        "she", "his", "her", "this", "that", "be", "been",
                        "was", "were", "has", "have", "had", "also", "some"}
                from eval_core import _stem
                content = [_stem(w) for w in words if w not in stop]
                low_units = [u.lower() for u in units]
                df: dict[str, int] = {}
                for w in set(content):
                    df[w] = sum(1 for lu in low_units if w in lu)
                rare = sorted((w for w in set(content) if 0 < df.get(w, 0) <= 3),
                              key=lambda w: df.get(w, 0))
                ev = set()
                for i, lu in enumerate(low_units):
                    if content and sum(1 for w in content if w in lu) / len(content) >= 0.6:
                        ev.add(i)
                    elif rare and any(w in lu for w in rare[:2]):
                        ev.add(i)
                qs.append(Query(text=q, answers=[ans], evidence_idx=ev))
        if qs:
            tasks.append(Task(
                task_id=str(ch).replace(" ", "_")[:40],
                benchmark="perltqa",
                memories=units,
                queries=qs,
                meta={"character": ch},
            ))
    return tasks


# ------------------------------------------------------------------ LoCoMo (official)

def load_locomo(max_convs: int = 2, max_queries_per_conv: int = 10,
                max_turns_per_conv: int = 300) -> list[Task]:
    data = json.loads((DATA / "locomo" / "locomo10.json").read_text(encoding="utf-8"))
    tasks = []
    for conv in data[:max_convs]:
        cid = conv.get("sample_id", "?")
        units: list[str] = []
        dia_map: dict[str, int] = {}  # "D1:3" -> unit index
        convd = conv["conversation"]
        sess_keys = sorted(
            (k for k in convd if k.startswith("session_") and not k.endswith(("date_time", "summary"))),
            key=lambda k: int(k.split("_")[1]),
        )
        for sk in sess_keys:
            n = int(sk.split("_")[1])
            date = convd.get(f"session_{n}_date_time", "")
            for turn in convd[sk]:
                if len(units) >= max_turns_per_conv:
                    break
                spk = str(turn.get("speaker", "?"))
                raw = turn.get("text", "")
                txt = str(raw) if raw is not None else ""
                if not txt.strip() or txt.isdigit():
                    # multimodal turns carry integer ids, not utterance text
                    continue
                did = str(turn.get("dia_id", ""))
                unit = f"[{date}] {spk}: {txt}"
                dia_map.setdefault(did, len(units))
                units.append(unit)
            if len(units) >= max_turns_per_conv:
                break
        qs = []
        for qa in conv.get("qa", [])[:max_queries_per_conv]:
            ev = {dia_map[e] for e in qa.get("evidence", []) if e in dia_map}
            ans = qa.get("answer", "")
            qs.append(Query(
                text=str(qa.get("question", "")),
                answers=[str(ans)],
                evidence_idx=ev,
            ))
        if qs:
            tasks.append(Task(
                task_id=str(cid), benchmark="locomo", memories=units, queries=qs,
                meta={"n_sessions": len(sess_keys)},
            ))
    return tasks


# ------------------------------------------------------------------ LongMemEval

def load_longmemeval(max_questions: int = 30, max_sessions: int = 35) -> list[Task]:
    data = json.loads((DATA / "longmemeval" / "longmemeval_s_cleaned.json").read_text(encoding="utf-8"))
    by_type: dict[str, list] = {}
    for row in data:
        by_type.setdefault(row.get("question_type", "?"), []).append(row)
    rng = random.Random(7)
    tasks = []
    per_type = max(2, max_questions // max(len(by_type), 1))
    for qtype, rows in sorted(by_type.items()):
        for row in rng.sample(rows, min(per_type, len(rows))):
            sessions = list(zip(row.get("haystack_session_ids", []),
                                row.get("haystack_sessions", [])))[:max_sessions]
            units = []
            gold = set()
            gold_ids = set(row.get("answer_session_ids", []))
            for sid, turns in sessions:
                text = " ".join(
                    f"{t.get('role', '?')}: {t.get('content', '')}" for t in turns
                )[:1500]
                if not text.strip():
                    continue
                if sid in gold_ids:
                    gold.add(len(units))
                units.append(text)
            if not gold:
                continue
            tasks.append(Task(
                task_id=str(row.get("question_id", len(tasks))),
                benchmark="longmemeval",
                memories=units,
                queries=[Query(text=row["question"], answers=[row.get("answer", "")], evidence_idx=gold)],
                meta={"question_type": qtype},
            ))
        if len(tasks) >= max_questions:
            break
    return tasks[:max_questions]


# ------------------------------------------------------------------ MEME

def load_meme(max_episodes: int = 4, max_queries_per_ep: int = 6) -> list[Task]:
    data = json.loads((DATA / "meme" / "meme_nofiller.json").read_text(encoding="utf-8"))
    tasks = []
    for ep in data[:max_episodes]:
        units = []
        for sess in ep.get("sessions", []):
            sid = sess.get("session_id", "")
            ts = sess.get("timestamp", "")
            for turn in sess.get("conversation", []):
                role = turn.get("role", "?")
                content = turn.get("content", "")
                if content and content.strip():
                    units.append(f"[{ts}][{sid}] {role}: {content}")
        units = units[:400]
        after = ep.get("after_questions", {})
        qs = []
        for q in after.get("questions", [])[:max_queries_per_ep]:
            exp = q.get("expected_answer") or ""
            answers = [exp] if isinstance(exp, str) else [str(x) for x in exp]
            answers += [str(v) for vals in (q.get("entity_values") or {}).values() for v in vals]
            low = [a.lower() for a in answers if a]
            ev = {i for i, u in enumerate(units) if any(a in u.lower() for a in low)}
            qs.append(Query(text=q.get("question", ""), answers=answers, evidence_idx=ev))
        if qs:
            tasks.append(Task(
                task_id=str(ep.get("episode_id", len(tasks))),
                benchmark="meme", memories=units, queries=qs,
                meta={"domain": ep.get("domain"), "root": ep.get("root")},
            ))
    return tasks


# ------------------------------------------------------------------ PrefEval

def load_prefeval(max_tasks: int = 12, n_distractors: int = 29) -> list[Task]:
    import pyarrow.parquet as pq

    t = pq.read_table(DATA / "prefeval" / "train-00000-of-00001.parquet")
    rows = t.to_pylist()
    rng = random.Random(11)
    picked = rng.sample(rows, min(max_tasks, len(rows)))
    tasks = []
    for i, row in enumerate(picked):
        pool = rng.sample(rows, n_distractors)
        units = [row["preference"]] + [p["preference"] for p in pool if p is not row]
        tasks.append(Task(
            task_id=f"prefeval_{i}",
            benchmark="prefeval",
            memories=units,
            queries=[Query(
                text=row["question"],
                answers=[row["preference"]],
                evidence_idx={0},
            )],
            meta={"topic": row.get("topic"), "type": row.get("preference_type"),
                  "protocol": "preference recall under interference"},
        ))
    return tasks


# ------------------------------------------------------------------ REALTALK

def load_realtalk(max_videos: int = 3, max_queries_per_video: int = 8) -> list[Task]:
    """Verbatim episodic recall on real-world dialogue: cue = first ~60% of an
    utterance, gold = the full utterance (the REALTALK release has no QA set)."""
    d = json.loads((DATA / "realtalk" / "train_test_split.json").read_text(encoding="utf-8"))
    by_video: dict[str, list] = {}
    for item in d.get("test", d.get("train", [])):
        vid = item["id"][0]
        by_video.setdefault(vid, []).append(item)
    tasks = []
    for vid, items in list(sorted(by_video.items()))[:12]:
        units = []
        for it in items:
            text = (it.get("asr") or "").strip()
            if len(text) >= 60:
                speaker = it.get("speaker", "?")
                units.append(f"{speaker}: {text}")
        units = units[:400]
        if len(units) < 6:
            continue
        rng = random.Random(hash(vid) % 2**31)
        picks = rng.sample(units, min(max_queries_per_video, len(units)))
        qs = []
        for u in picks:
            words = u.split()
            if len(words) < 12:
                continue
            cue = " ".join(words[: int(len(words) * 0.6)])
            tail = " ".join(words[int(len(words) * 0.6):])
            ev = units.index(u)
            qs.append(Query(text=cue, answers=[tail], evidence_idx={ev}))
        if qs:
            tasks.append(Task(
                task_id=f"realtalk_{vid[:12]}",
                benchmark="realtalk",
                memories=units,
                queries=qs,
                meta={"video": vid, "protocol": "verbatim episodic recall"},
            ))
    return tasks


# ------------------------------------------------------------------ MemBench (mteb)

def load_membench(max_queries_per_sub: int = 15) -> list[Task]:
    """Pure retrieval form: corpus units + queries + qrels (gold corpus ids)."""
    import pyarrow.parquet as pq

    folder = DATA / "membench"
    subs = sorted({p.parent.name.rsplit("-", 1)[0] for p in folder.glob("*/*.parquet")})
    tasks = []
    for sub in subs:
        try:
            corpus_t = pq.read_table(next(folder.glob(f"{sub}-corpus/*.parquet")))
            queries_t = pq.read_table(next(folder.glob(f"{sub}-queries/*.parquet")))
            qrels_t = pq.read_table(next(folder.glob(f"{sub}-qrels/*.parquet")))
        except StopIteration:
            continue
        corpus = corpus_t.to_pylist()
        queries = queries_t.to_pylist()
        qrels = qrels_t.to_pylist()
        id_col = "id" if "id" in corpus_t.column_names else corpus_t.column_names[0]
        text_col = next((c for c in ("text", "body", "content", "sentence") if c in corpus_t.column_names),
                        corpus_t.column_names[1])
        qid_col = "id" if "id" in queries_t.column_names else queries_t.column_names[0]
        qtext_col = next((c for c in ("text", "query", "question") if c in queries_t.column_names),
                         queries_t.column_names[1])
        corpus_ids = [str(r[id_col]) for r in corpus]
        corpus_texts = [str(r[text_col]) for r in corpus]
        id_pos_full = {cid: i for i, cid in enumerate(corpus_ids)}
        gold_by_qid: dict[str, set[str]] = {}
        for r in qrels:
            qid = str(r.get("query-id") or r.get("qid") or r.get("qrel_id") or "")
            did = str(r.get("corpus-id") or r.get("docid") or r.get("doc_id") or "")
            if qid:
                gold_by_qid.setdefault(qid, set()).add(did)
        rng = random.Random(3 + len(sub))
        picked = rng.sample(queries, min(max_queries_per_sub, len(queries)))
        # gold-first sampling: keep every gold doc of the picked queries, then
        # pad with random distractors up to 400 units — a plain stride over a
        # 100k+ corpus almost never keeps any gold doc.
        keep_ids: list[str] = []
        seen: set[str] = set()
        for q in picked:
            for g in sorted(gold_by_qid.get(str(q[qid_col]), set())):
                if g in id_pos_full and g not in seen:
                    seen.add(g)
                    keep_ids.append(g)
        rest = [cid for cid in corpus_ids if cid not in seen]
        rng.shuffle(rest)
        keep_ids.extend(rest[: max(0, 400 - len(keep_ids))])
        keep_set = set(keep_ids)
        corpus_texts = [t for cid, t in zip(corpus_ids, corpus_texts) if cid in keep_set]
        corpus_ids = [cid for cid in corpus_ids if cid in keep_set]
        id_pos = {cid: i for i, cid in enumerate(corpus_ids)}
        qs = []
        for q in picked:
            qid = str(q[qid_col])
            gold = {id_pos[g] for g in gold_by_qid.get(qid, set()) if g in id_pos}
            if not gold:
                continue
            gold_texts = [corpus_texts[i] for i in gold]
            qs.append(Query(text=str(q[qtext_col]), answers=gold_texts, evidence_idx=gold))
        if qs:
            tasks.append(Task(
                task_id=sub,
                benchmark="membench",
                memories=corpus_texts,
                queries=qs,
                meta={"subconfig": sub, "corpus_size": len(corpus), "n_gold_units": len(seen)},
            ))
    return tasks


# ------------------------------------------------------------------ THUIR MemoryBench (DialSim)

def load_memorybench_thuir(max_sessions: int = 300, max_queries: int = 10) -> list[Task]:
    folder = DATA / "memorybench_thuir"
    tasks = []
    corpus_files = sorted(set(folder.glob("DialSim-*.jsonl")) | set(folder.glob("corpus/DialSim-*.jsonl")))
    seen_shows: set[str] = set()
    for corpus_file in corpus_files:
        show = corpus_file.stem
        if show in seen_shows:
            continue
        seen_shows.add(show)
        # each corpus file is a single jsonl line: {"text": "<all sessions>"}
        try:
            obj = json.loads(corpus_file.read_text(encoding="utf-8").strip())
            raw = (obj.get("text") or "").strip()
        except json.JSONDecodeError:
            continue
        if not raw:
            continue
        # sessions are delimited by "[Date: ...]" headers inside one blob
        parts = re.split(r"\n?(?=\[Date:)", raw)
        units = [p.strip()[:2000] for p in parts if p.strip()]
        units = units[:max_sessions]
        if len(units) < 5:
            continue

        arrow = next(folder.glob(f"dataset/{show}/test/*.arrow"), None)
        qs = []
        if arrow:
            try:
                import pyarrow.ipc as ipc
                with arrow.open("rb") as fh:
                    try:
                        tbl = ipc.open_file(fh).read_all()
                    except Exception:  # noqa: BLE001
                        fh.seek(0)
                        tbl = ipc.open_stream(fh).read_all()
                for row in tbl.to_pylist():
                    if len(qs) >= max_queries:
                        break
                    prompt = str(row.get("input_prompt") or "")
                    m = re.search(r"\[Question\]\s*[:：]?\s*(.+?)(?:\n|$)", prompt)
                    q = m.group(1).strip() if m else ""
                    try:
                        info = json.loads(row.get("info") or "{}")
                    except json.JSONDecodeError:
                        info = {}
                    ans = str(info.get("golden_answer") or "").strip()
                    if not q or not ans:
                        continue
                    low = ans.lower()
                    ev = {i for i, u in enumerate(units) if low in u.lower()}
                    qs.append(Query(text=q, answers=[ans], evidence_idx=ev))
            except Exception:  # noqa: BLE001
                pass
        if not qs:
            # fallback: session-cue recall
            rng = random.Random(5 + len(show))
            for u in rng.sample(units, min(max_queries, len(units))):
                lines = [x for x in u.split("\n") if x.strip()]
                if len(lines) < 4:
                    continue
                cue = lines[min(2, len(lines) - 1)][:120]
                rest = " ".join(lines[3:])[:200]
                if cue and rest:
                    qs.append(Query(text=cue, answers=[rest], evidence_idx={units.index(u)}))
        if qs:
            tasks.append(Task(
                task_id=show, benchmark="memorybench_thuir",
                memories=units, queries=qs,
                meta={"show": show, "protocol": "session QA"},
            ))
    return tasks


LOADERS: dict[str, callable] = {  # noqa: ANN001
    "memoryagentbench": load_memoryagentbench,
    "groupmembench": load_groupmembench,
    "perltqa": load_perltqa,
    "locomo": load_locomo,
    "longmemeval": load_longmemeval,
    "meme": load_meme,
    "prefeval": load_prefeval,
    "realtalk": load_realtalk,
    "membench": load_membench,
    "memorybench_thuir": load_memorybench_thuir,
}
