"""Universal autonomous browser agent engine shared by Web App (server.py) and CLI (run.py).

Supports 3 modes tuned for 3B-8B local models:
1. `hunt`     — Criteria-filtered surfing across HN, boards, Bing/DDG, LinkedIn, Indeed ->
                Gmail Drafts + non-blocking multi-tab form filling (leaves each filled tab open
                and opens a new tab to keep working).
2. `fill_url` — Fills any application URL cleanly, tailors CV/Cover Letter, attaches Transcript,
                leaves Chrome open ready for human Submit (unless auto_submit=True).
3. `browse`   — Free Surf Agent loop; when calling `fill_form`, keeps that filled tab open,
                opens a fresh working tab back to the search results, and keeps working.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

from browser_launcher import bring_browser_to_front, launch_persistent_browser
from browser_tools import execute_basic_browser_action, has_captcha_gate, observe_page
from form_filler import fill_current_form
from gmail_draft_tool import save_gmail_draft
from job_hunter import (
    _open_form_and_fill_in_new_tab,
    crawl_page_for_emails_and_apply,
    draft_outreach_for_lead,
    prepare_and_apply_single_job_url,
    run_hunt_mission,
    search_duckduckgo_in_browser,
)
from llm_client import ACTION_SCHEMA, chat_json
from model_router import ModelRouter
from profile_store import (
    compact_profile_brief,
    get_data_dir,
    get_document_by_role,
    load_env_file,
    load_profile,
    upsert_lead,
)

ROOT = Path(__file__).resolve().parent
load_env_file()


def discover_local_ollama_models(models_dir: str | None = None) -> list[str]:
    raw_dir = models_dir or os.getenv("OLLAMA_MODELS_DIR", "")
    candidates = [Path(raw_dir)] if raw_dir else [Path.home() / ".ollama" / "models"]
    found: list[str] = []
    for base in candidates:
        root = base / "manifests"
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root).parts
            if len(rel) >= 3 and rel[0] == "registry.ollama.ai" and rel[1] == "library":
                found.append(f"{rel[2]}:{rel[3]}" if len(rel) >= 4 else rel[2])
            elif len(rel) >= 3:
                found.append("/".join(rel[:-1]) + ":" + rel[-1])
    return sorted(set(found))


def load_humanize_rules() -> str:
    env_p = Path(os.getenv("HUMANIZE_SKILL_PATH", ""))
    if env_p.is_file():
        return env_p.read_text(encoding="utf-8")
    bundled = ROOT / "humanize_rules.md"
    return bundled.read_text(encoding="utf-8") if bundled.is_file() else ""


def _build_compact_browse_prompt(profile_brief: str, auto_submit: bool) -> str:
    submit_rule = (
        "AUTO-SUBMIT is ON for web forms (never solve CAPTCHAs; emails still Drafts only)."
        if auto_submit
        else "SAFE MODE: `fill_form` leaves each filled tab open for the human to click Submit and automatically continues in a NEW tab."
    )
    return f"""You control Chrome to help the candidate find suitable remote jobs, extract hiring emails, fill forms, and create Gmail drafts.
{submit_rule}
Use `search_web` instead of Google to avoid CAPTCHAs. Skip geo-locked roles that don't match the candidate's location/timezone.

CANDIDATE BRIEF:
{profile_brief}

