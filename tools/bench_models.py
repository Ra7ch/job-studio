"""Benchmark local Ollama models: prompt-processing and generation speed + JSON obedience.

Usage: python tools/bench_models.py [model1 model2 ...]
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request

HOST = "http://127.0.0.1:11434"
PROMPT = (
    "Job post:\nAcme | Backend Engineer (Python, Django, PostgreSQL) | REMOTE (EU) | jobs@acme.io\n"
    "We build logistics software. Looking for 3+ years Python.\n\n"
    "Candidate skills: Python, Django, FastAPI, PostgreSQL, Docker, Next.js. Location: Morocco (UTC).\n\n"
    "Rate fit from 0 to 10 and give a one-sentence reason. Reply as JSON."
)
SCHEMA = {
    "type": "object",
    "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
    "required": ["score", "reason"],
}


def bench(model: str) -> None:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": False,
        "think": False,
        "format": SCHEMA,
        "keep_alive": "10m",
        "options": {"temperature": 0.1, "num_ctx": 4096, "num_predict": 120},
    }
    req = urllib.request.Request(
        HOST + "/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            d = json.loads(r.read().decode())
    except Exception as exc:
        print(f"{model:45s} ERROR {exc}")
        return
    wall = time.time() - t0
    pe = d.get("prompt_eval_count", 0)
    pd = (d.get("prompt_eval_duration", 0) or 1) / 1e9
    ec = d.get("eval_count", 0)
    ed = (d.get("eval_duration", 0) or 1) / 1e9
    ld = (d.get("load_duration", 0) or 0) / 1e9
    content = (d.get("message") or {}).get("content", "")
    try:
        json.loads(content)
        ok = "JSON-OK"
    except Exception:
        ok = "JSON-BAD"
    print(
        f"{model:45s} wall={wall:6.1f}s load={ld:5.1f}s prompt={pe}tok@{pe/pd:6.1f}t/s "
        f"gen={ec}tok@{ec/ed:5.1f}t/s {ok} {content[:90]!r}"
    )


if __name__ == "__main__":
    models = sys.argv[1:] or ["qwen2.5:3b", "Qwen3-VL:2B", "gemma3:4b", "Qwen3-VL:4b"]
    for m in models:
        bench(m)
