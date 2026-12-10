"""Cross-platform Playwright browser launcher (Windows, macOS, Linux).

Auto-discovers installed Chromium-based browsers (Google Chrome, Microsoft Edge,
Brave, system Chromium, or Playwright bundled Chromium) and handles locked
persistent profiles gracefully without crashing when bundled browsers aren't installed.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable


def detect_installed_browsers() -> list[dict[str, str]]:
    """Return ordered list of available Chromium browser launch targets for this OS."""
    sys_name = platform.system()
    candidates: list[dict[str, str]] = []

    if sys_name == "Windows":
        win_paths = [
            ("chrome", "Google Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            ("chrome", "Google Chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            ("chrome", "Google Chrome", os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")),
            ("msedge", "Microsoft Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            ("msedge", "Microsoft Edge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            ("chromium", "Brave Browser", r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
            ("chromium", "Brave Browser", os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe")),
        ]
        seen = set()
        for chan, label, path_str in win_paths:
            if Path(path_str).is_file() and chan not in seen:
                seen.add(chan)
                candidates.append({"channel": chan if chan != "chromium" else "", "executable": path_str, "label": label})
    elif sys_name == "Darwin":
        mac_paths = [
            ("chrome", "Google Chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            ("msedge", "Microsoft Edge", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            ("", "Brave Browser", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            ("", "Chromium", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
        for chan, label, path_str in mac_paths:
            if Path(path_str).is_file():
                candidates.append({"channel": chan, "executable": path_str, "label": label})
    else:
        linux_bins = [
            ("chrome", "Google Chrome", ("google-chrome", "google-chrome-stable")),
            ("", "Chromium", ("chromium", "chromium-browser")),
            ("", "Brave Browser", ("brave-browser", "brave")),
            ("msedge", "Microsoft Edge", ("microsoft-edge", "microsoft-edge-stable")),
        ]
        for chan, label, names in linux_bins:
            for b in names:
                found = shutil.which(b)
                if found:
                    candidates.append({"channel": chan, "executable": found, "label": label})
                    break

    return candidates


def launch_browser(
    playwright: Any,
    headless: bool = True,
    args: list[str] | None = None,
) -> Any:
    """Launch a non-persistent Chromium browser (for PDF rendering, tests, and batch tabs)."""
    installed = detect_installed_browsers()
    attempts: list[dict[str, Any]] = []
    for br in installed:
        if br["channel"]:
            attempts.append({"channel": br["channel"]})
        elif br["executable"]:
            attempts.append({"executable_path": br["executable"]})
    attempts.append({})  # Playwright bundled Chromium fallback

    last_err: Exception | None = None
    for opt in attempts:
        try:
            kw: dict[str, Any] = {"headless": headless, **opt}
            if args:
                kw["args"] = args
            return playwright.chromium.launch(**kw)
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"No usable Chrome/Edge/Chromium browser found: {last_err}")


def launch_persistent_browser(
    playwright: Any,
    profile_dir: str,
    headless: bool = False,
    viewport: dict[str, int] | None = None,
    args: list[str] | None = None,
    log_cb: Callable[[str, str], None] | None = None,
) -> Any:
    """Launch a persistent Chromium browser with automatic lock recovery across Windows/macOS/Linux."""
    vp = viewport or {"width": 1340, "height": 900}
    launch_args = args or ["--disable-blink-features=AutomationControlled"]
    installed = detect_installed_browsers()
    session_profile = str(Path(profile_dir).parent / f"{Path(profile_dir).name}_run_{os.getpid()}")

    targets: list[tuple[dict[str, Any], str, str]] = []
    for br in installed:
        opt = {"channel": br["channel"]} if br["channel"] else {"executable_path": br["executable"]}
        targets.append((opt, profile_dir, f"{br['label']} (persistent profile)"))
        targets.append((opt, session_profile, f"{br['label']} (isolated session profile)"))
    targets.append(({}, profile_dir, "Playwright bundled Chromium"))

    last_err: Exception | None = None
    for opt, udir, label in targets:
        try:
            Path(udir).mkdir(parents=True, exist_ok=True)
            ctx = playwright.chromium.launch_persistent_context(
                user_data_dir=udir,
                headless=headless,
                viewport=vp,
                args=launch_args,
                **opt,
            )
            if log_cb and (udir != profile_dir or opt.get("channel") not in ("chrome", None)):
                log_cb("INFO", f"Launched {label}")
            return ctx
        except Exception as exc:
            last_err = exc
            err_low = str(exc).lower()
            if log_cb and any(k in err_low for k in ("singleton", "already in use", "lock file")):
                log_cb("INFO", f"{label} locked by another window; trying fresh session profile...")
            continue

    raise RuntimeError(f"Could not launch any Chromium browser (Chrome/Edge/Chromium): {last_err}")


def bring_browser_to_front() -> None:
    """Best-effort cross-platform helper to focus the automated browser window."""
    sys_name = platform.system()
    if sys_name == "Windows":
        try:
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            found: list[int] = []

            def _cb(hwnd, _lp):
                if user32.IsWindowVisible(hwnd):
                    n = user32.GetWindowTextLengthW(hwnd)
                    if n > 0:
                        buf = ctypes.create_unicode_buffer(n + 1)
                        user32.GetWindowTextW(hwnd, buf, n + 1)
                        t = buf.value
                        if any(k in t for k in ("Chrome", "Edge", "Chromium", "Ashby", "Greenhouse", "Lever")):
                            found.append(hwnd)
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            if found:
                user32.ShowWindow(found[0], 9)
                user32.SetForegroundWindow(found[0])
        except Exception:
            pass
    elif sys_name == "Darwin":
        try:
            subprocess.run(
                ["osascript", "-e", 'tell application "Google Chrome" to activate'],
                capture_output=True,
                timeout=2,
            )
        except Exception:
            pass
