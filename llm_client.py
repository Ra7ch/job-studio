"""Stdlib LLM client for Ollama (native /api/chat) and any OpenAI-compatible server (vLLM, LM Studio).

Tuned specifically for small local 3B-4B models on 4 GB VRAM hardware:
- Constrained JSON output with automatic type coercion + schema self-correction retry.
- `think: false` stops Qwen3-style models from burning minutes on hidden reasoning.
- Static-first prompt ordering + `keep_alive` maximize Ollama KV-cache reuse across calls.
- Lightweight per-call telemetry (prompt_tps, gen_tps, latency_ms, model swaps).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

ACTIONS = [
    "goto",
    "search_web",
    "click",
    "type",
    "scroll",
    "back",
    "extract_emails",
    "fill_form",
    "save_lead",
    "draft_email",
    "pause_for_human",
    "done",
]

ACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thought": {"type": "string"},
        "action": {"type": "string", "enum": ACTIONS},
        "args": {"type": "object"},
    },
    "required": ["thought", "action", "args"],
}

_OLLAMA_CAP_CACHE: dict[str, list[str]] = {}

_TELEM_LOCK = threading.Lock()
_TELEMETRY: dict[str, Any] = {
    "calls": 0,
    "retries": 0,
    "model_swaps": 0,
    "last_model": "",
    "last_prompt_tps": 0.0,
    "last_gen_tps": 0.0,
    "last_latency_ms": 0,
    "last_thinking": "",
    "history": [],
}


def get_telemetry_summary() -> dict[str, Any]:
    with _TELEM_LOCK:
        hist = list(_TELEMETRY["history"][-20:])
        return {
            "calls": _TELEMETRY["calls"],
            "retries": _TELEMETRY["retries"],
            "model_swaps": _TELEMETRY["model_swaps"],
            "last_model": _TELEMETRY["last_model"],
            "last_prompt_tps": _TELEMETRY["last_prompt_tps"],
            "last_gen_tps": _TELEMETRY["last_gen_tps"],
            "last_latency_ms": _TELEMETRY["last_latency_ms"],
            "last_thinking": _TELEMETRY.get("last_thinking", ""),
            "recent": hist,
        }


def reset_telemetry() -> None:
    with _TELEM_LOCK:
        _TELEMETRY.update(
            {
                "calls": 0,
                "retries": 0,
                "model_swaps": 0,
                "last_model": "",
                "last_prompt_tps": 0.0,
                "last_gen_tps": 0.0,
                "last_latency_ms": 0,
                "last_thinking": "",
                "history": [],
            }
        )


def _record_telemetry(
    model: str,
    latency_ms: int,
    prompt_tps: float = 0.0,
    gen_tps: float = 0.0,
    retried: bool = False,
    thinking_text: str = "",
) -> None:
    with _TELEM_LOCK:
        prev = _TELEMETRY["last_model"]
        if prev and prev != model:
            _TELEMETRY["model_swaps"] += 1
        _TELEMETRY["calls"] += 1
        if retried:
            _TELEMETRY["retries"] += 1
        _TELEMETRY["last_model"] = model
        _TELEMETRY["last_latency_ms"] = latency_ms
        if thinking_text:
            _TELEMETRY["last_thinking"] = thinking_text[:600]
        if prompt_tps > 0:
            _TELEMETRY["last_prompt_tps"] = round(prompt_tps, 1)
        if gen_tps > 0:
            _TELEMETRY["last_gen_tps"] = round(gen_tps, 1)
        _TELEMETRY["history"].append(
            {
                "model": model,
                "latency_ms": latency_ms,
                "prompt_tps": round(prompt_tps, 1),
                "gen_tps": round(gen_tps, 1),
                "ts": int(time.time()),
            }
        )
        if len(_TELEMETRY["history"]) > 40:
            _TELEMETRY["history"] = _TELEMETRY["history"][-40:]


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "ollama": {
        "label": "Local Ollama",
        "base_url": "http://localhost:11434/v1",
        "api_key_env": "",
        "models": ["qwen2.5:3b", "qwen2.5:7b", "gemma3:4b"],
        "requires_key": False,
    },
    "openai": {
        "label": "OpenAI (ChatGPT)",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini"],
        "requires_key": True,
    },
    "anthropic": {
        "label": "Anthropic (Claude)",
        "base_url": "https://api.anthropic.com/v1",
        "api_key_env": "ANTHROPIC_API_KEY",
        "models": ["claude-3-5-sonnet-latest", "claude-3-7-sonnet-latest", "claude-3-5-haiku-latest", "claude-sonnet-4-20250514"],
        "requires_key": True,
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key_env": "GEMINI_API_KEY",
        "models": ["gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3-flash-preview", "gemini-3.1-flash-lite-preview"],
        "requires_key": True,
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "models": ["anthropic/claude-3.5-sonnet", "google/gemini-2.5-flash", "openai/gpt-4o-mini", "deepseek/deepseek-chat-v3-0324"],
        "requires_key": True,
    },
    "groq": {
        "label": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "api_key_env": "GROQ_API_KEY",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "qwen/qwen3-32b"],
        "requires_key": True,
    },
    "custom": {
        "label": "Custom / LM Studio / vLLM",
        "base_url": "http://localhost:1234/v1",
        "api_key_env": "LLM_API_KEY",
        "models": [],
        "requires_key": False,
    },
}


def infer_provider(base_url: str = "", explicit_provider: str = "") -> str:
    """Infer AI provider key ('ollama', 'openai', 'anthropic', 'gemini', 'openrouter', 'groq', 'custom')."""
    p = (explicit_provider or "").strip().lower()
    if p in PROVIDER_PRESETS:
        return p
    u = (base_url or "").strip().lower()
    if not u or ":11434" in u or "ollama" in u:
        return "ollama"
    if "anthropic.com" in u:
        return "anthropic"
    if "generativelanguage.googleapis.com" in u or "googleapis.com" in u:
        return "gemini"
    if "api.openai.com" in u:
        return "openai"
    if "openrouter.ai" in u:
        return "openrouter"
    if "api.groq.com" in u:
        return "groq"
    return "custom"


def get_api_key_for_provider(provider: str, explicit_key: str = "") -> str:
    """Resolve API key cleanly from explicit arg or provider-specific environment variables."""
    ek = (explicit_key or "").strip()
    if ek and not (provider != "ollama" and ek.lower() == "ollama"):
        return ek
    preset = PROVIDER_PRESETS.get(provider, {})
    env_var = preset.get("api_key_env", "")
    if env_var:
        v = os.getenv(env_var, "").strip()
        if v:
            return v
    if provider == "gemini":
        v = os.getenv("GOOGLE_API_KEY", "").strip()
        if v:
            return v
    if provider == "ollama":
        return "ollama"
    fallback = os.getenv("LLM_API_KEY", "").strip()
    if fallback and fallback.lower() != "ollama":
        return fallback
    return ""


def resolve_llm_config(
    provider: str = "",
    base_url: str = "",
    api_key: str = "",
    struct_model: str = "",
    writer_model: str = "",
) -> dict[str, Any]:
    """Resolve active LLM provider, base_url, api_key, and model overrides consistently."""
    env_prov = os.getenv("LLM_PROVIDER", "").strip()
    env_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1").strip()
    raw_url = (base_url or "").strip()
    eff_provider = infer_provider(raw_url or env_url, provider or env_prov)
    preset = PROVIDER_PRESETS[eff_provider]

    if raw_url:
        # When caller explicitly switched provider away from what raw_url points to, use the provider preset URL
        if provider and provider.strip().lower() in PROVIDER_PRESETS and infer_provider(raw_url, "") != eff_provider and eff_provider != "custom":
            eff_url = preset["base_url"]
        else:
            eff_url = raw_url
    elif provider and provider.strip().lower() in PROVIDER_PRESETS and eff_provider != "custom":
        # If env LLM_BASE_URL belongs to another provider (e.g. ollama), prefer selected cloud preset URL
        eff_url = preset["base_url"] if infer_provider(env_url, "") != eff_provider else env_url
    else:
        eff_url = env_url or preset["base_url"]

    eff_key = get_api_key_for_provider(eff_provider, api_key)
    return {
        "provider": eff_provider,
        "label": preset["label"],
        "base_url": eff_url.rstrip("/"),
        "api_key": eff_key,
        "requires_key": bool(preset.get("requires_key")),
        "default_models": list(preset.get("models") or []),
        "struct_model": (struct_model or "").strip(),
        "writer_model": (writer_model or "").strip(),
    }


def check_endpoint(base_url: str, api_key: str = "ollama", timeout: int = 8, provider: str = "") -> tuple[bool, list[str], str]:
    eff_provider = infer_provider(base_url, provider)
    preset = PROVIDER_PRESETS.get(eff_provider, {})
    eff_key = get_api_key_for_provider(eff_provider, api_key)
    if preset.get("requires_key") and not eff_key:
        return False, list(preset.get("models") or []), f"Missing {preset.get('api_key_env', 'API key')}"

    url = base_url.rstrip("/") + "/models"
    if eff_provider == "anthropic":
        headers = {
            "x-api-key": eff_key,
            "anthropic-version": "2023-06-01",
            "Accept": "application/json",
        }
    else:
        headers = {"Accept": "application/json"}
        if eff_key:
            headers["Authorization"] = f"Bearer {eff_key}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        models = [m.get("id", "") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
        # Normalize Gemini 'models/gemini-...' prefix cleanly and drop non-chat models (TTS/imagen/embedding)
        if eff_provider == "gemini":
            cleaned = [m.split("/", 1)[-1] if m.startswith("models/") else m for m in models]
            chat_only = [
                m for m in cleaned
                if not any(tag in m.lower() for tag in ("-tts", "-image", "embedding", "imagen", "veo", "-audio-", "aqa", "bison", "gecko"))
            ]
            # Order preferred models first while keeping any additional live models
            pref_order = list(preset.get("models") or [])
            ordered = [m for m in pref_order if m in chat_only] + [m for m in chat_only if m not in pref_order]
            models = ordered or cleaned
        if not models and preset.get("models"):
            models = list(preset["models"])
        return True, models, ""
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        # Some OpenAI-compat servers omit GET /models while chat completions still works
        if exc.code == 404 and eff_provider == "custom" and preset.get("models") is not None:
            return False, [], f"HTTP 404 on /models: {body[:120]}"
        return False, list(preset.get("models") or []), f"HTTP {exc.code}: {body[:180]}"
    except Exception as exc:
        return False, list(preset.get("models") or []), str(exc)


def strip_think_tags(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S | re.I).strip()


def extract_json_object(raw: str) -> dict[str, Any]:
    cleaned = strip_think_tags(raw)
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.S | re.I)
    if fence:
        cleaned = fence.group(1)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = cleaned.find("{")
    if start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(cleaned)):
            ch = cleaned[i]
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if not in_str:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return json.loads(cleaned[start : i + 1])
    raise ValueError(f"Model returned no usable JSON: {raw[:300]!r}")


def _coerce_value(val: Any, spec: dict[str, Any]) -> Any:
    """Fix common small-model type slips (e.g. '8/10' -> 8, list -> string, 'true' -> True)."""
    expected = spec.get("type")
    if expected == "string":
        if isinstance(val, list):
            return ", ".join(str(x).strip() for x in val if str(x).strip())
        if isinstance(val, (int, float, bool)):
            return str(val)
        return val if isinstance(val, str) else ""
    if expected == "integer":
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            return int(round(val))
        if isinstance(val, str):
            m = re.search(r"-?\d+", val)
            if m:
                return int(m.group(0))
        return val
    if expected == "number":
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        if isinstance(val, str):
            m = re.search(r"-?\d+(?:\.\d+)?", val)
            if m:
                return float(m.group(0))
        return val
    if expected == "boolean":
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("true", "yes", "1", "y"):
                return True
            if low in ("false", "no", "0", "n"):
                return False
        if isinstance(val, (int, float)):
            return bool(val)
        return val
    if expected == "array":
        if isinstance(val, list):
            item_spec = spec.get("items") or {}
            if item_spec.get("type") in ("string", "integer", "number", "boolean"):
                return [_coerce_value(x, item_spec) for x in val]
            return val
        if isinstance(val, str):
            parts = [p.strip() for p in re.split(r"[,;\n]+", val) if p.strip()]
            return parts
        if val is None:
            return []
        return [val]
    return val


def coerce_and_validate(obj: dict[str, Any], schema: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """Coerce benign small-model type slips and return (cleaned_obj, validation_errors)."""
    if not isinstance(obj, dict):
        return {}, ["Top-level JSON must be an object"]
    if not isinstance(schema, dict):
        return obj, []

    props = schema.get("properties") or {}
    cleaned = dict(obj)
    errors: list[str] = []

    for key, spec in props.items():
        if key not in cleaned:
            continue
        val = _coerce_value(cleaned[key], spec)
        cleaned[key] = val
        expected = spec.get("type")
        if expected == "string" and not isinstance(val, str):
            errors.append(f"Field '{key}' must be string")
        elif expected == "integer" and (not isinstance(val, int) or isinstance(val, bool)):
            errors.append(f"Field '{key}' must be integer")
        elif expected == "number" and (not isinstance(val, (int, float)) or isinstance(val, bool)):
            errors.append(f"Field '{key}' must be number")
        elif expected == "boolean" and not isinstance(val, bool):
            errors.append(f"Field '{key}' must be boolean")
        elif expected == "array" and not isinstance(val, list):
            errors.append(f"Field '{key}' must be array")
        elif expected == "object" and not isinstance(val, dict):
            errors.append(f"Field '{key}' must be object")

        enum_vals = spec.get("enum")
        if enum_vals and cleaned[key] not in enum_vals:
            # Case-insensitive enum rescue
            matched = next((e for e in enum_vals if str(e).lower() == str(cleaned[key]).lower()), None)
            if matched is not None:
                cleaned[key] = matched
            else:
                errors.append(f"Field '{key}' must be one of {enum_vals}, got {cleaned[key]!r}")

    for req in schema.get("required") or []:
        if req not in cleaned or cleaned[req] is None:
            errors.append(f"Missing required field '{req}'")

    return cleaned, errors


def _is_ollama(base_url: str) -> bool:
    return infer_provider(base_url) == "ollama"


def _is_anthropic(base_url: str) -> bool:
    return infer_provider(base_url) == "anthropic"


def get_ollama_capabilities(base_url: str, model: str, timeout: int = 3) -> list[str]:
    """Query and cache Ollama /api/show capabilities for a model."""
    if not model or not _is_ollama(base_url):
        return []
    host = base_url.split("/v1")[0].rstrip("/")
    cache_key = f"{host}|{model}"
    if cache_key in _OLLAMA_CAP_CACHE:
        return _OLLAMA_CAP_CACHE[cache_key]
    try:
        req = urllib.request.Request(
            host + "/api/show",
            data=json.dumps({"model": model}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace"))
        caps = [str(c).lower() for c in (info.get("capabilities") or [])]
        _OLLAMA_CAP_CACHE[cache_key] = caps
        return caps
    except Exception:
        return []


def model_supports_thinking(base_url: str, model: str) -> bool:
    """Return True if the model supports native Ollama `think: true`."""
    caps = get_ollama_capabilities(base_url, model)
    if caps:
        return "thinking" in caps
    low = (model or "").lower()
    return any(k in low for k in ("qwen3", "deepseek-r1", "bonsai-2", "mimo", "gpt-oss", "qwq"))


def chat_json(
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    api_key: str = "ollama",
    temperature: float = 0.2,
    timeout: int = 0,
    json_schema: dict[str, Any] | None = None,
    max_tokens: int = 400,
    num_ctx: int = 0,
    think: bool = False,
) -> tuple[dict[str, Any], str]:
    """Return (parsed_and_coerced_json, raw_text). Performs automatic schema self-correction on retry."""
    timeout = timeout or int(os.getenv("LLM_TIMEOUT", "420"))
    num_ctx = num_ctx or int(os.getenv("LLM_NUM_CTX", "4096"))
    work_messages = [dict(m) for m in messages]
    last_exc: Exception | None = None

    for attempt in range(2):
        t0 = time.perf_counter()
        try:
            thinking_trace = ""
            if _is_anthropic(base_url):
                raw_obj, content, p_tps, g_tps, thinking_trace = _anthropic_call(
                    base_url, model, work_messages, api_key, temperature, timeout, json_schema, max_tokens, think=think
                )
            elif _is_ollama(base_url):
                raw_obj, content, p_tps, g_tps, thinking_trace = _ollama_call(
                    base_url, model, work_messages, temperature, timeout, json_schema, max_tokens, num_ctx, think=think
                )
            else:
                raw_obj, content, p_tps, g_tps = _openai_call(
                    base_url, model, work_messages, api_key, temperature, timeout, json_schema, max_tokens
                )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            cleaned, val_errors = coerce_and_validate(raw_obj, json_schema)
            trace_summary = thinking_trace or str(cleaned.get("thought") or cleaned.get("reasoning") or "")
            _record_telemetry(model, latency_ms, p_tps, g_tps, retried=(attempt > 0), thinking_text=trace_summary)
            if not val_errors:
                return cleaned, content

            # Self-correction retry with compact error feedback
            err_msg = "; ".join(val_errors[:4])
            if attempt == 0:
                req_keys = list((json_schema or {}).get("required") or [])
                work_messages.append({"role": "assistant", "content": content[:500]})
                work_messages.append(
                    {
                        "role": "user",
                        "content": f"Your previous JSON failed validation ({err_msg}). Return ONLY a valid JSON object containing required keys: {req_keys}.",
                    }
                )
                continue
            # On final attempt, return coerced object if it still has partial usable data unless totally empty
            if cleaned:
                return cleaned, content
            raise ValueError(f"JSON schema validation failed: {err_msg}")

        except (urllib.error.URLError, TimeoutError, ValueError, RuntimeError) as exc:
            last_exc = exc
            if isinstance(exc, RuntimeError) and "404" in str(exc):
                break
            if attempt == 0 and isinstance(exc, ValueError):
                work_messages.append(
                    {
                        "role": "user",
                        "content": "Return ONLY a single valid JSON object (no markdown fences, no commentary).",
                    }
                )
            time.sleep(0.8)
    raise RuntimeError(f"LLM call failed: {last_exc}")


def _ollama_call(base_url, model, messages, temperature, timeout, json_schema, max_tokens, num_ctx, think: bool = False):
    host = base_url.split("/v1")[0].rstrip("/")
    use_think = bool(think) and model_supports_thinking(base_url, model)

    # Keep GBNF grammar strictly for tiny flat 3-key enum schemas; avoid combining strict format with native `think: true`
    no_think_fmt: Any = "json"
    if isinstance(json_schema, dict) and len(json_schema.get("properties", {})) <= 3 and "action" in json_schema.get("properties", {}):
        no_think_fmt = json_schema

    think_cap = max(1024, min(6144, int(os.getenv("LLM_THINK_MAX_TOKENS", "3072"))))
    eff_predict = min(max(max_tokens * 3, 2048), think_cap)

    def _build_payload(with_think: bool) -> dict[str, Any]:
        pl: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "think": with_think,
            "keep_alive": os.getenv("LLM_KEEP_ALIVE", "30m"),
            "options": {
                "temperature": temperature,
                "num_ctx": num_ctx,
                "num_predict": eff_predict if with_think else max_tokens,
                "repeat_penalty": 1.12 if with_think else 1.08,
                "repeat_last_n": 128 if with_think else 64,
            },
        }
        if not with_think and no_think_fmt is not None:
            pl["format"] = no_think_fmt
        return pl

    data = None
    try:
        req = urllib.request.Request(
            host + "/api/chat",
            data=json.dumps(_build_payload(use_think)).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        # Graceful fallback if a model rejects native `think: true`
        if use_think and exc.code == 400 and "think" in body.lower():
            req2 = urllib.request.Request(
                host + "/api/chat",
                data=json.dumps(_build_payload(False)).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                data = json.loads(resp2.read().decode("utf-8", errors="replace"))
        else:
            raise RuntimeError(f"Ollama HTTP {exc.code}: {body[:300]}") from exc

    msg = (data or {}).get("message") or {}
    thinking_trace = str(msg.get("thinking") or "").strip()
    content = (msg.get("content") or "").strip() or thinking_trace

    prompt_tps = 0.0
    gen_tps = 0.0
    pe_count = (data or {}).get("prompt_eval_count") or 0
    pe_dur = (data or {}).get("prompt_eval_duration") or 0
    e_count = (data or {}).get("eval_count") or 0
    e_dur = (data or {}).get("eval_duration") or 0
    if pe_count and pe_dur > 0:
        prompt_tps = pe_count / (pe_dur / 1e9)
    if e_count and e_dur > 0:
        gen_tps = e_count / (e_dur / 1e9)

    return extract_json_object(content), content, prompt_tps, gen_tps, thinking_trace


def _anthropic_call(base_url, model, messages, api_key, temperature, timeout, json_schema, max_tokens, think: bool = False):
    eff_key = get_api_key_for_provider("anthropic", api_key)
    if not eff_key:
        raise RuntimeError("Missing ANTHROPIC_API_KEY. Set it in Studio & Credentials (.env).")

    sys_parts = [str(m.get("content") or "") for m in messages if m.get("role") == "system" and str(m.get("content") or "").strip()]
    conv_msgs = [
        {"role": "assistant" if m.get("role") == "assistant" else "user", "content": str(m.get("content") or "")}
        for m in messages
        if m.get("role") != "system"
    ]
    if not conv_msgs:
        conv_msgs = [{"role": "user", "content": "Respond cleanly in valid JSON."}]
    sys_parts.append("Return ONLY a single raw JSON object (no markdown fences or commentary outside JSON).")
    system_text = "\n\n".join(sys_parts).strip()

    low_m = (model or "").lower()
    use_think = bool(think) and any(k in low_m for k in ("3-7", "sonnet-4", "opus-4", "haiku-4"))

    def _build_pl(with_think: bool) -> dict[str, Any]:
        pl: dict[str, Any] = {
            "model": model,
            "system": system_text,
            "messages": conv_msgs,
            "max_tokens": max(max_tokens * 2, 3072) if with_think else max(max_tokens, 800),
            "temperature": 1 if with_think else temperature,
        }
        if with_think:
            pl["thinking"] = {"type": "enabled", "budget_tokens": 2048}
        return pl

    url = base_url.rstrip("/") + "/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": eff_key,
        "anthropic-version": "2023-06-01",
    }
    try:
        req = urllib.request.Request(url, data=json.dumps(_build_pl(use_think)).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if use_think and exc.code == 400:
            req2 = urllib.request.Request(url, data=json.dumps(_build_pl(False)).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                data = json.loads(resp2.read().decode("utf-8", errors="replace"))
        else:
            raise RuntimeError(f"Anthropic HTTP {exc.code}: {body[:300]}") from exc

    thinking_blocks: list[str] = []
    text_blocks: list[str] = []
    for blk in data.get("content") or []:
        if not isinstance(blk, dict):
            continue
        if blk.get("type") == "thinking":
            thinking_blocks.append(str(blk.get("thinking") or ""))
        elif blk.get("type") == "text":
            text_blocks.append(str(blk.get("text") or ""))
    thinking_trace = "\n".join(thinking_blocks).strip()
    content = "\n".join(text_blocks).strip() or thinking_trace
    return extract_json_object(content), content, 0.0, 0.0, thinking_trace


def _openai_call(base_url, model, messages, api_key, temperature, timeout, json_schema, max_tokens):
    eff_provider = infer_provider(base_url)
    eff_key = get_api_key_for_provider(eff_provider, api_key) or api_key or "ollama"
    low_m = (model or "").lower()
    is_reasoning = eff_provider == "openai" and bool(re.match(r"^(?:o1|o3|o4|gpt-5)", low_m))

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if is_reasoning:
        payload["max_completion_tokens"] = max(max_tokens * 3, 2400)
    else:
        payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens

    if json_schema and eff_provider in ("openai", "custom"):
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "result", "strict": True, "schema": json_schema},
        }
    else:
        payload["response_format"] = {"type": "json_object"}

    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {eff_key}"}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        # Graceful fallback when providers (Gemini OpenAI-compat / Groq / older LM Studio) reject response_format
        if exc.code in (400, 422):
            if isinstance(payload.get("response_format"), dict) and payload["response_format"].get("type") == "json_schema":
                payload["response_format"] = {"type": "json_object"}
            else:
                payload.pop("response_format", None)
            req2 = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                data = json.loads(resp2.read().decode("utf-8", errors="replace"))
        else:
            raise RuntimeError(f"LLM HTTP {exc.code}: {body[:300]}") from exc
    msg = data["choices"][0]["message"]
    content = (msg.get("content") or "").strip() or str(msg.get("reasoning") or msg.get("reasoning_content") or "")
    return extract_json_object(content), content, 0.0, 0.0


class LLM:
    """Small convenience wrapper bound to one endpoint + model."""

    def __init__(self, base_url: str, model: str, api_key: str = "ollama"):
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.last_thinking: str = ""

    def ask(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        max_tokens: int = 300,
        temperature: float = 0.2,
        static_prefix: str = "",
        num_ctx: int | None = None,
        timeout: int | None = None,
        think: bool = False,
    ) -> dict[str, Any]:
        sys_content = f"{static_prefix}\n\n{system}".strip() if static_prefix else system
        # Give thinking models generous context so reasoning finishes cleanly before emitting JSON
        eff_ctx = num_ctx
        if eff_ctx is None:
            env_ctx = os.getenv("LLM_NUM_CTX", "").strip()
            if env_ctx.isdigit():
                eff_ctx = int(env_ctx)
            elif think:
                eff_ctx = 4096
            elif any(k in self.model.lower() for k in ("gemma3:4b", ":4b", ":7b", ":8b")):
                eff_ctx = 3072
            else:
                eff_ctx = 4096
        kwargs: dict[str, Any] = {
            "api_key": self.api_key,
            "temperature": temperature,
            "json_schema": schema,
            "max_tokens": max_tokens,
            "num_ctx": eff_ctx,
            "think": think,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
        parsed, _ = chat_json(
            self.base_url,
            self.model,
            [{"role": "system", "content": sys_content}, {"role": "user", "content": user}],
            **kwargs,
        )
        telem_think = get_telemetry_summary().get("last_thinking", "")
        self.last_thinking = str(parsed.get("thought") or parsed.get("reasoning") or telem_think or "").strip()
        return parsed
