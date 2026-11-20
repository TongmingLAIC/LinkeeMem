"""Local generative reader: retrieved memories + question -> answer.

Runs Qwen2.5-1.5B-Instruct (int4 ONNX) via onnxruntime-genai on CPU — the same
runtime family as the embedding model, so it passes this machine's application
control policy where unsigned exes (llama.cpp) are blocked. This is the
"agent layer" of the system under test: LinKeeMem provides retrieval, the
reader composes the final answer — the same architecture as published memory
frameworks (their memory + GPT-4o-mini reader), but fully offline. Scoring
stays deterministic (no LLM judge): the generated answer is matched against
gold with the same answer_hit used for the retrieval proxy.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODEL_DIR = ROOT / "models" / "qwen2.5-1.5b-onnx"

PROMPT = """You are answering a question using a memory database. Below are the most relevant memories retrieved from long-term storage. Answer the question using ONLY these memories.

Memories:
{memories}

Question: {question}

Rules:
- Answer concisely with just the fact asked for (a name, date, number, or short phrase). Do not write full sentences unless the question asks for a list or description.
- If the memories contain the answer, state it directly.
- If they do not contain the answer, reply exactly: I don't know

Answer:"""


class Reader:
    """One loaded model for the whole eval run (load takes ~10-30s)."""

    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = Path(model_dir or MODEL_DIR)
        self._model = None
        self._tok = None

    def start(self) -> None:
        import onnxruntime_genai as og
        t0 = time.time()
        self._og = og
        self._model = og.Model(str(self.model_dir))
        self._tok = og.Tokenizer(self._model)
        print(f"reader: model loaded in {time.time()-t0:.0f}s", flush=True)

    def stop(self) -> None:
        self._model = None
        self._tok = None

    def answer(self, question: str, memories: list[str], *, max_tokens: int = 36) -> str:
        snippets = []
        total = 0
        for m in memories[:4]:  # prefill dominates on this CPU: keep ctx small
            s = m[:800]
            if total + len(s) > 3200:
                s = s[: max(0, 3200 - total)]
            snippets.append(s)
            total += len(s)
            if total >= 3200:
                break
        prompt = PROMPT.format(
            memories="\n---\n".join(snippets), question=question[:500]
        )
        og = self._og
        try:
            input_tokens = self._tok.encode(prompt)
            params = og.GeneratorParams(self._model)
            generator = og.Generator(self._model, params)
            generator.append_tokens(input_tokens)
            n_in = len(input_tokens)
            n = 0
            # eos stop is unreliable here; hard cap the generation length
            while not generator.is_done() and n < max_tokens:
                generator.generate_next_token()
                n += 1
            seq = generator.get_sequence(0)[n_in:]
            text = self._tok.decode(seq)
            del generator
            return _clean(text)
        except Exception:
            time.sleep(1)
            return ""

    # llama-server style lifecycle no-ops (interface symmetry)
    def terminate(self):  # noqa: ANN101
        self.stop()


_IDK = re.compile(r"i don'?t know|i do not know|unknown", re.I)


def _clean(text: str) -> str:
    text = (text or "").strip()
    text = text.split("<|im_end|>")[0]
    # small models ramble after the answer: keep only the first line
    text = text.split("\n")[0]
    text = re.sub(r"^(answer|final answer)\s*[:：]\s*", "", text, flags=re.I)
    return text.strip().strip('"').strip()


def is_idk(ans: str) -> bool:
    a = (ans or "").strip()
    if not a:
        return True
    # only treat it as abstention if the WHOLE reply is a don't-know phrase
    return bool(re.fullmatch(r"(i don'?t know|i do not know)\.?!.*", a, re.I))
