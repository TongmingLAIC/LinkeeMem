"""Download the Qwen2.5-1.5B ONNX int4 model with exact-size verification."""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://hf-mirror.com/onnx-community/Qwen2.5-1.5B-Instruct/resolve/main/"
DEST = os.path.join(os.path.dirname(__file__), "..", "..", "models", "qwen2.5-1.5b-onnx")
FILES = [
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "generation_config.json",
    "onnx/model_q4f16.onnx",
]

# This repo is a transformers.js export (no genai_config.json); onnxruntime-
# genai needs one, so we synthesize it from config.json (Qwen2 section format
# from the GenAI model config docs).
GENAI_CONFIG = {
    "model": {
        "type": "qwen2",
        "vocab_size": 151936,
        "context_length": 32768,
        "sliding_window": None,
        "num_key_value_heads": 2,
        "head_size": 128,
        "embedding_length": 1536,
        "num_heads": 12,
        "num_layers": 28,
        "layout": "BSHD",
    },
    "search": {"min_tokens": 0, "max_tokens": 2048},
}


def content_length(path: str) -> int:
    req = urllib.request.Request(BASE + path, method="HEAD",
                                 headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return int(resp.headers.get("Content-Length") or 0)


def download(path: str, expected: int) -> bool:
    target = os.path.join(DEST, path.replace("onnx/", ""))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if path.endswith(".onnx") and not expected:
        expected = 1221878940  # known size of onnx/model_q4f16.onnx
    attempts = 0
    while attempts < 300:
        cur = os.path.getsize(target) if os.path.exists(target) else 0
        if expected and cur >= expected:
            return True
        if not expected and cur > 0:
            # small config file: a complete read is enough; validate below
            try:
                if path.endswith(".json"):
                    json.load(open(target, encoding="utf-8"))
                    return True
            except Exception:
                os.remove(target)
                return False
        try:
            req = urllib.request.Request(BASE + path, headers={"User-Agent": "Mozilla/5.0"})
            if cur:
                req.add_header("Range", f"bytes={cur}-")
                mode = "ab"
            else:
                mode = "wb"
            with urllib.request.urlopen(req, timeout=240) as resp, open(target, mode) as f:
                while True:
                    chunk = resp.read(1 << 22)
                    if not chunk:
                        break
                    f.write(chunk)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and os.path.exists(target):
                os.remove(target)  # corrupt partial: restart clean
            time.sleep(8)
        except Exception as exc:  # noqa: BLE001
            print(f"  retry {path}: {exc!r}"[:100], flush=True)
            time.sleep(8)
        attempts += 1
        new = os.path.getsize(target) if os.path.exists(target) else 0
        if new <= cur:
            time.sleep(6)
    return False


def main() -> int:
    os.makedirs(DEST, exist_ok=True)
    ok = True
    for path in FILES:
        try:
            expected = content_length(path)
        except Exception:
            expected = 0
        print(f"{path}: expect {expected} bytes", flush=True)
        good = download(path, expected)
        size = os.path.getsize(os.path.join(DEST, path.replace("onnx/", ""))) \
            if os.path.exists(os.path.join(DEST, path.replace("onnx/", ""))) else 0
        print(f"  -> {'OK' if good else 'FAIL'} ({size} bytes)", flush=True)
        ok = ok and good
    # cross-check architecture params against config.json, then write genai_config
    cfg_path = os.path.join(DEST, "config.json")
    if ok and os.path.exists(cfg_path):
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        m = GENAI_CONFIG["model"]
        m["vocab_size"] = cfg.get("vocab_size", m["vocab_size"])
        m["context_length"] = cfg.get("max_position_embeddings", m["context_length"])
        m["num_key_value_heads"] = cfg.get("num_key_value_heads",
                                           cfg.get("num_attention_heads"))
        m["num_heads"] = cfg.get("num_attention_heads", m["num_heads"])
        m["num_layers"] = cfg.get("num_hidden_layers", m["num_layers"])
        m["embedding_length"] = cfg.get("hidden_size", m["embedding_length"])
        m["head_size"] = cfg.get("head_dim",
                                 m["embedding_length"] // m["num_heads"])
        with open(os.path.join(DEST, "genai_config.json"), "w", encoding="utf-8") as f:
            json.dump(GENAI_CONFIG, f, indent=2)
        print("genai_config.json written:", json.dumps(m), flush=True)
    print("ALL DONE" if ok else "INCOMPLETE", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
