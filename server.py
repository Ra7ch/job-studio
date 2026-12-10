"""Universal Local Browser Agent Web App backend (stdlib ThreadingHTTPServer)."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent_engine import ROOT, AgentSession, discover_local_ollama_models
from ats_tailor import tailor_cover_letter_for_job, tailor_cv_for_job
from browser_launcher import detect_installed_browsers
from doc_generator import generate_cover_letter, generate_tailored_cv, render_blueprint_live_preview
from latex_cv import find_latex_compiler, list_blueprints, normalize_blueprint_id
from email_outreach import (
    classify_and_rank_emails,
    draft_followup_email,
    draft_smart_outreach_email,
    get_daily_pacing_limit,
)
from gmail_draft_tool import get_email_draft_mode, test_mail_connection
from github_connector import fetch_github_repos, import_selected_github_repos
from hardware_probe import detect_hardware_profile
from humanizer import humanize_text, lint_human_text
from llm_client import (
    PROVIDER_PRESETS,
    check_endpoint,
    get_api_key_for_provider,
    get_telemetry_summary,
    resolve_llm_config,
)
from model_router import ModelRouter, detect_recommended_models
from profile_store import (
    add_uploaded_document,
    analyze_uploaded_documents,
    delete_uploaded_document,
    get_data_dir,
    get_masked_credentials_status,
    load_env_file,
    load_leads,
    load_profile,
    refresh_extractions,
    save_leads,
    save_profile,
    update_env_file,
)
from qa_bank import load_qa_bank, save_qa_bank
from sources.ats_boards import load_ats_watchlist, save_ats_watchlist
from storage import get_store

load_env_file()

STATIC_DIR = ROOT / "static"
SESSION = AgentSession(cli_mode=False)


def _code_max_mtime() -> float:
    files = [ROOT / "server.py", ROOT / "gmail_draft_tool.py", ROOT / "github_connector.py", ROOT / "profile_store.py", STATIC_DIR / "index.html"]
    return max((f.stat().st_mtime for f in files if f.is_file()), default=0.0)


_BOOT_CODE_MTIME = _code_max_mtime()


def _outputs_dir() -> Path:
    raw = os.getenv("OUTPUTS_DIR", "").strip()
    d = Path(raw) if raw else (get_data_dir() / "outputs")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _json_response(handler: BaseHTTPRequestHandler, data: dict, status: int = 200) -> None:
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
        return


def _list_documents() -> dict:
    uploaded = []
    for m in refresh_extractions():
        p = Path(m.get("path", ""))
        item = {k: v for k, v in m.items() if k != "extracted_text"}
        uploaded.append(
            {
                **item,
                "exists": p.is_file(),
                "url": f"/files/uploads/{urllib.parse.quote(m['filename'])}" if p.is_file() else "",
            }
        )

    out_dir = _outputs_dir()
    generated = []
    if out_dir.exists():
        for f in sorted(out_dir.glob("*.pdf"), key=lambda x: x.stat().st_mtime, reverse=True)[:40]:
            tex_file = f.with_suffix(".tex")
            item = {
                "name": f.name,
                "size_kb": round(f.stat().st_size / 1024, 1),
                "url": f"/files/out/{urllib.parse.quote(f.name)}",
            }
            if tex_file.is_file():
                item["tex_name"] = tex_file.name
                item["tex_url"] = f"/files/out/{urllib.parse.quote(tex_file.name)}"
            generated.append(item)
    return {
        "uploaded": uploaded,
        "generated": generated,
        "data_dir": str(get_data_dir()),
        "outputs_dir": str(out_dir),
    }


def _get_router_from_body(body: dict) -> ModelRouter:
    if body.get("cv_blueprint") or body.get("blueprint"):
        prof = load_profile()
        prof["cv_blueprint"] = normalize_blueprint_id(str(body.get("cv_blueprint") or body.get("blueprint") or ""))
        save_profile(prof)
    cfg = resolve_llm_config(
        provider=str(body.get("provider") or "").strip(),
        base_url=str(body.get("base_url") or "").strip(),
        api_key=str(body.get("api_key") or "").strip(),
    )
    default_mode = "batched" if cfg["provider"] != "ollama" else os.getenv("LLM_MODEL_MODE", "single")
    return ModelRouter(
        base_url=cfg["base_url"],
        api_key=cfg["api_key"] or "ollama",
        mode=str(body.get("model_mode") or os.getenv("LLM_MODEL_MODE", default_mode)),
        struct_model=str(body.get("model") or body.get("struct_model") or ""),
        writer_model=str(body.get("writer_model") or ""),
        provider=cfg["provider"],
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8", errors="replace"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return

        if path == "/api/health":
            _json_response(
                self,
                {
                    "ok": True,
                    "boot_code_mtime": _BOOT_CODE_MTIME,
                    "disk_code_mtime": _code_max_mtime(),
                },
            )
            return

        if path == "/" or path == "/index.html":
            data = (STATIC_DIR / "index.html").read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/config":
            load_env_file(override=True)
            q_prov = (qs.get("provider") or [""])[0].strip()
            q_url = (qs.get("base_url") or [""])[0].strip()
            resolved = resolve_llm_config(provider=q_prov, base_url=q_url)
            prov = resolved["provider"]
            base_url = resolved["base_url"]
            api_key = resolved["api_key"] or "ollama"
            hw = detect_hardware_profile()
            ok, active_models, err = check_endpoint(base_url, api_key, provider=prov)
            disk_models = discover_local_ollama_models() if prov == "ollama" else []
            rec = detect_recommended_models(
                base_url,
                available_models=None if (ok and prov == "ollama") else (active_models if active_models else (disk_models if prov == "ollama" else resolved["default_models"])),
                hardware=hw,
                provider=prov,
                api_key=api_key,
            )
            providers_meta = []
            for pid, pmeta in PROVIDER_PRESETS.items():
                pkey = get_api_key_for_provider(pid)
                providers_meta.append(
                    {
                        "id": pid,
                        "label": pmeta["label"],
                        "base_url": base_url if pid == prov and pid == "custom" else pmeta["base_url"],
                        "requires_key": bool(pmeta.get("requires_key")),
                        "key_set": bool(pkey) if pmeta.get("requires_key") else True,
                        "models": list(pmeta.get("models") or []),
                    }
                )
            store = get_store()
            stats = store.get_stats()
            prof = load_profile()
            docs = refresh_extractions()
            _json_response(
                self,
                {
                    "provider": prov,
                    "providers": providers_meta,
                    "base_url": base_url,
                    "default_model": rec["struct_model"],
                    "recommended": rec,
                    "model_mode": os.getenv("LLM_MODEL_MODE", rec.get("recommended_mode", "single")),
                    "endpoint_ok": ok,
                    "endpoint_err": err,
                    "active_models": active_models if active_models else (resolved["default_models"] if prov != "ollama" else []),
                    "disk_models": disk_models,
                    "hardware": hw,
                    "email_mode": get_email_draft_mode(),
                    "browsers": [b["label"] for b in detect_installed_browsers()],
                    "onboarding_needed": (not str(prof.get("full_name") or "").strip()) or (len(docs) == 0),
                    "candidate_country": str(prof.get("location") or "").split(",")[-1].strip(),
                    "ollama_models_dir": os.getenv("OLLAMA_MODELS_DIR", ""),
                    "chrome_profile_dir": os.getenv("CHROME_PROFILE_DIR", str(ROOT / "chrome-profile")),
                    "pacing": {
                        "today": stats["outreach_today"],
                        "daily_limit": get_daily_pacing_limit(),
                    },
                    "telemetry": get_telemetry_summary(),
                    "cv_blueprints": list_blueprints(),
                    "active_cv_blueprint": normalize_blueprint_id(prof.get("cv_blueprint")),
                    "latex_compiler": find_latex_compiler(),
                },
            )
            return

        if path == "/api/status":
            snap = SESSION.snapshot()
            snap["telemetry"] = get_telemetry_summary()
            _json_response(self, snap)
            return

        if path == "/api/cv-blueprints":
            prof = load_profile()
            _json_response(
                self,
                {
                    "blueprints": list_blueprints(),
                    "active": normalize_blueprint_id(prof.get("cv_blueprint")),
                    "latex_compiler": find_latex_compiler(),
                },
            )
            return

        if path == "/api/cv-blueprint/live":
            bp = (qs.get("blueprint") or [""])[0].strip()
            _json_response(self, render_blueprint_live_preview(blueprint=bp))
            return

        if path == "/api/profile":
            _json_response(self, load_profile())
            return

        if path == "/api/credentials":
            creds = get_masked_credentials_status()
            creds["email_mode"] = get_email_draft_mode()
            _json_response(self, creds)
            return

        if path == "/api/qa-bank":
            _json_response(self, load_qa_bank())
            return

        if path == "/api/watchlist":
            _json_response(self, {"watchlist": load_ats_watchlist()})
            return

        if path == "/api/documents":
            _json_response(self, _list_documents())
            return

        if path == "/api/leads":
            _json_response(self, {"leads": load_leads()})
            return

        if path == "/api/jobs":
            store = get_store()
            status_filter = (qs.get("status") or [""])[0].strip()
            inc_rej = (qs.get("include_rejected") or ["0"])[0] in ("1", "true", "yes")
            jobs = store.list_jobs(status=status_filter, include_rejected=inc_rej, limit=250)
            stats = store.get_stats()
            due = store.get_followups_due(min_days=5, max_followups=2)
            _json_response(
                self,
                {
                    "jobs": jobs,
                    "stats": stats,
                    "followups_due_count": len(due),
                },
            )
            return

        if path == "/api/pacing":
            store = get_store()
            stats = store.get_stats()
            _json_response(
                self,
                {
                    "today": stats["outreach_today"],
                    "daily_limit": get_daily_pacing_limit(),
                    "outreach_total": stats["outreach_total"],
                    "recent_outreach": store.list_outreach(limit=30),
                    "telemetry": get_telemetry_summary(),
                },
            )
            return

        if path.startswith("/files/uploads/") or path.startswith("/files/out/"):
            is_upload = path.startswith("/files/uploads/")
            fname = urllib.parse.unquote(path.split("/", 3)[-1])
            if "/" in fname or "\\" in fname or ".." in fname:
                _json_response(self, {"error": "Invalid filename"}, 400)
                return
            folder = (get_data_dir() / "uploads") if is_upload else _outputs_dir()
            target = folder / fname
            if not target.is_file():
                _json_response(self, {"error": "File not found"}, 404)
                return
            ctype = (
                "text/plain; charset=utf-8"
                if target.suffix.lower() == ".tex"
                else (mimetypes.guess_type(str(target))[0] or "application/octet-stream")
            )
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'inline; filename="{fname}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        _json_response(self, {"error": "Not found"}, 404)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/upload":
            body = self._read_json()
            fname = str(body.get("filename", "")).strip()
            b64 = str(body.get("content_base64", "")).strip()
            role = str(body.get("role", "supporting")).strip()
            desc = str(body.get("description", "")).strip()
            if not fname or not b64:
                _json_response(self, {"error": "filename and content_base64 are required"}, 400)
                return
            try:
                content = base64.b64decode(b64)
            except Exception as exc:
                _json_response(self, {"error": f"Invalid base64: {exc}"}, 400)
                return
            entry = add_uploaded_document(fname, content, role=role, description=desc)
            _json_response(self, {"ok": True, "document": entry})
            return

        if path == "/api/delete-doc":
            body = self._read_json()
            ok = delete_uploaded_document(str(body.get("id", "")).strip())
            _json_response(self, {"ok": ok})
            return

        if path == "/api/analyze":
            body = self._read_json()
            router = _get_router_from_body(body)
            try:
                profile = analyze_uploaded_documents(base_url=router.base_url, model=router.struct_model, api_key=router.api_key)
                _json_response(self, {"ok": True, "profile": profile, "model_used": router.struct_model})
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 400)
            return

        if path == "/api/profile":
            body = self._read_json()
            saved = save_profile(body)
            _json_response(self, {"ok": True, "profile": saved})
            return

        if path == "/api/credentials":
            body = self._read_json()
            updates: dict[str, str | None] = {}
            if body.get("clear_github_token"):
                updates["GITHUB_TOKEN"] = ""
            elif str(body.get("github_token") or "").strip():
                updates["GITHUB_TOKEN"] = str(body["github_token"]).strip()

            if "gmail_address" in body:
                updates["GMAIL_ADDRESS"] = str(body.get("gmail_address") or "").strip()
            if "gmail_display_name" in body:
                updates["GMAIL_DISPLAY_NAME"] = str(body.get("gmail_display_name") or "").strip()
            if body.get("clear_gmail_app_password"):
                updates["GMAIL_APP_PASSWORD"] = ""
            elif str(body.get("gmail_app_password") or "").strip():
                updates["GMAIL_APP_PASSWORD"] = str(body["gmail_app_password"]).strip()

            # Allow newly saved Gmail creds to activate 'gmail' mode unless user explicitly wants eml
            eff_addr = updates.get("GMAIL_ADDRESS") if "GMAIL_ADDRESS" in updates else os.getenv("GMAIL_ADDRESS", "")
            eff_pw = updates.get("GMAIL_APP_PASSWORD") if "GMAIL_APP_PASSWORD" in updates else os.getenv("GMAIL_APP_PASSWORD", "")
            if str(eff_addr or "").strip() and str(eff_pw or "").strip():
                if os.getenv("EMAIL_DRAFT_MODE", "").lower() == "eml":
                    updates["EMAIL_DRAFT_MODE"] = ""

            # AI Provider + Cloud / Custom API Keys
            if "llm_provider" in body:
                prov_val = str(body.get("llm_provider") or "").strip().lower()
                updates["LLM_PROVIDER"] = prov_val
                if prov_val in PROVIDER_PRESETS and not str(body.get("llm_base_url") or "").strip():
                    if prov_val != "custom":
                        updates["LLM_BASE_URL"] = PROVIDER_PRESETS[prov_val]["base_url"]
            if "llm_base_url" in body and str(body.get("llm_base_url") or "").strip():
                updates["LLM_BASE_URL"] = str(body["llm_base_url"]).strip()
            if "llm_struct_model" in body:
                updates["LLM_STRUCT_MODEL"] = str(body.get("llm_struct_model") or "").strip()
            if "llm_writer_model" in body:
                updates["LLM_WRITER_MODEL"] = str(body.get("llm_writer_model") or "").strip()

            key_field_map = {
                "openai_api_key": ("clear_openai_key", "OPENAI_API_KEY"),
                "anthropic_api_key": ("clear_anthropic_key", "ANTHROPIC_API_KEY"),
                "gemini_api_key": ("clear_gemini_key", "GEMINI_API_KEY"),
                "openrouter_api_key": ("clear_openrouter_key", "OPENROUTER_API_KEY"),
                "groq_api_key": ("clear_groq_key", "GROQ_API_KEY"),
                "custom_llm_api_key": ("clear_custom_llm_key", "LLM_API_KEY"),
            }
            for bfield, (cflag, env_name) in key_field_map.items():
                if body.get(cflag):
                    updates[env_name] = ""
                elif str(body.get(bfield) or "").strip():
                    updates[env_name] = str(body[bfield]).strip()

            if updates:
                update_env_file(updates)
            creds = get_masked_credentials_status()
            creds["email_mode"] = get_email_draft_mode()
            _json_response(self, {"ok": True, **creds})
            return

        if path == "/api/credentials/test-llm":
            body = self._read_json()
            prov = str(body.get("provider") or body.get("llm_provider") or "").strip().lower()
            raw_url = str(body.get("base_url") or body.get("llm_base_url") or "").strip()
            raw_key = str(body.get("api_key") or "").strip()
            cfg = resolve_llm_config(provider=prov, base_url=raw_url, api_key=raw_key)
            ok, models, err = check_endpoint(cfg["base_url"], cfg["api_key"], timeout=8, provider=cfg["provider"])
            _json_response(
                self,
                {
                    "ok": ok,
                    "provider": cfg["provider"],
                    "label": cfg["label"],
                    "base_url": cfg["base_url"],
                    "models": models,
                    "error": err,
                },
                status=200 if ok else 400,
            )
            return

        if path == "/api/credentials/test-gmail":
            body = self._read_json()
            # Optionally save typed credentials before testing login
            updates: dict[str, str | None] = {}
            if str(body.get("gmail_address") or "").strip():
                updates["GMAIL_ADDRESS"] = str(body["gmail_address"]).strip()
            if str(body.get("gmail_display_name") or "").strip():
                updates["GMAIL_DISPLAY_NAME"] = str(body["gmail_display_name"]).strip()
            if str(body.get("gmail_app_password") or "").strip():
                updates["GMAIL_APP_PASSWORD"] = str(body["gmail_app_password"]).strip()
            eff_addr = updates.get("GMAIL_ADDRESS") or os.getenv("GMAIL_ADDRESS", "")
            eff_pw = updates.get("GMAIL_APP_PASSWORD") or os.getenv("GMAIL_APP_PASSWORD", "")
            if str(eff_addr or "").strip() and str(eff_pw or "").strip() and os.getenv("EMAIL_DRAFT_MODE", "").lower() == "eml":
                updates["EMAIL_DRAFT_MODE"] = ""
            if updates:
                update_env_file(updates)
            res = test_mail_connection(create_test_draft=bool(body.get("create_test_draft", True)))
            status_code = 200 if res.get("ok") else 400
            _json_response(self, {**res, "email_mode": get_email_draft_mode()}, status=status_code)
            return

        if path == "/api/github/repos":
            body = self._read_json()
            gh = str(body.get("github") or "").strip()
            include_forks = bool(body.get("include_forks", False))
            try:
                res = fetch_github_repos(gh, include_forks=include_forks)
                _json_response(self, res)
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 400)
            return

        if path == "/api/github/import":
            body = self._read_json()
            gh = str(body.get("github") or "").strip()
            selected = body.get("selected_repos") or []
            use_llm = bool(body.get("use_llm", True))
            include_forks = bool(body.get("include_forks", False))
            router = _get_router_from_body(body) if use_llm else None
            try:
                res = import_selected_github_repos(
                    username_or_url=gh,
                    selected_repos=selected if isinstance(selected, list) else [],
                    llm=router.for_writing() if router else None,
                    include_forks=include_forks,
                )
                _json_response(self, res)
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 400)
            return

        if path == "/api/qa-bank":
            body = self._read_json()
            saved = save_qa_bank(body)
            _json_response(self, {"ok": True, "qa_bank": saved})
            return

        if path == "/api/watchlist":
            body = self._read_json()
            entries = body.get("watchlist") if isinstance(body, dict) else []
            saved = save_ats_watchlist(entries if isinstance(entries, list) else [])
            _json_response(self, {"ok": True, "watchlist": saved})
            return

        if path == "/api/clear-leads":
            save_leads([])
            _json_response(self, {"ok": True})
            return

        if path == "/api/jobs/status":
            body = self._read_json()
            jid = str(body.get("id") or "").strip()
            status = str(body.get("status") or "").strip()
            if not jid or not status:
                _json_response(self, {"error": "id and status are required"}, 400)
                return
            updated = get_store().update_job(jid, status=status)
            if not updated:
                _json_response(self, {"error": "Job not found"}, 404)
                return
            _json_response(self, {"ok": True, "job": updated})
            return

        if path == "/api/jobs/tailor":
            body = self._read_json()
            jid = str(body.get("id") or "").strip()
            job = get_store().get_job(jid)
            if not job:
                _json_response(self, {"error": "Job not found"}, 404)
                return
            router = _get_router_from_body(body)
            try:
                res = tailor_cv_for_job(
                    company=job["company"],
                    role_title=job["title"],
                    jd_text=job.get("description") or "",
                    llm=router.for_writing(),
                    output_dir=_outputs_dir(),
                )
                get_store().update_job(
                    jid,
                    tailored_cv_path=res["pdf_path"],
                    ats_score_pct=res["ats_score_pct"],
                    humanize_score=res["humanize_score"],
                )
                _json_response(
                    self,
                    {
                        "ok": True,
                        **res,
                        "url": f"/files/out/{urllib.parse.quote(res['filename'])}",
                    },
                )
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 500)
            return

        if path == "/api/jobs/draft":
            body = self._read_json()
            jid = str(body.get("id") or "").strip()
            job = get_store().get_job(jid)
            if not job:
                _json_response(self, {"error": "Job not found"}, 404)
                return
            ranked = classify_and_rank_emails(job.get("emails") or [], company_domain=job.get("domain") or "")
            to_email = str(body.get("to_email") or (ranked[0]["email"] if ranked else "")).strip()
            if not to_email:
                _json_response(self, {"error": "No valid company email found for this job."}, 400)
                return
            outreach_type = ranked[0]["outreach_type"] if ranked else "direct_apply"
            router = _get_router_from_body(body)
            try:
                res = draft_smart_outreach_email(
                    job=job,
                    to_email=to_email,
                    llm=router.for_writing(),
                    outreach_type=outreach_type,
                    tailored_cv_path=job.get("tailored_cv_path") or "",
                    attach_cv_on_cold=bool(body.get("attach_cv_on_cold", False)),
                    save_to_gmail=True,
                )
                _json_response(self, res, status=200 if res.get("ok") else 400)
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 500)
            return

        if path == "/api/jobs/followup":
            body = self._read_json()
            jid = str(body.get("id") or "").strip()
            job = get_store().get_job(jid)
            if not job:
                _json_response(self, {"error": "Job not found"}, 404)
                return
            router = _get_router_from_body(body)
            try:
                res = draft_followup_email(job=job, llm=router.for_writing(), save_to_gmail=True)
                _json_response(self, res, status=200 if res.get("ok") else 400)
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 500)
            return

        if path == "/api/humanize/check":
            body = self._read_json()
            text = str(body.get("text") or "").strip()
            kind = str(body.get("kind") or "email").strip()
            do_rewrite = bool(body.get("rewrite", False))
            prof = load_profile()
            qa = load_qa_bank(profile=prof)
            if do_rewrite and text:
                router = _get_router_from_body(body)
                res = humanize_text(text, kind=kind, llm=router.for_writing(), profile=prof, qa_bank=qa, max_rewrites=2)
                _json_response(self, {"ok": True, **res})
            else:
                audit = lint_human_text(text, kind=kind, profile=prof, qa_bank=qa)
                _json_response(self, {"ok": True, "text": text, **audit})
            return

        if path == "/api/start":
            body = self._read_json()
            mode = str(body.get("mode", "hunt")).strip()
            goal = str(body.get("goal", "")).strip()
            start_url = str(body.get("start_url") or "").strip() or None
            if not goal and not start_url:
                _json_response(self, {"error": "Goal or Start URL is required"}, 400)
                return
            router = _get_router_from_body(body)
            started = SESSION.start_background(
                goal=goal or f"Apply at {start_url}",
                base_url=router.base_url,
                model=router.struct_model,
                writer_model=router.writer_model,
                model_mode=router.mode,
                api_key=router.api_key,
                mode=mode,
                sources=body.get("sources") or ["local_country", "ats_boards", "boards", "hn"],
                max_leads=int(body.get("max_leads") or 10),
                draft_emails=bool(body.get("draft_emails", True)),
                fill_forms=bool(body.get("fill_forms", True)),
                attach_cv_on_cold=bool(body.get("attach_cv_on_cold", False)),
                form_thinking=bool(body.get("form_thinking", True)),
                make_cover_letter=bool(body.get("make_cover_letter", True)),
                target_email=str(body.get("target_email") or "").strip(),
                auto_submit=bool(body.get("auto_submit", False)),
                max_steps=int(body.get("max_steps") or 20),
                wait_s=float(body.get("wait_s") or 1.5),
                start_url=start_url,
            )
            if not started:
                _json_response(self, {"error": "Agent is already running"}, 409)
                return
            _json_response(self, {"ok": True, "state": "running", "routing": router.describe()})
            return

        if path == "/api/ollama/pull":
            body = self._read_json()
            model_name = str(body.get("model") or "").strip()
            base_url = str(body.get("base_url") or os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")).strip()
            if not model_name:
                _json_response(self, {"error": "model name is required"}, 400)
                return
            host = base_url.split("/v1")[0].rstrip("/")
            try:
                SESSION.log("STEP", f"Pulling local model '{model_name}' via {host}/api/pull...")
                req = urllib.request.Request(
                    f"{host}/api/pull",
                    data=json.dumps({"name": model_name, "stream": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=600) as resp:
                    res_data = json.loads(resp.read().decode("utf-8", errors="replace"))
                SESSION.log("DONE", f"Model '{model_name}' pulled cleanly ({res_data.get('status', 'ok')}).")
                _json_response(self, {"ok": True, "model": model_name, "status": res_data.get("status", "success")})
            except Exception as exc:
                SESSION.log("ERROR", f"Model pull failed for '{model_name}': {exc}")
                _json_response(self, {"error": str(exc)}, 500)
            return

        if path == "/api/resume":
            SESSION.resume()
            _json_response(self, {"ok": True})
            return

        if path == "/api/stop":
            SESSION.stop()
            _json_response(self, {"ok": True})
            return

        if path == "/api/login":
            subprocess.Popen([sys.executable, str(ROOT / "run.py"), "--login"])
            _json_response(self, {"ok": True, "message": "Launched Chrome login window."})
            return

        if path == "/api/cv-blueprint":
            body = self._read_json()
            bid = normalize_blueprint_id(str(body.get("blueprint") or body.get("cv_blueprint") or ""))
            prof = load_profile()
            prof["cv_blueprint"] = bid
            save_profile(prof)
            _json_response(self, {"ok": True, "active": bid})
            return

        if path == "/api/cv-blueprint/preview":
            body = self._read_json()
            bid = normalize_blueprint_id(str(body.get("blueprint") or body.get("cv_blueprint") or ""))
            prof = load_profile()
            if body.get("save", True):
                prof["cv_blueprint"] = bid
                save_profile(prof)
            try:
                gen = generate_tailored_cv(
                    company="Blueprint_Preview",
                    role_title=str(prof.get("headline") or "Software Engineer"),
                    output_dir=_outputs_dir(),
                    profile_override=prof,
                    blueprint=bid,
                )
                _json_response(
                    self,
                    {
                        "ok": True,
                        **gen,
                        "url": f"/files/out/{urllib.parse.quote(gen['filename'])}",
                        "tex_url": f"/files/out/{urllib.parse.quote(gen['tex_filename'])}" if gen.get("tex_filename") else "",
                    },
                )
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 500)
            return

        if path == "/api/tailor-cv":
            body = self._read_json()
            company = str(body.get("company", "Company")).strip() or "Company"
            role = str(body.get("role_title", "Software Engineer")).strip() or "Software Engineer"
            jd_text = str(body.get("jd_text") or body.get("summary") or "").strip()
            use_llm = bool(body.get("use_llm", True))
            blueprint = str(body.get("cv_blueprint") or body.get("blueprint") or "").strip()
            router = _get_router_from_body(body)
            try:
                info = tailor_cv_for_job(
                    company=company,
                    role_title=role,
                    jd_text=jd_text,
                    llm=router.for_writing() if (use_llm and jd_text) else None,
                    output_dir=_outputs_dir(),
                    blueprint=blueprint,
                )
                _json_response(
                    self,
                    {
                        "ok": True,
                        **info,
                        "url": f"/files/out/{urllib.parse.quote(info['filename'])}",
                        "tex_url": f"/files/out/{urllib.parse.quote(info['tex_filename'])}" if info.get("tex_filename") else "",
                    },
                )
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 500)
            return

        if path == "/api/cover-letter":
            body = self._read_json()
            company = str(body.get("company", "Company")).strip() or "Company"
            role = str(body.get("role_title", "Software Engineer")).strip() or "Software Engineer"
            recipient = str(body.get("recipient_name", "Hiring Team")).strip() or "Hiring Team"
            jd_text = str(body.get("jd_text", "")).strip()
            text = str(body.get("body_text", "")).strip()
            try:
                if not text and jd_text:
                    router = _get_router_from_body(body)
                    info = tailor_cover_letter_for_job(
                        company=company,
                        role_title=role,
                        jd_text=jd_text,
                        llm=router.for_writing(),
                        recipient_name=recipient,
                        output_dir=_outputs_dir(),
                    )
                elif text:
                    h = humanize_text(text, kind="cover_letter", llm=None, profile=load_profile(), qa_bank=load_qa_bank())
                    gen = generate_cover_letter(
                        company=company,
                        role_title=role,
                        recipient_name=recipient,
                        body_text=h["text"],
                        output_dir=_outputs_dir(),
                    )
                    info = {**gen, "humanize_score": h["score"], "humanize_issues": h["issues"]}
                else:
                    _json_response(self, {"error": "Provide either cover letter body or a job description"}, 400)
                    return
                _json_response(
                    self,
                    {
                        "ok": True,
                        **info,
                        "url": f"/files/out/{urllib.parse.quote(info['filename'])}",
                    },
                )
            except Exception as exc:
                _json_response(self, {"error": str(exc)}, 500)
            return

        _json_response(self, {"error": "Not found"}, 404)


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def main() -> None:
    port = int(os.getenv("WEB_PORT", "8765"))
    server = QuietThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Local Browser Agent Web App running at http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()


if __name__ == "__main__":
    main()