Pick ONE JSON action:
- search_web: {{"query": "remote python engineer jobs@"}} -> searches the web cleanly
- goto: {{"url": "https://..."}}
- click: {{"id": 4}}
- type: {{"id": 3, "text": "...", "press_enter": true}}
- scroll: {{"direction": "down"}}
- back: {{}}
- extract_emails: {{}} -> scans current page + /careers for hiring emails & apply links
- fill_form: {{"tailor_docs": true}} -> fills full form on current page (tailors CV, uploads CV+transcript, leaves tab open & continues in new tab)
- save_lead: {{"company": "...", "role": "...", "email": "...", "apply_url": "...", "reason": "..."}}
- draft_email: {{"to": "jobs@co.com", "company": "...", "role": "..."}} -> writes humanized email from profile & saves to Gmail Drafts
- pause_for_human: {{"reason": "login or CAPTCHA needed"}}
- done: {{"summary": "what was accomplished"}}"""


def _bring_chrome_to_front() -> None:
    """Cross-platform wrapper kept for backwards compatibility."""
    bring_browser_to_front()


class AgentSession:
    """Thread-safe controller for CLI and Web App sessions."""

    def __init__(self, cli_mode: bool = False):
        self.cli_mode = cli_mode
        self.lock = threading.Lock()
        self.state = "idle"
        self.pause_kind = ""
        self.pause_message = ""
        self.current_step = 0
        self.max_steps = 25
        self.current_url = ""
        self.logs: list[dict[str, str]] = []
        self.generated_files: list[dict[str, str]] = []
        self.drafts_created: list[str] = []
        self.ready_tabs: list[dict[str, str]] = []

        self._stop_requested = threading.Event()
        self._resume_event = threading.Event()
        self._thread: threading.Thread | None = None

    def log(self, level: str, text: str) -> None:
        entry = {"ts": datetime.now().strftime("%H:%M:%S"), "level": level, "text": text}
        with self.lock:
            self.logs.append(entry)
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]
        if self.cli_mode:
            print(f"[{entry['ts']}] [{level}] {text}", flush=True)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "state": self.state,
                "pause_kind": self.pause_kind,
                "pause_message": self.pause_message,
                "current_step": self.current_step,
                "max_steps": self.max_steps,
                "current_url": self.current_url,
                "logs": list(self.logs[-160:]),
                "generated_files": list(self.generated_files),
                "drafts_created": list(self.drafts_created),
                "ready_tabs": list(self.ready_tabs),
            }

    def resume(self) -> None:
        self._resume_event.set()

    def stop(self) -> None:
        self._stop_requested.set()
        self._resume_event.set()

    def _pause_cb(self, kind: str, message: str) -> bool:
        if self.cli_mode:
            print(f"\n[{kind}] {message}", flush=True)
            ans = input("Press ENTER to continue (or 'q' to stop): ").strip().lower()
            return ans == "q"

        with self.lock:
            self.state = "paused"
            self.pause_kind = kind
            self.pause_message = message
        self.log("PAUSE", f"{kind}: {message}")
        self._resume_event.clear()
        while not self._resume_event.is_set() and not self._stop_requested.is_set():
            self._resume_event.wait(timeout=0.5)
        with self.lock:
            self.pause_kind = ""
            self.pause_message = ""
            if not self._stop_requested.is_set():
                self.state = "running"
        return self._stop_requested.is_set()

    def _hold_review_tabs_until_done(self, ctx, work_page: Page | None, review_tabs: list[tuple[Page, str]]) -> None:
        """Keep Chrome open while user reviews/submits ready tabs (until closed or UI Done clicked)."""
        live_tabs: list[tuple[Page, str]] = []
        for tab, label in review_tabs:
            try:
                if not tab.is_closed():
                    live_tabs.append((tab, label))
            except Exception:
                pass
        if not live_tabs:
            return

        # Close blank extra work tab so only filled review tabs remain open
        try:
            review_set = {t for t, _ in live_tabs}
            if work_page and work_page not in review_set and not work_page.is_closed():
                work_page.close()
        except Exception:
            pass

        try:
            live_tabs[0][0].bring_to_front()
        except Exception:
            pass
        _bring_chrome_to_front()

        with self.lock:
            self.ready_tabs = [{"label": lbl, "url": (t.url if not t.is_closed() else "")} for t, lbl in live_tabs]

        if self.cli_mode:
            print(f"\n[READY_TO_SUBMIT] {len(live_tabs)} filled form tab(s) open in Chrome. Review & click Submit, then close Chrome or press ENTER.", flush=True)
            try:
                input()
            except EOFError:
                pass
            return

        with self.lock:
            self.state = "paused"
            self.pause_kind = "READY_TO_SUBMIT"
            self.pause_message = (
                f"{len(live_tabs)} filled application tab(s) are open in Chrome for you to review & click Submit. "
                "Click 'Close Chrome & Finish' when you're done (or close Chrome directly)."
            )
        self.log("PAUSE", self.pause_message)
        self._resume_event.clear()
        while not self._resume_event.is_set() and not self._stop_requested.is_set():
            try:
                if len(ctx.pages) == 0:
                    break
                ctx.pages[0].wait_for_timeout(600)
            except Exception:
                break
        with self.lock:
            self.pause_kind = ""
            self.pause_message = ""
            self.ready_tabs = []

    def start_background(self, **kwargs) -> bool:
        with self.lock:
            if self.state in ("running", "paused"):
                return False
            self.state = "running"
            self.logs = []
            self.generated_files = []
            self.drafts_created = []
            self.ready_tabs = []
            self.current_step = 0
            self.current_url = ""
            self.pause_kind = ""
            self.pause_message = ""
        self._stop_requested.clear()
        self._resume_event.clear()
        self._thread = threading.Thread(target=self.run_sync, kwargs=kwargs, daemon=True)
        self._thread.start()
        return True

    def run_sync(
        self,
        goal: str,
        base_url: str,
        model: str,
        api_key: str = "ollama",
        mode: str = "browse",
        sources: list[str] | None = None,
        max_leads: int = 8,
        draft_emails: bool = True,
        fill_forms: bool = False,
        auto_submit: bool = False,
        max_steps: int = 20,
        wait_s: float = 1.5,
        start_url: str | None = None,
        model_mode: str = "batched",
        writer_model: str = "",
        attach_cv_on_cold: bool = False,
        form_thinking: bool = True,
        target_email: str = "",
        make_cover_letter: bool = True,
    ) -> int:
        with self.lock:
            self.state = "running"
            self.max_steps = max_steps

        data_dir = get_data_dir()
        outputs_dir = Path(os.getenv("OUTPUTS_DIR", str(data_dir / "outputs")))
        outputs_dir.mkdir(parents=True, exist_ok=True)
        profile_dir = os.getenv("CHROME_PROFILE_DIR", str(ROOT / "chrome-profile"))
        Path(profile_dir).mkdir(parents=True, exist_ok=True)

        profile = load_profile()
        cv_doc = get_document_by_role("cv")
        tr_doc = get_document_by_role("transcript")
        sup_doc = get_document_by_role("supporting")

        file_registry: dict[str, str] = {
            "cv": str(cv_doc) if cv_doc else os.getenv("CV_PDF_PATH", ""),
            "transcript": str(tr_doc) if tr_doc else os.getenv("TRANSCRIPT_PDF_PATH", ""),
            "supporting": str(sup_doc) if sup_doc else "",
            "tailored_cv": "",
            "cover_letter": "",
        }
        already_path = os.getenv("ALREADY_CONTACTED_PATH", str(data_dir / "already_contacted.json"))
        humanize_text = load_humanize_rules()

        mode_label = "AUTO-SUBMIT" if auto_submit else "SAFE MODE (keep filled tabs open, Drafts-only)"
        self.log("INFO", f"Starting mode={mode} | Model={model} | {mode_label}")

        review_tabs: list[tuple[Page, str]] = []

        try:
            with sync_playwright() as p:
                ctx = launch_persistent_browser(
                    p,
                    profile_dir=profile_dir,
                    headless=False,
                    viewport={"width": 1340, "height": 900},
                    args=["--disable-blink-features=AutomationControlled"],
                    log_cb=self.log,
                )
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    port = int(os.getenv("WEB_PORT", "8765"))
                    page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded", timeout=6000)
                    page.bring_to_front()
                    _bring_chrome_to_front()
                except Exception:
                    pass

                # ---------------------------------------------------------------
                # MODE 1: HUNT JOBS & DRAFT EMAILS / MULTI-TAB FORM FILL
                # ---------------------------------------------------------------
                if mode == "hunt":
                    run_hunt_mission(
                        ctx=ctx,
                        page=page,
                        goal=goal,
                        sources=sources or ["ats_boards", "boards", "hn"],
                        base_url=base_url,
                        model=model,
                        api_key=api_key,
                        max_leads=max_leads,
                        draft_emails=draft_emails,
                        fill_forms=fill_forms,
                        auto_submit=auto_submit,
                        outputs_dir=outputs_dir,
                        already_path=already_path,
                        file_registry=file_registry,
                        pause_cb=self._pause_cb,
                        log_cb=self.log,
                        stop_check=self._stop_requested.is_set,
                        review_tabs=review_tabs,
                        model_mode=model_mode,
                        writer_model=writer_model,
                        attach_cv_on_cold=attach_cv_on_cold,
                        form_thinking=form_thinking,
                    )

                # ---------------------------------------------------------------
                # MODE 2: SINGLE JOB LINK (Tailor CV + Cover Letter, Fill Form &/or Draft Mail)
                # ---------------------------------------------------------------
                elif mode == "fill_url":
                    router = ModelRouter(base_url=base_url, api_key=api_key, mode=model_mode, struct_model=model, writer_model=writer_model)
                    target = (start_url or goal or "").strip()
                    if not target.startswith(("http://", "https://")):
                        target = "https://" + target
                    self.log(
                        "STEP",
                        f"Processing single job URL: {target} (struct={router.struct_model}, writer={router.writer_model}, "
                        f"fill={fill_forms}, draft={draft_emails}, cover_letter={make_cover_letter}, email={target_email or 'auto'})",
                    )
                    sres = prepare_and_apply_single_job_url(
                        ctx=ctx,
                        target_url=target,
                        base_url=base_url,
                        struct_model=router.struct_model,
                        writer_model=router.writer_model,
                        api_key=api_key,
                        file_registry=file_registry,
                        outputs_dir=outputs_dir,
                        pause_cb=self._pause_cb,
                        log_cb=self.log,
                        target_email=target_email,
                        fill_form=fill_forms,
                        draft_email=draft_emails,
                        tailor_cv=True,
                        make_cover_letter=make_cover_letter,
                        attach_cv_on_cold=attach_cv_on_cold,
                        auto_submit=auto_submit,
                        form_thinking=form_thinking,
                        review_tabs=review_tabs,
                        model_mode=router.mode,
                    )
                    with self.lock:
                        for gf in sres.get("generated_files") or []:
                            if gf and gf not in self.generated_files:
                                self.generated_files.append(gf)
                        for dm in sres.get("drafts_created") or []:
                            if dm:
                                self.drafts_created.append(dm)
                    self.log("DONE", f"Single job mission finished: {sres}")

                # ---------------------------------------------------------------
                # MODE 3: FREE SURF AGENT LOOP (MULTI-TAB NON-BLOCKING)
                # ---------------------------------------------------------------
                else:
                    system_prompt = _build_compact_browse_prompt(compact_profile_brief(profile), auto_submit=auto_submit)
                    history: list[str] = []
                    if start_url:
                        target = start_url if start_url.startswith(("http://", "https://")) else "https://" + start_url
                        page.goto(target, wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(1500)
                    else:
                        hits = search_duckduckgo_in_browser(page, goal[:90], max_results=6)
                        history.append(f"Initial search_web -> {len(hits)} results on screen")

                    last_sig = ""
                    repeat_count = 0
                    visited_urls: list[str] = []
                    last_listing_url = page.url

                    for step in range(1, max_steps + 1):
                        if self._stop_requested.is_set():
                            self.log("INFO", "Stopped by user.")
                            break
                        # Stay on active working tab (or recover if user switched/closed a tab)
                        if page.is_closed():
                            page = ctx.new_page()

                        # Track search/board listing URL so we can return there in a new tab after filling a form
                        if any(k in page.url.lower() for k in ("bing.com/search", "duckduckgo.com", "news.ycombinator", "linkedin.com/jobs/search", "indeed.com/jobs", "remotive.com/remote-jobs", "arbeitnow.com")):
                            last_listing_url = page.url
                        if page.url and page.url not in visited_urls:
                            visited_urls.append(page.url)

                        with self.lock:
                            self.current_step = step
                            self.current_url = page.url

                        obs_text, page_data = observe_page(page)
                        if has_captcha_gate(page_data):
                            if self._pause_cb("CAPTCHA", f"Security check on {page.url}. Solve in browser, then Resume."):
                                break
                            obs_text, page_data = observe_page(page)

                        # Deterministic loop-breaker when local 3B-7B models repeat identically >= 2 steps
                        if repeat_count >= 2:
                            self.log("INFO", f"Loop breaker triggered on {page.url}; scrolling or advancing search.")
                            try:
                                page.mouse.wheel(0, 650)
                                page.wait_for_timeout(700)
                                repeat_count = 0
                                if last_listing_url and page.url != last_listing_url:
                                    page.goto(last_listing_url, wait_until="domcontentloaded", timeout=18000)
                                    history.append(f"Step {step}: loop-breaker returned to listings")
                                    continue
                            except Exception:
                                pass

                        hint = ""
                        if repeat_count == 1:
                            hint = "\nNOTE: Pick a DIFFERENT action (extract_emails, fill_form, click another job, or scroll)."

                        recent_hist = "\n".join(history[-5:]) if history else "(start)"
                        user_prompt = (
                            f"GOAL: {goal}\n"
                            f"STEP {step}/{max_steps} | filled_tabs={len(review_tabs)} | visited={len(visited_urls)}\n"
                            f"HISTORY:\n{recent_hist}{hint}\n\n"
                            f"{obs_text}"
                        )

                        try:
                            decision, _ = chat_json(
                                base_url=base_url,
                                model=model,
                                messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                                api_key=api_key,
                                json_schema=ACTION_SCHEMA,
                                max_tokens=260,
                                num_ctx=4096,
                            )
                        except Exception as exc:
                            self.log("ERROR", f"Step {step} LLM error: {exc}")
                            history.append(f"Step {step}: LLM error")
                            time.sleep(1.5)
                            continue

                        thought = str(decision.get("thought", "")).strip()
                        action = str(decision.get("action", "")).strip()
                        args = decision.get("args") or {}
                        self.log("STEP", f"[{step}/{max_steps}] {thought} -> {action}({json.dumps(args, ensure_ascii=False)[:150]})")

                        sig = f"{action}:{page.url}:{args}"
                        repeat_count = (repeat_count + 1) if sig == last_sig else 0
                        last_sig = sig

                        if action == "done":
                            self.log("DONE", str(args.get("summary", "Completed.")))
                            break

                        if action == "search_web":
                            q = str(args.get("query") or goal[:80])
                            hits = search_duckduckgo_in_browser(page, q, max_results=6)
                            last_listing_url = page.url
                            res = f"Web Search returned {len(hits)} results for {q!r}."
                        elif action == "extract_emails":
                            crawled = crawl_page_for_emails_and_apply(page, page.url)
                            res = f"Emails found: {crawled['emails']} | Apply links: {crawled['apply_links']}"
                        elif action == "fill_form":
                            fres = fill_current_form(
                                page=page,
                                base_url=base_url,
                                model=model,
                                api_key=api_key,
                                file_registry=file_registry,
                                auto_submit=auto_submit,
                                pause_cb=self._pause_cb,
                                log_cb=self.log,
                                humanize_rules=humanize_text,
                                tailor_docs=bool(args.get("tailor_docs", True)),
                                outputs_dir=outputs_dir,
                                halt_mode="keep_tab",  # Leave filled form tab open & keep surfing!
                                form_thinking=form_thinking,
                            )
                            if fres.get("ok") and not fres.get("submitted"):
                                lbl = f"{fres.get('role', 'Role')} @ {fres.get('company', 'Company')} ({page.url})"
                                review_tabs.append((page, lbl))
                                upsert_lead({
                                    "company": str(fres.get("company") or "Company"),
                                    "role": str(fres.get("role") or "Role"),
                                    "source": "Free Surf",
                                    "url": page.url,
                                    "apply_url": page.url,
                                    "fit_score": 8,
                                    "reason": "Form filled and left open in Chrome tab",
                                    "status": "ready_to_submit",
                                })
                                # Open a NEW working tab and navigate back to listings so work continues seamlessly!
                                page = ctx.new_page()
                                if last_listing_url and last_listing_url != review_tabs[-1][0].url:
                                    try:
                                        page.goto(last_listing_url, wait_until="domcontentloaded", timeout=20000)
                                        page.wait_for_timeout(1000)
                                    except Exception:
                                        pass
                                res = f"Left filled form tab open ({lbl}); opened NEW tab to continue working on next jobs."
                            else:
                                res = f"fill_form result: {fres}"
                        elif action == "save_lead":
                            lead = upsert_lead({
                                "company": str(args.get("company", "")),
                                "role": str(args.get("role", "")),
                                "source": "Free Surf",
                                "url": page.url,
                                "apply_url": str(args.get("apply_url") or page.url),
                                "email": str(args.get("email", "")),
                                "fit_score": 8,
                                "reason": str(args.get("reason", "")),
                                "status": "found",
                            })
                            res = f"Saved lead: {lead['company']} ({lead['email'] or lead['apply_url']})"
                        elif action == "draft_email":
                            to_addr = str(args.get("to") or args.get("email") or "").strip()
                            if not to_addr:
                                res = "ERROR: draft_email requires 'to' email address."
                            elif args.get("subject") and args.get("body"):
                                res = save_gmail_draft(
                                    to=to_addr,
                                    subject=str(args["subject"]),
                                    body=str(args["body"]),
                                    already_contacted_path=already_path,
                                    attachments=[p for p in (file_registry["cv"], file_registry["transcript"]) if p],
                                )
                            else:
                                lead_stub = {
                                    "company": str(args.get("company") or page_data.get("title", "Company")[:40]),
                                    "role": str(args.get("role") or "Software Engineer"),
                                    "url": page.url,
                                    "email": to_addr,
                                    "text": page_data.get("bodyText", "")[:900],
                                }
                                res = draft_outreach_for_lead(
                                    lead=lead_stub,
                                    fit={"company": lead_stub["company"], "role": lead_stub["role"], "needs_transcript": True},
                                    base_url=base_url,
                                    model=model,
                                    api_key=api_key,
                                    profile=profile,
                                    already_path=already_path,
                                    tailor_cv=True,
                                    outputs_dir=outputs_dir,
                                    log_cb=self.log,
                                )
                            if str(res).startswith("DRAFTED"):
                                with self.lock:
                                    self.drafts_created.append(str(res))
                        else:
                            res, should_stop = execute_basic_browser_action(
                                page=page,
                                action=action,
                                args=args,
                                page_data=page_data,
                                auto_submit=auto_submit,
                                pause_cb=self._pause_cb,
                            )
                            self.log("OBS", res)
                            history.append(f"Step {step}: {action} -> {res[:120]}")
                            if should_stop:
                                break
                            time.sleep(wait_s)
                            continue

                        self.log("OBS", res)
                        history.append(f"Step {step}: {action} -> {res[:120]}")
                        time.sleep(wait_s)

                # Keep any filled application tabs open in Chrome so user can click Submit at leisure!
                if review_tabs:
                    self._hold_review_tabs_until_done(ctx, page, review_tabs)

                try:
                    ctx.close()
                except Exception:
                    pass

            with self.lock:
                self.state = "stopped" if self._stop_requested.is_set() else "done"
            return 0
        except Exception as exc:
            self.log("ERROR", f"Fatal agent error: {exc}")
            with self.lock:
                self.state = "error"
            return 1
