"""Cross-platform unified launcher: starts Ollama (if needed), launches server.py, and opens the Web UI."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from profile_store import load_env_file  # noqa: E402


def _url_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= resp.status < 500
    except Exception:
        return False


def _ensure_ollama(base_url: str) -> subprocess.Popen | None:
    if not any(h in base_url.lower() for h in ("localhost", "127.0.0.1")):
        return None
    tags_url = base_url.split("/v1")[0].rstrip("/") + "/api/tags"
    if _url_ok(tags_url, timeout=1.5):
        print(f"[OK] Ollama already running at {tags_url}", flush=True)
        return None
    ollama_bin = shutil.which("ollama")
    if not ollama_bin:
        print("[WARN] 'ollama' not found in PATH — start your local LLM server manually or run install script.", flush=True)
        return None
    env = os.environ.copy()
    models_dir = (env.get("OLLAMA_MODELS_DIR") or env.get("OLLAMA_MODELS") or "").strip()
    if models_dir:
        env["OLLAMA_MODELS"] = models_dir
    if env.get("CUDA_VISIBLE_DEVICES") == "":
        env.pop("CUDA_VISIBLE_DEVICES", None)
    print(f"[STEP] Starting Ollama daemon ({ollama_bin})...", flush=True)
    proc = subprocess.Popen(
        [ollama_bin, "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(25):
        if _url_ok(tags_url, timeout=1.5):
            print("[OK] Ollama server ready.", flush=True)
            return proc
        time.sleep(0.5)
    print("[WARN] Ollama started but /api/tags is still warming up.", flush=True)
    return proc


def _disk_code_mtime() -> float:
    files = [
        ROOT / "server.py",
        ROOT / "gmail_draft_tool.py",
        ROOT / "github_connector.py",
        ROOT / "profile_store.py",
        ROOT / "static" / "index.html",
    ]
    return max((f.stat().st_mtime for f in files if f.is_file()), default=0.0)


def _health_info(url: str, timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    return None


def _kill_port_listener(port: int) -> None:
    """Terminate an older local server process listening on `port` when --restart is requested."""
    try:
        if os.name == "nt":
            ps = (
                f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue "
                "| ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=8)
        else:
            subprocess.run(
                ["sh", "-c", f"command -v lsof >/dev/null && lsof -ti tcp:{port} | xargs -r kill -9 || fuser -k {port}/tcp"],
                capture_output=True,
                timeout=6,
            )
        time.sleep(0.8)
    except Exception:
        pass


def main() -> int:
    load_env_file(override=True)
    parser = argparse.ArgumentParser(description="Start Ollama + Web Server + Open Web UI")
    parser.add_argument("--port", type=int, default=int(os.getenv("WEB_PORT", "8765") or "8765"))
    parser.add_argument("--no-browser", action="store_true", help="Start server without opening a browser tab")
    parser.add_argument("--no-ollama", action="store_true", help="Do not auto-start local Ollama")
    parser.add_argument("--restart", action="store_true", help="Restart any existing server listening on the target port")
    args = parser.parse_args()

    os.environ["WEB_PORT"] = str(args.port)
    base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1").strip()
    ollama_proc = None if args.no_ollama else _ensure_ollama(base_url)

    ui_url = f"http://127.0.0.1:{args.port}/"
    health_url = f"http://127.0.0.1:{args.port}/api/health"
    if args.restart and _url_ok(health_url, timeout=1.5):
        print(f"[STEP] Stopping previous server on port {args.port}...", flush=True)
        _kill_port_listener(args.port)

    existing = _health_info(health_url, timeout=1.5)
    if existing is not None:
        disk_mt = _disk_code_mtime()
        boot_mt = float(existing.get("boot_code_mtime") or 0.0)
        if not boot_mt or disk_mt > boot_mt + 1.0:
            print(f"[STEP] Code updated on disk; restarting stale server on port {args.port}...", flush=True)
            _kill_port_listener(args.port)
        else:
            print(f"[OK] Web server already running with latest code at {ui_url}", flush=True)
            if not args.no_browser:
                webbrowser.open(ui_url)
            return 0

    print(f"[STEP] Starting Local Browser Agent Server at {ui_url} ...", flush=True)
    srv_proc = subprocess.Popen(
        [sys.executable, str(ROOT / "server.py")],
        cwd=str(ROOT),
        env=os.environ.copy(),
    )

    ready = False
    for _ in range(30):
        if srv_proc.poll() is not None:
            print(f"[ERROR] server.py exited early with code {srv_proc.returncode}", flush=True)
            return int(srv_proc.returncode or 1)
        if _url_ok(health_url, timeout=3.0):
            ready = True
            break
        time.sleep(0.4)

    if ready:
        print(f"[READY] Web UI live at {ui_url} (Ctrl+C to stop)", flush=True)
        if not args.no_browser:
            webbrowser.open(ui_url)
    else:
        print("[WARN] Server did not respond within 12s; check output above.", flush=True)

    try:
        return int(srv_proc.wait() or 0)
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down server...", flush=True)
        srv_proc.terminate()
        try:
            srv_proc.wait(timeout=5)
        except Exception:
            srv_proc.kill()
        if ollama_proc is not None:
            ollama_proc.terminate()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
