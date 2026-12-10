"""Cross-platform environment & local-LLM health check (`python scripts/doctor.py`)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from browser_launcher import detect_installed_browsers  # noqa: E402
from email_outreach import verify_domain_mx  # noqa: E402
from gmail_draft_tool import get_email_draft_mode  # noqa: E402
from hardware_probe import detect_hardware_profile  # noqa: E402
from llm_client import check_endpoint, chat_json, get_telemetry_summary, resolve_llm_config  # noqa: E402
from model_router import detect_recommended_models  # noqa: E402
from profile_store import get_data_dir, load_env_file, load_manifest, load_profile  # noqa: E402
from storage import get_store  # noqa: E402

load_env_file()


def main() -> int:
    print("=== Local Browser Agent Doctor ===", flush=True)
    ok_all = True

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 10)
    print(f"[{'OK' if py_ok else 'FAIL'}] Python: {py_ver} ({sys.executable})")
    if not py_ok:
        ok_all = False

    hw = detect_hardware_profile()
    print(f"[INFO] OS / Arch: {hw['os']} / {hw['arch']} | RAM: {hw['ram_gb']} GB")
    print(f"[INFO] GPU: {hw['gpu_name']} | VRAM: {hw['vram_gb']} GB -> {hw['tier_label']}")
    print(f"[INFO] Recommended Config: mode={hw['recommended_mode']} | model={hw['recommended_pull_model']} | num_ctx={hw['recommended_num_ctx']}")

    browsers = detect_installed_browsers()
    try:
        import playwright  # noqa: F401
        pw_installed = True
    except Exception:
        pw_installed = False
    if browsers:
        print(f"[OK] System Browsers Detected: {[b['label'] for b in browsers]} | Playwright import={pw_installed}")
    elif pw_installed:
        print("[WARN] No system Chrome/Edge/Brave found in default paths; Playwright Chromium fallback will be used.")
    else:
        print("[FAIL] Neither Playwright nor Chrome/Edge/Chromium detected. Run installer or `pip install -e .`")
        ok_all = False

    llm_cfg = resolve_llm_config()
    base_url = llm_cfg["base_url"]
    api_key = llm_cfg["api_key"] or "ollama"
    ep_ok, models, err = check_endpoint(base_url, api_key, provider=llm_cfg["provider"])
    if ep_ok:
        rec = detect_recommended_models(base_url, available_models=models, hardware=hw, provider=llm_cfg["provider"], api_key=api_key)
        print(f"[OK] LLM Endpoint Reachable ({llm_cfg['label']}): {base_url} | Models: {models or '(none pulled yet)'}")
        print(f"     Active Routing: mode={rec['recommended_mode']} | struct={rec['struct_model']} | writer={rec['writer_model']}")
        if models and "--bench" in sys.argv:
            t0 = time.time()
            try:
                parsed, _ = chat_json(
                    base_url=base_url,
                    model=rec["struct_model"],
                    messages=[{"role": "user", "content": 'Return JSON {"ok": true, "note": "ready"}'}],
                    json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}, "note": {"type": "string"}}, "required": ["ok", "note"]},
                    max_tokens=40,
                    num_ctx=min(2048, hw["recommended_num_ctx"]),
                    timeout=30,
                )
                dt = round(time.time() - t0, 2)
                telem = get_telemetry_summary()
                print(f"[OK] Live LLM JSON Check: {parsed} in {dt}s ({telem.get('last_gen_tps', 0)} tok/s)")
            except Exception as exc:
                print(f"[WARN] Live LLM check error: {exc}")
    else:
        print(f"[WARN] LLM Endpoint Offline ({base_url}): {err}")
        print(f"       Start Ollama (`ollama serve`) and run: ollama pull {hw['recommended_pull_model']}")
        ok_all = False

    mx_ok = verify_domain_mx("gmail.com")
    print(f"[{'OK' if mx_ok else 'WARN'}] DNS MX Verification: {'working' if mx_ok else 'blocked/offline'}")

    email_mode = get_email_draft_mode()
    data_dir = get_data_dir()
    prof = load_profile()
    docs = load_manifest()
    stats = get_store().get_stats()
    print(f"[OK] Data Dir: {data_dir} | Email Draft Mode: {email_mode.upper()}")
    print(f"[INFO] Profile: name={prof.get('full_name') or '(empty - complete via Web UI)'} | Uploaded Docs={len(docs)}")
    print(f"[INFO] SQLite jobs.db: {stats['total_jobs']} jobs | {stats['outreach_today']} outreach today")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
