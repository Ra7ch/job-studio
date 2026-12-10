"""Local model router & 2-stage batching helper for 4 GB VRAM Ollama setups.

Why this exists:
- Swapping models between every job wastes 15-30s per reload on 4 GB VRAM.
- Q4_K_M 3B models (e.g. qwen2.5:3b) excel at fast, reliable JSON scoring & form mapping.
- Q4_K_M 4B prose models (e.g. gemma3:4b) write stronger humanized emails, cover letters, and CV bullets.
- Q2_0 models (e.g. bonsai-2:4b) are very fast but prone to subtle JSON drift; Qwen3-VL thinking models
  should be avoided for pure JSON calls and reserved only for optional screenshot fallback.

In `batched` mode (default), Stage 1 runs all discovery/scoring/mapping with `struct_model` hot in VRAM,
and Stage 2 runs all writing/tailoring/humanizing with `writer_model` hot in VRAM (at most 1 swap/run).
In `single` mode, `struct_model` (or the user's explicit model) handles everything with 0 swaps.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from hardware_probe import detect_hardware_profile
from llm_client import LLM, PROVIDER_PRESETS, check_endpoint, get_api_key_for_provider, infer_provider

# Preference ladders ordered so higher tiers use 7B-14B models and 4 GB laptops stay fast on <=3B
STRUCTURED_PREFERENCE = [
    "qwen2.5:14b",
    "qwen2.5:7b",
    "qwen2.5:3b",
    "qwen2.5:1.5b",
    "llama3.2:3b",
    "mistral:7b",
    "gemma3:4b",
]

WRITER_PREFERENCE = [
    "gemma3:12b",
    "qwen2.5:14b",
    "qwen2.5:7b",
    "qwen2.5:3b",
    "llama3.2:3b",
    "gemma3:4b",
    "mimo-v2.6:latest",
]

VISION_PREFERENCE = [
    "gemma3:4b",
    "Qwen3-VL:4b",
    "Qwen3-VL:2B",
    "qwen3-vl:4b",
    "qwen3-vl:2b",
]

_SHOW_CACHE: dict[str, dict[str, Any]] = {}


def inspect_ollama_models(base_url: str, timeout: int = 5) -> list[dict[str, Any]]:
    """Query Ollama /api/tags (and lightly enrich with quantization/size) without blocking."""
    host = base_url.split("/v1")[0].rstrip("/")
    models_out: list[dict[str, Any]] = []
    try:
        req = urllib.request.Request(host + "/api/tags", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        for m in data.get("models") or []:
            name = m.get("name") or ""
            details = m.get("details") or {}
            size_gb = round((m.get("size") or 0) / (1024**3), 2)
            quant = details.get("quantization_level") or ""
            family = details.get("family") or ""
            param_size = details.get("parameter_size") or ""
            low = name.lower()
            is_vl = "vl" in low or "vision" in low
            is_q2 = "q2" in quant.lower()
            recommended_role = "general"
            if "qwen3-vl" in low or is_vl:
                recommended_role = "vision_only"
            elif is_q2 or "bonsai" in low:
                recommended_role = "fast_q2"
            elif "atlas" in low:
                recommended_role = "multilingual_chat"
            elif "gemma3" in low and size_gb <= 4.5:
                recommended_role = "writer"
            elif ("qwen2.5" in low or "llama3.2" in low or "qwen3" in low) and size_gb <= 4.5:
                recommended_role = "structured"
            elif size_gb > 4.5:
                recommended_role = "heavy_cpu_spill"
            supports_think = any(k in low for k in ("qwen3", "deepseek-r1", "bonsai-2", "mimo", "gpt-oss", "qwq", "thinking"))
            models_out.append(
                {
                    "name": name,
                    "size_gb": size_gb,
                    "quant": quant,
                    "family": family,
                    "parameter_size": param_size,
                    "is_vision": is_vl or ("gemma3" in low),
                    "supports_thinking": supports_think,
                    "recommended_role": recommended_role,
                }
            )
    except Exception:
        ok, names, _ = check_endpoint(base_url)
        if ok:
            for name in names:
                models_out.append({"name": name, "size_gb": 0, "quant": "", "family": "", "parameter_size": "", "is_vision": False, "recommended_role": "general"})
    return models_out


def _pick_from_ladder(available: list[str], ladder: list[str], fallback: str = "") -> str:
    by_lower = {m.lower(): m for m in available}
    for pref in ladder:
        if pref.lower() in by_lower:
            return by_lower[pref.lower()]
    # Substring match fallback
    for pref in ladder:
        prefix = pref.split(":")[0].lower()
        for m in available:
            if prefix in m.lower() and "vl" not in m.lower():
                return m
    # Avoid Qwen3-VL for JSON tasks if any other model exists
    non_vl = [m for m in available if "qwen3-vl" not in m.lower() and "atlas" not in m.lower()]
    if non_vl:
        return non_vl[0]
    return fallback or (available[0] if available else os.getenv("LLM_MODEL", "qwen2.5:3b"))


def detect_recommended_models(
    base_url: str,
    available_models: list[str] | None = None,
    hardware: dict[str, Any] | None = None,
    provider: str = "",
    api_key: str = "",
) -> dict[str, Any]:
    """Return hardware- or cloud-aware recommended struct_model, writer_model, vision_model, and mode."""
    hw = hardware or detect_hardware_profile()
    eff_prov = infer_provider(base_url, provider)
    if eff_prov != "ollama":
        preset = PROVIDER_PRESETS.get(eff_prov, {})
        names = list(available_models) if available_models is not None else check_endpoint(base_url, api_key=api_key, provider=eff_prov)[1]
        if not names:
            names = list(preset.get("models") or [])
        pref_list = list(preset.get("models") or [])
        default_m = (pref_list or names or [""])[0]
        struct_m = _pick_from_ladder(names, pref_list, default_m) if pref_list else (names[0] if names else default_m)
        writer_candidates = [m for m in pref_list if m in names and m != struct_m]
        if writer_candidates and eff_prov in ("anthropic", "openai", "gemini"):
            writer_m = writer_candidates[0]
        elif len(names) > 1 and eff_prov in ("anthropic", "openai", "gemini"):
            writer_m = next((m for m in names if m != struct_m), struct_m)
        else:
            writer_m = struct_m
        infos = [
            {
                "name": n,
                "size_gb": 0,
                "quant": "cloud",
                "family": eff_prov,
                "parameter_size": "",
                "is_vision": True,
                "supports_thinking": any(k in n.lower() for k in ("3-7", "sonnet-4", "opus-4", "gemini-2.5", "o1", "o3", "o4", "r1", "thinking")),
                "recommended_role": "cloud",
            }
            for n in names
        ]
        return {
            "struct_model": struct_m,
            "writer_model": writer_m,
            "vision_model": struct_m,
            "recommended_mode": "batched" if writer_m != struct_m else "single",
            "recommended_num_ctx": 8192,
            "hardware": hw,
            "models_info": infos,
        }

    tier = int(hw.get("tier", 1))
    eff_vram = float(hw.get("effective_vram_gb") or 0.0)
    infos = inspect_ollama_models(base_url) if available_models is None else []
    if infos and eff_vram > 0:
        for m in infos:
            if m.get("size_gb") and float(m["size_gb"]) > max(eff_vram * 0.92, 4.5):
                m["recommended_role"] = "heavy_cpu_spill"
            elif m.get("recommended_role") == "heavy_cpu_spill" and float(m.get("size_gb") or 0) <= eff_vram * 0.85:
                m["recommended_role"] = "general"
    names = available_models if available_models is not None else [m["name"] for m in infos]

    # Filter out oversized models that would spill onto CPU for this machine's tier
    if tier == 0:
        safe_names = [m for m in names if not any(k in m.lower() for k in (":7b", ":8b", ":12b", ":14b", ":32b", ":70b", "4b"))]
        struct_ladder = ["qwen2.5:1.5b", "llama3.2:1b", "qwen2.5:3b"]
        writer_ladder = ["qwen2.5:1.5b", "llama3.2:1b", "qwen2.5:3b"]
    elif tier == 1:
        safe_names = [m for m in names if not any(k in m.lower() for k in (":7b", ":8b", ":12b", ":14b", ":32b", ":70b", "gemma3:4b", "bonsai"))]
        struct_ladder = ["qwen2.5:3b", "qwen3:1.7b", "llama3.2:3b", "qwen2.5:1.5b"]
        writer_ladder = ["qwen2.5:3b", "qwen3:1.7b", "llama3.2:3b", "qwen2.5:1.5b"]
    elif tier == 2:
        safe_names = [m for m in names if not any(k in m.lower() for k in (":14b", ":32b", ":70b"))]
        struct_ladder = ["qwen2.5:7b", "qwen2.5:3b", "mistral:7b", "llama3.2:3b"]
        writer_ladder = ["gemma3:4b", "qwen2.5:7b", "qwen2.5:3b"]
    else:
        safe_names = list(names)
        struct_ladder = STRUCTURED_PREFERENCE
        writer_ladder = WRITER_PREFERENCE

    pool = safe_names if safe_names else names
    struct_m = _pick_from_ladder(pool, struct_ladder, fallback=os.getenv("LLM_STRUCT_MODEL") or hw.get("recommended_struct_model", "qwen2.5:3b"))
    writer_m = _pick_from_ladder(pool, writer_ladder, fallback=os.getenv("LLM_WRITER_MODEL") or hw.get("recommended_writer_model", struct_m))
    vision_m = _pick_from_ladder(names, VISION_PREFERENCE, fallback="")
    return {
        "struct_model": struct_m,
        "writer_model": writer_m,
        "vision_model": vision_m,
        "recommended_mode": hw.get("recommended_mode", "single" if tier <= 1 else "batched"),
        "recommended_num_ctx": int(hw.get("recommended_num_ctx", 2560)),
        "hardware": hw,
        "models_info": infos,
    }


class ModelRouter:
    """Routes structured vs writing LLM calls according to `batched` or `single` mode."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "ollama",
        mode: str = "",
        struct_model: str = "",
        writer_model: str = "",
        available_models: list[str] | None = None,
        hardware: dict[str, Any] | None = None,
        provider: str = "",
    ):
        self.provider = infer_provider(base_url, provider)
        self.base_url = base_url
        self.api_key = get_api_key_for_provider(self.provider, api_key) or api_key
        rec = detect_recommended_models(base_url, available_models=available_models, hardware=hardware, provider=self.provider, api_key=self.api_key)
        default_mode = str(rec.get("recommended_mode") or "single")
        self.mode = (mode or os.getenv("LLM_MODEL_MODE", "") or default_mode).strip().lower()
        if self.mode not in ("batched", "single"):
            self.mode = default_mode

        env_struct = os.getenv("LLM_STRUCT_MODEL", "").strip()
        env_writer = os.getenv("LLM_WRITER_MODEL", "").strip()

        if self.provider != "ollama":
            self.struct_model = struct_model.strip() or rec["struct_model"] or env_struct
        else:
            self.struct_model = struct_model.strip() or env_struct or rec["struct_model"]
        if self.mode == "single":
            self.writer_model = self.struct_model
        else:
            if self.provider != "ollama":
                self.writer_model = writer_model.strip() or rec["writer_model"] or env_writer or self.struct_model
            else:
                self.writer_model = writer_model.strip() or env_writer or rec["writer_model"]
        self.vision_model = rec.get("vision_model", "")
        self.hardware = rec.get("hardware") or {}

    def for_structured(self) -> LLM:
        return LLM(self.base_url, self.struct_model, self.api_key)

    def for_writing(self) -> LLM:
        target = self.struct_model if self.mode == "single" else self.writer_model
        return LLM(self.base_url, target, self.api_key)

    def describe(self) -> dict[str, str]:
        return {
            "provider": self.provider,
            "mode": self.mode,
            "struct_model": self.struct_model,
            "writer_model": self.writer_model if self.mode == "batched" else self.struct_model,
            "vision_model": self.vision_model,
        }
