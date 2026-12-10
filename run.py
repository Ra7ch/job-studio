"""CLI entrypoint for Local Browser Agent."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from playwright.sync_api import sync_playwright

from agent_engine import ROOT, AgentSession, discover_local_ollama_models
from browser_launcher import launch_persistent_browser
from email_outreach import draft_followup_email
from llm_client import check_endpoint
from model_router import ModelRouter, detect_recommended_models
from profile_store import load_env_file, load_manifest
from storage import get_store

load_env_file()


def run_check(base_url: str, model: str, api_key: str) -> int:
    print("=== Local Browser Agent Health Check ===", flush=True)
    ok, models, err = check_endpoint(base_url, api_key)
    disk_models = discover_local_ollama_models()
    if ok:
        rec = detect_recommended_models(base_url, available_models=models)
        print(f"[OK] LLM endpoint reachable: {base_url}", flush=True)
        print(f"     Active Ollama/vLLM models: {models if models else '(none loaded)'}", flush=True)
        print(
            f"     Recommended 2-Stage Routing: Stage1(struct)={rec['struct_model']} | Stage2(writer)={rec['writer_model']}",
            flush=True,
        )
    else:
        print(f"[FAIL] Cannot reach LLM endpoint {base_url}: {err}", flush=True)
    if disk_models:
        print(f"[INFO] Disk models: {disk_models}", flush=True)
    docs = load_manifest()
    print(f"[INFO] Uploaded candidate documents: {len(docs)}", flush=True)
    for d in docs:
        print(f"  - [{d.get('role')}] {d.get('filename')} ({d.get('extracted_chars', 0)} chars)", flush=True)
    stats = get_store().get_stats()
    print(f"[INFO] SQLite jobs.db: {stats['total_jobs']} jobs | {stats['outreach_today']} outreach today | statuses={stats['by_status']}", flush=True)
    return 0 if ok else 1


def run_followups(base_url: str, model: str, writer_model: str, model_mode: str, api_key: str) -> int:
    store = get_store()
    due = store.get_followups_due(min_days=5, max_followups=2)
    if not due:
        print("No follow-ups due right now (>= 5 days since application).", flush=True)
        return 0
    router = ModelRouter(base_url=base_url, api_key=api_key, mode=model_mode, struct_model=model, writer_model=writer_model)
    writer_llm = router.for_writing()
    print(f"Found {len(due)} follow-up(s) due. Drafting humanized follow-ups with {writer_llm.model}...", flush=True)
    for job in due:
        res = draft_followup_email(job, llm=writer_llm, save_to_gmail=True)
        print(f"  - {job['company']} ({job['title']}): {res.get('message', '')}", flush=True)
    return 0


def run_login(profile_dir: str) -> int:
    Path(profile_dir).mkdir(parents=True, exist_ok=True)
    print(f"Opening browser with persistent profile: {profile_dir}", flush=True)
    with sync_playwright() as p:
        ctx = launch_persistent_browser(
            p,
            profile_dir=profile_dir,
            headless=False,
            viewport={"width": 1340, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.linkedin.com/jobs/", wait_until="domcontentloaded")
        try:
            while len(ctx.pages) > 0:
                ctx.pages[0].wait_for_timeout(1000)
        except Exception:
            pass
        ctx.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Universal Local Browser Job Agent CLI")
    parser.add_argument("goal", nargs="?", help="Goal or target URL")
    parser.add_argument("--check", "--doctor", dest="check", action="store_true", help="Run hardware, LLM, browser, DNS & SQLite DB diagnostics")
    parser.add_argument("--login", action="store_true", help="Open Chrome to log into LinkedIn/Indeed once")
    parser.add_argument("--followups", action="store_true", help="Draft humanized Day-5/Day-10 follow-ups in Gmail Drafts")
    parser.add_argument("--mode", choices=["browse", "hunt", "fill_url"], default="hunt")
    parser.add_argument("--model-mode", choices=["batched", "single"], default=os.getenv("LLM_MODEL_MODE", "batched"))
    parser.add_argument("--sources", default="local_country,ats_boards,boards,hn", help="Comma-separated sources (all, local_country, ats_boards, boards, hn, himalayas, jobicy, weworkremotely, remoteok, lobsters, bing_ats, linkedin, indeed)")
    parser.add_argument("--max-leads", type=int, default=6)
    parser.add_argument("--fill-forms", action="store_true", help="Also open and fill matched application forms in Chrome tabs")
    parser.add_argument("--no-drafts", action="store_true", help="Skip creating Gmail drafts")
    parser.add_argument("--attach-cv-on-cold", action="store_true", help="Also attach tailored CV on cold founder outreach")
    parser.add_argument("--auto-submit", action="store_true", help="Allow clicking Submit on web forms")
    parser.add_argument("--start-url", default=None)
    parser.add_argument("--target-email", default="", help="Optional recipient email for Single Job Link drafting")
    parser.add_argument("--no-cover-letter", action="store_true", help="Skip generating a Cover Letter PDF on Single Job Link")
    parser.add_argument("--model", default=os.getenv("LLM_STRUCT_MODEL", os.getenv("LLM_MODEL", "")))
    parser.add_argument("--writer-model", default=os.getenv("LLM_WRITER_MODEL", ""))
    parser.add_argument("--base-url", default=os.getenv("LLM_BASE_URL", "http://localhost:11434/v1"))
    parser.add_argument("--api-key", default=os.getenv("LLM_API_KEY", "ollama"))
    parser.add_argument("--max-steps", type=int, default=int(os.getenv("MAX_STEPS", "20")))
    args = parser.parse_args()

    if args.check:
        return run_check(args.base_url, args.model, args.api_key)
    if args.followups:
        return run_followups(args.base_url, args.model, args.writer_model, args.model_mode, args.api_key)
    if args.login:
        return run_login(os.getenv("CHROME_PROFILE_DIR", str(ROOT / "chrome-profile")))
    if not args.goal:
        parser.print_help()
        return 1

    session = AgentSession(cli_mode=True)
    return session.run_sync(
        goal=args.goal,
        base_url=args.base_url,
        model=args.model,
        writer_model=args.writer_model,
        model_mode=args.model_mode,
        api_key=args.api_key,
        mode=args.mode,
        sources=[s.strip() for s in args.sources.split(",") if s.strip()],
        max_leads=args.max_leads,
        draft_emails=not args.no_drafts,
        fill_forms=args.fill_forms,
        attach_cv_on_cold=args.attach_cv_on_cold,
        auto_submit=args.auto_submit,
        max_steps=args.max_steps,
        start_url=args.start_url,
        target_email=args.target_email,
        make_cover_letter=not args.no_cover_letter,
    )


if __name__ == "__main__":
    raise SystemExit(main())
