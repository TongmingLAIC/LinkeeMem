"""Rescore stored E2E generations with the refined matcher (first-line +
entailment), without regenerating.

The details files keep each generated answer; re-running the deterministic
matcher on them reproduces exactly what a fresh run with the updated
reader/cleaner would score.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from eval_core import RESULTS_DIR, e2e_match  # noqa: E402
from reader import is_idk  # noqa: E402


def first_line(text: str) -> str:
    return (text or "").split("\n")[0].strip()


def main() -> int:
    for summary_path in sorted(RESULTS_DIR.glob("*.summary.json")):
        bench = summary_path.name.split(".")[0]
        details_path = RESULTS_DIR / f"{bench}.details.json"
        if not details_path.exists():
            continue
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        details = json.loads(details_path.read_text(encoding="utf-8"))
        e2e_rows = []
        for t in details.get("tasks", []):
            for r in t.get("rows", []):
                if "e2e_hit" not in r or r.get("generated") is None:
                    continue
                gen = first_line(r.get("generated", ""))
                idk = is_idk(gen)
                # answers are truncated in details; re-load from adapters for exact gold
                r["_gen_line"] = gen
                r["_idk2"] = idk
                e2e_rows.append(r)
        if not e2e_rows:
            continue
        # reload exact answers deterministically from the adapter
        from adapters import LOADERS
        tasks = LOADERS[bench]()
        answers_by_key: dict[tuple[str, int], list[str]] = {}
        for t in tasks:
            for qi, q in enumerate(t.queries):
                answers_by_key[(t.task_id, qi)] = q.answers
        hits = 0
        idks = 0
        answerable = 0
        for r in e2e_rows:
            gold = answers_by_key.get((r["task"], r["qi"]), r.get("answers", []))
            a_hit4 = r.get("answer_hit_at") is not None and r["answer_hit_at"] <= 8
            if r["_idk2"]:
                idks += 1
                if not a_hit4:
                    answerable += 1
                r["e2e_hit"] = False
                r["e2e_idk"] = True
            else:
                ok = e2e_match(r["_gen_line"], gold)
                r["e2e_hit"] = ok
                r["e2e_idk"] = False
                if ok:
                    hits += 1
                    answerable += 1
        m = len(e2e_rows)
        summary["e2e_queries"] = m
        summary["e2e_hit"] = round(hits / m, 4)
        summary["e2e_idk_rate"] = round(idks / m, 4)
        summary["e2e_answerable"] = round(answerable / m, 4)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        # strip helper keys before saving details
        for t in details.get("tasks", []):
            for r in t.get("rows", []):
                r.pop("_gen_line", None)
                r.pop("_idk2", None)
        details_path.write_text(json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{bench:22s} e2e_hit={summary['e2e_hit']:.3f} idk={summary['e2e_idk_rate']:.2f} "
              f"answerable={summary['e2e_answerable']:.3f} (n={m})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
