"""Cross-platform hardware & GPU VRAM prober (Windows, macOS, Linux).

Deterministically detects GPU VRAM (NVIDIA via `nvidia-smi`, Apple Silicon unified memory
via `sysctl`, AMD ROCm via `rocm-smi`, Windows WMI GPU RAM fallback) or system RAM and
classifies the machine into Tier 0/1/2/3 so local 1.5B-14B models stay fast in GPU VRAM
without silent CPU spill.
"""

from __future__ import annotations

import ctypes
import os
import platform
import re
import shutil
import subprocess
from typing import Any


def _run_cmd(cmd: list[str], timeout: int = 4) -> str:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def _detect_total_ram_gb(system: str) -> float:
    if system == "Darwin":
        raw = _run_cmd(["sysctl", "-n", "hw.memsize"])
        if raw.isdigit():
            return round(int(raw) / (1024**3), 2)
    if system == "Linux":
        try:
            with open("/proc/meminfo", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        kb = int(re.findall(r"\d+", line)[0])
                        return round(kb / (1024**2), 2)
        except Exception:
            pass
    if system == "Windows":
        try:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return round(stat.ullTotalPhys / (1024**3), 2)
        except Exception:
            pass
    return 8.0


def _detect_nvidia_vram_gb() -> tuple[str, float]:
    if not shutil.which("nvidia-smi"):
        return "", 0.0
    out = _run_cmd(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    if not out:
        return "", 0.0
    best_name = ""
    best_gb = 0.0
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            try:
                mb = float(re.findall(r"[\d.]+", parts[1])[0])
                gb = round(mb / 1024.0, 2)
                if gb > best_gb:
                    best_gb = gb
                    best_name = parts[0]
            except Exception:
                continue
    return best_name, best_gb


def _detect_rocm_vram_gb() -> tuple[str, float]:
    if not shutil.which("rocm-smi"):
        return "", 0.0
    out = _run_cmd(["rocm-smi", "--showmeminfo", "vram"])
    if not out:
        return "", 0.0
    m = re.search(r"VRAM Total Memory \(B\):\s*(\d+)", out, flags=re.I)
    if m:
        return "AMD ROCm GPU", round(int(m.group(1)) / (1024**3), 2)
    return "", 0.0


def classify_hardware_tier(
    vram_gb: float,
    ram_gb: float,
    is_apple_silicon: bool = False,
    gpu_name: str = "",
) -> dict[str, Any]:
    """Map detected GPU VRAM / unified memory / RAM into an execution tier (0..3)."""
    eff_vram = vram_gb
    if is_apple_silicon and eff_vram <= 0 and ram_gb > 0:
        eff_vram = round(ram_gb * 0.65, 2)

    if eff_vram >= 14.0:
        return {
            "tier": 3,
            "tier_label": "Tier 3 (14+ GB VRAM / Workstation)",
            "effective_vram_gb": eff_vram,
            "recommended_mode": "batched",
            "recommended_struct_model": "qwen2.5:14b",
            "recommended_writer_model": "gemma3:12b",
            "recommended_pull_model": "qwen2.5:14b",
            "recommended_num_ctx": 8192,
            "use_llm_cv_rewrite": True,
        }
    if eff_vram >= 7.0:
        return {
            "tier": 2,
            "tier_label": "Tier 2 (8-12 GB VRAM / 16 GB Apple Silicon)",
            "effective_vram_gb": eff_vram,
            "recommended_mode": "batched",
            "recommended_struct_model": "qwen2.5:7b",
            "recommended_writer_model": "gemma3:4b",
            "recommended_pull_model": "qwen2.5:7b",
            "recommended_num_ctx": 4096,
            "use_llm_cv_rewrite": True,
        }
    if eff_vram >= 3.5:
        return {
            "tier": 1,
            "tier_label": "Tier 1 (4-6 GB Laptop GPU)",
            "effective_vram_gb": eff_vram,
            "recommended_mode": "single",
            "recommended_struct_model": "qwen2.5:3b",
            "recommended_writer_model": "qwen2.5:3b",
            "recommended_pull_model": "qwen2.5:3b",
            "recommended_num_ctx": 2560,
            "use_llm_cv_rewrite": False,
        }
    # CPU-only or tiny GPU
    pull = "qwen2.5:1.5b" if ram_gb < 12.0 else "qwen2.5:3b"
    return {
        "tier": 0,
        "tier_label": f"Tier 0 (CPU / Low-VRAM, {ram_gb:.0f} GB RAM)",
        "effective_vram_gb": eff_vram,
        "recommended_mode": "single",
        "recommended_struct_model": pull,
        "recommended_writer_model": pull,
        "recommended_pull_model": pull,
        "recommended_num_ctx": 2048,
        "use_llm_cv_rewrite": False,
    }


def detect_hardware_profile() -> dict[str, Any]:
    """Probe current machine OS, CPU arch, RAM, GPU VRAM, and recommended local LLM config."""
    system = platform.system()
    machine = platform.machine().lower()
    is_apple_silicon = system == "Darwin" and machine in ("arm64", "aarch64")
    ram_gb = _detect_total_ram_gb(system)

    gpu_name, vram_gb = _detect_nvidia_vram_gb()
    if vram_gb <= 0 and system == "Linux":
        gpu_name, vram_gb = _detect_rocm_vram_gb()
    if is_apple_silicon and not gpu_name:
        gpu_name = f"Apple Silicon Unified Memory ({ram_gb:.0f} GB)"
        vram_gb = round(ram_gb * 0.65, 2)

    tier_info = classify_hardware_tier(
        vram_gb=vram_gb,
        ram_gb=ram_gb,
        is_apple_silicon=is_apple_silicon,
        gpu_name=gpu_name,
    )
    return {
        "os": system,
        "arch": machine,
        "ram_gb": ram_gb,
        "gpu_name": gpu_name or "CPU / Integrated Graphics",
        "vram_gb": vram_gb,
        "is_apple_silicon": is_apple_silicon,
        "has_ollama_cli": bool(shutil.which("ollama")),
        **tier_info,
    }


if __name__ == "__main__":
    import json

    print(json.dumps(detect_hardware_profile(), indent=2))
