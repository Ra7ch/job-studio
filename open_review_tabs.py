"""Open visible browser tabs pre-filled with tailored ATS CVs + Humanized Cover Letters.

Run from your interactive terminal so Chrome/Edge opens visibly on your desktop:
    python open_review_tabs.py                     # Open all queued ATS jobs (5 tabs/batch)
    python open_review_tabs.py --batch 1           # Open Batch 1 (5 tabs)
    python open_review_tabs.py --only supabase     # Filter by company/region/role
    python open_review_tabs.py --batch-size 8      # Open 8 tabs per batch

Key guarantees:
- Loads queued jobs dynamically from <DATA_DIR>/review_queue.json or <DATA_DIR>/jobs.db.
- Attaches BOTH tailored 1-page ATS CV AND humanized Cover Letter PDF when requested.
- Never clicks Submit and never bypasses CAPTCHAs, Turnstile, hCaptcha, or email codes.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

from browser_launcher import launch_browser
from form_filler import fill_current_form
from model_router import detect_recommended_models
from profile_store import get_data_dir, load_env_file, load_manifest

load_env_file()

DATA_DIR = get_data_dir()
OUTPUTS_DIR = Path(os.getenv("OUTPUTS_DIR", str(DATA_DIR / "outputs")))
DB_PATH = DATA_DIR / "jobs.db"
QUEUE_PATH = DATA_DIR / "review_queue.json"


def _load_queue() -> list[dict[str, Any]]:
    if QUEUE_PATH.is_file():
        try:
            data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except Exception:
            pass
    if DB_PATH.is_file():
        conn = sqlite3.connect(str(DB_PATH))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT company, title, url, apply_url, location_raw, source, tailored_cv_path, cover_letter_path "
                "FROM jobs WHERE status IN ('ready_to_submit', 'queued') AND apply_url != '' "
                "ORDER BY fit_score DESC, updated_at DESC LIMIT 40"
            ).fetchall()
            out = []
            for r in rows:
                if "canonical" in (r["company"] or "").lower():
                    continue
                out.append(
                    {
                        "tag": (r["location_raw"] or "").lower(),
                        "region": r["location_raw"] or "Remote",
                        "company": r["company"],
                        "role": r["title"],
                        "url": r["apply_url"] or r["url"],
                        "cv": Path(r["tailored_cv_path"]).name if r["tailored_cv_path"] else "",
                        "cover_letter": Path(r["cover_letter_path"]).name if r["cover_letter_path"] else "",
                        "note": "Review pre-filled answers, complete any CAPTCHA/verification gate, and click Submit.",
                        "source": r["source"] or "",
                    }
                )
            return out
        finally:
            conn.close()
    return []


def _build_base_file_registry() -> dict[str, str]:
    reg: dict[str, str] = {}
    for item in load_manifest():
        cat = str(item.get("category") or item.get("role") or "").lower()
        p = str(item.get("path") or "")
        if p and Path(p).is_file():
            if "transcript" in cat:
                reg["transcript"] = p
            elif cat in ("cv", "resume") and "cv" not in reg:
                reg["cv"] = p
    return reg


def _submitted_urls() -> set[str]:
    if not DB_PATH.is_file():
        return set()
    conn = sqlite3.connect(str(DB_PATH))
    try:
        rows = conn.execute("SELECT url, apply_url FROM jobs WHERE status='submitted'").fetchall()
        out = set()
        for u, au in rows:
            if u:
                out.add(u.strip())
            if au:
                out.add(au.strip())
        return out
    finally:
        conn.close()


def _mark_submitted(urls: list[str]) -> int:
    if not urls or not DB_PATH.is_file():
        return 0
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(DB_PATH))
    updated = 0
    try:
        for url in urls:
            cur = conn.execute(
                "UPDATE jobs SET status='submitted', submitted_at=?, updated_at=? WHERE url=? OR apply_url=?",
                (now, now, url, url),
            )
            updated += cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return updated


def main() -> None:
    parser = argparse.ArgumentParser(description="Open visible browser tabs pre-filled for manual Submit.")
    parser.add_argument("--only", default="", help="Filter by company/region/role substring")
    parser.add_argument("--batch", type=int, default=0, help="Run only one batch number (1, 2, 3, ...)")
    parser.add_argument("--batch-size", type=int, default=5, help="Tabs to open per batch (default: 5)")
    parser.add_argument("--include-submitted", action="store_true", help="Include jobs already marked submitted in jobs.db")
    args = parser.parse_args()

    all_jobs = _load_queue()
    if not all_jobs:
        print(f"No queued application jobs found in {QUEUE_PATH} or {DB_PATH}. Run a hunt first.")
        return

    done_urls = set() if args.include_submitted else _submitted_urls()
    selected = [j for j in all_jobs if j["url"] not in done_urls]

    if args.only:
        needle = args.only.strip().lower()
        selected = [
            j for j in selected
            if needle in str(j.get("tag", "")).lower()
            or needle in str(j.get("company", "")).lower()
            or needle in str(j.get("role", "")).lower()
            or needle in str(j.get("region", "")).lower()
        ]

    bs = max(1, min(12, args.batch_size))
    batches: list[list[dict[str, Any]]] = [selected[i : i + bs] for i in range(0, len(selected), bs)]
    if args.batch:
        if 1 <= args.batch <= len(batches):
            batches = [batches[args.batch - 1]]
        else:
            print(f"Batch {args.batch} out of range (1..{len(batches)}).")
            return

    if not batches:
        print("No matching unsubmitted jobs found.")
        return

    base_url = os.getenv("LLM_BASE_URL") or "http://127.0.0.1:11434/v1"
    api_key = os.getenv("LLM_API_KEY") or "ollama"
    route = detect_recommended_models(base_url)
    fast_model = os.getenv("LLM_STRUCT_MODEL") or route.get("struct_model") or "qwen2.5:3b"
    base_reg = _build_base_file_registry()

    total_jobs = sum(len(b) for b in batches)
    print(f"Fast model: {fast_model} | Queue: {total_jobs} job(s) across {len(batches)} batch(es)\n")

    with sync_playwright() as p:
        browser = launch_browser(p, headless=False, args=["--start-maximized"])
        context = browser.new_context(no_viewport=True)

        for b_idx, jobs in enumerate(batches, start=1):
            print(f"\n================ BATCH {b_idx}/{len(batches)} ({len(jobs)} tabs) ================")
            opened_pages: list[tuple[int, dict[str, Any], Any]] = []
            for idx, job in enumerate(jobs, start=1):
                page = context.new_page()
                opened_pages.append((idx, job, page))
                print(f"  [Tab {idx}] Opening {job['company']} - {job['role']} ({job['region']})")
                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=22000)
                except Exception as exc:
                    print(f"    [WARN] Slow load on Tab {idx} (left open): {exc}")

            for idx, job, page in opened_pages:
                cv_name = job.get("cv", "")
                cl_name = job.get("cover_letter", "")
                cv_path = (OUTPUTS_DIR / cv_name) if cv_name else Path("")
                cl_path = (OUTPUTS_DIR / cl_name) if cl_name else Path("")
                reg = dict(base_reg)
                if cv_name and cv_path.is_file():
                    reg["tailored_cv"] = str(cv_path)
                    reg["cv"] = str(cv_path)
                if cl_name and cl_path.is_file():
                    reg["cover_letter"] = str(cl_path)

                print(f"\n  [Tab {idx}] Filling {job['company']} - {job['role']}")

                def _log(kind: str, msg: str) -> None:
                    if kind in ("OBS", "DOC", "STEP", "PAUSE", "ERROR"):
                        print(f"    [{kind}] {msg}")

                try:
                    res = fill_current_form(
                        page=page,
                        base_url=base_url,
                        model=fast_model,
                        api_key=api_key,
                        file_registry=reg,
                        auto_submit=False,
                        pause_cb=lambda *_a, **_kw: False,
                        log_cb=_log,
                        tailor_docs=not bool(reg.get("tailored_cv")),
                        outputs_dir=OUTPUTS_DIR,
                        halt_mode="keep_tab",
                        writer_model=fast_model,
                        company_hint=job["company"],
                        role_hint=job["role"],
                    )
                    if res.get("ok"):
                        missing = res.get("missing_required") or []
                        gates = res.get("human_gates") or []
                        extra = f" | Missing: {missing}" if missing else ""
                        extra += f" | Gate: {gates}" if gates else ""
                        print(f"    -> READY: {res.get('filled_count', 0)} field(s) filled{extra}. {job.get('note', '')}")
                    else:
                        print(f"    -> Tab left open for manual finish: {res.get('reason', 'unknown')}.")
                except Exception as exc:
                    print(f"    -> Tab left open (error during auto-fill): {exc}")

            if opened_pages:
                try:
                    opened_pages[0][2].bring_to_front()
                except Exception:
                    pass

            print("\n------------------------------------------------------------")
            print(f"All {len(opened_pages)} tabs of Batch {b_idx} are open & pre-filled.")
            print("Review each tab, complete any CAPTCHA / verification code, and click Submit.")
            ans = input("Enter submitted tab numbers (e.g. 1,2 or 'all') to log in jobs.db, or press Enter for next batch: ").strip().lower()
            if ans:
                if ans == "all":
                    done_batch = [j["url"] for _, j, _ in opened_pages]
                else:
                    picks = {s.strip() for s in ans.replace(" ", ",").split(",") if s.strip().isdigit()}
                    done_batch = [j["url"] for i, j, _ in opened_pages if str(i) in picks]
                if done_batch:
                    n = _mark_submitted(done_batch)
                    print(f"Logged {len(done_batch)} submitted job(s) in jobs.db ({n} row(s) updated).")

            for _, _, pg in opened_pages:
                try:
                    pg.close()
                except Exception:
                    pass

        browser.close()


if __name__ == "__main__":
    main()
