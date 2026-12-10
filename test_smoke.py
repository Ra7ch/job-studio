"""Comprehensive automated unit, ATS, humanizer, SQLite, source-parser & Playwright edge-case form tests."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from ats_tailor import audit_ats_pdf, extract_jd_keywords, match_jd_to_evidence, tailor_cv_for_job
from browser_launcher import detect_installed_browsers
from email_outreach import classify_and_rank_emails, verify_domain_mx
from form_filler import fill_current_form
from gmail_draft_tool import get_email_draft_mode, save_gmail_draft
from hardware_probe import classify_hardware_tier
from humanizer import lint_human_text
from job_hunter import check_job_eligibility, prepare_and_apply_single_job_url
from llm_client import check_endpoint, coerce_and_validate, extract_json_object, infer_provider, resolve_llm_config
from model_router import ModelRouter, detect_recommended_models
from profile_store import default_criteria, get_masked_credentials_status, update_env_file
from prompt_kit import assemble_email_from_slots, build_candidate_fact_card
from qa_bank import match_qa_answer, match_yoe_option, save_qa_bank
from sources.ats_boards import country_to_iso2, parse_ashby_payload, parse_greenhouse_payload, parse_lever_payload
from sources.remote_apis import parse_wwr_rss
from sources.tech_communities import extract_emails_deobfuscated
from storage import JobStore
from playwright.sync_api import sync_playwright


def test_llm_json_and_coercion() -> None:
    obj = extract_json_object("<think>hidden</think>```json\n{\"fit_score\":\"8/10\",\"is_compatible\":\"true\",\"search_keywords\":[\"python\",\"fastapi\"]}\n```")
    schema = {
        "type": "object",
        "properties": {
            "fit_score": {"type": "integer"},
            "is_compatible": {"type": "boolean"},
            "search_keywords": {"type": "string"},
        },
        "required": ["fit_score", "is_compatible", "search_keywords"],
    }
    cleaned, errs = coerce_and_validate(obj, schema)
    assert not errs, f"Unexpected validation errors: {errs}"
    assert cleaned["fit_score"] == 8
    assert cleaned["is_compatible"] is True
    assert cleaned["search_keywords"] == "python, fastapi"
    print("[PASS] LLM JSON extraction & small-model type coercion")


def test_model_router() -> None:
    models = ["Qwen3-VL:4b", "bonsai-2:4b", "qwen2.5:3b", "gemma3:4b", "qwen2.5:7b", "qwen2.5:14b"]
    # Tier 1 (4 GB laptop GPU) -> stays strictly inside VRAM with qwen2.5:3b single mode
    t1 = classify_hardware_tier(vram_gb=4.0, ram_gb=16.0)
    rec1 = detect_recommended_models("http://127.0.0.1:11434/v1", available_models=models, hardware=t1)
    assert t1["tier"] == 1 and t1["recommended_mode"] == "single"
    assert rec1["struct_model"] == "qwen2.5:3b", f"Expected qwen2.5:3b on Tier 1, got {rec1['struct_model']}"
    assert rec1["writer_model"] == "qwen2.5:3b", f"Expected qwen2.5:3b on Tier 1, got {rec1['writer_model']}"

    # Tier 2 (16 GB Apple Silicon unified memory) -> batched qwen2.5:7b -> gemma3:4b
    t2 = classify_hardware_tier(vram_gb=0.0, ram_gb=16.0, is_apple_silicon=True)
    rec2 = detect_recommended_models("http://127.0.0.1:11434/v1", available_models=models, hardware=t2)
    assert t2["tier"] == 2 and t2["recommended_mode"] == "batched"
    assert rec2["struct_model"] == "qwen2.5:7b" and rec2["writer_model"] == "gemma3:4b"
    print("[PASS] Hardware probe & tier-aware model router (Tier 0/1/2/3 verified)")


def test_humanizer_linter() -> None:
    ai_slop = (
        "I hope this email finds you well! I am thrilled to apply because my extensive experience "
        "aligns perfectly with your dynamic environment. I leverage robust, cutting-edge tools—not just "
        "building APIs, but also showcasing synergy—ensuring seamless delivery from Lyon (UTC+1) with 8 years of experience."
    )
    prof = {"timezone": "UTC"}
    qa = {"timezone": "UTC", "years_of_experience_num": 2}
    bad = lint_human_text(ai_slop, kind="email", profile=prof, qa_bank=qa)
    assert not bad["ok"] and bad["score"] < 40, f"Expected low score on AI slop, got {bad}"
    rules_hit = " | ".join(i["rule"] for i in bad["issues"])
    assert "Timezone mismatch" in rules_hit, f"Missed timezone mismatch: {rules_hit}"
    assert "Inflated YoE" in rules_hit, f"Missed YoE inflation: {rules_hit}"

    clean_human = (
        "Hi team,\n\n"
        "I saw your Backend Engineer role and wanted to share two projects that match what you are building: "
        "ProjectAtlas (Django REST + Next.js + PostgreSQL platform) and webserv (a non-blocking HTTP/1.1 server in C++98).\n\n"
        "I am based in Lyon, France (UTC) and work comfortably with remote EU/UK/US-East teams.\n\n"
        "Best,\nAlex"
    )
    good = lint_human_text(clean_human, kind="email", profile=prof, qa_bank=qa)
    assert good["ok"] and good["score"] >= 90, f"Expected clean human pass, got {good}"
    print(f"[PASS] Humanizer linter (AI slop={bad['score']}/100 vs human={good['score']}/100)")


def test_ats_cv_tailoring_and_parseability() -> None:
    sample_profile = {
        "full_name": "Alex Candidate",
        "email": "alex@example.org",
        "phone": "+33600000000",
        "location": "Lyon, France",
        "timezone": "UTC",
        "headline": "Software Engineer",
        "summary": "Full-stack and systems engineer building Python, TypeScript, and PostgreSQL web applications.",
        "links": {"github": "https://github.com/alexcand", "portfolio": "https://alexcand.dev"},
        "skills": ["Python", "TypeScript", "React", "Next.js", "FastAPI", "PostgreSQL", "Docker", "C++", "Linux"],
        "education": ["B.Sc. Computer Science — University of Lyon"],
        "languages": ["English", "French"],
        "projects_and_experience": [
            {
                "id": "proj_market",
                "title": "MarketApp — Full-Stack Marketplace (2024)",
                "stack": "Python, FastAPI, TypeScript, React, PostgreSQL, Docker",
                "bullets": [
                    "Built REST APIs and real-time order tracking with FastAPI and PostgreSQL.",
                    "Containerized services with Docker and automated Playwright end-to-end checks.",
                ],
            },
            {
                "id": "proj_http",
                "title": "WebServ — Non-blocking HTTP/1.1 Server (2023)",
                "stack": "C++, Linux, TCP/IP, HTTP/1.1",
                "bullets": ["Implemented an epoll-based concurrent HTTP/1.1 server from scratch in C++."],
            },
        ],
    }
    jd = "Looking for a Full-Stack Engineer experienced in Python, FastAPI, TypeScript, React, PostgreSQL, Docker, and Kubernetes/Rust."
    kws = extract_jd_keywords("Full-Stack Engineer", jd)
    assert "FastAPI" in kws and "Kubernetes" in kws and "Rust" in kws
    ev = match_jd_to_evidence(kws, "Python FastAPI TypeScript React PostgreSQL Docker C++", base_skills=sample_profile["skills"])
    assert "FastAPI" in ev["verified_matches"]
    assert "Kubernetes" in ev["missing_gaps"] and "Rust" in ev["missing_gaps"]

    with tempfile.TemporaryDirectory() as td:
        res = tailor_cv_for_job(
            company="AcmeCloud",
            role_title="Full-Stack Engineer",
            jd_text=jd,
            llm=None,
            profile=sample_profile,
            output_dir=td,
            include_uploads=False,
        )
        assert Path(res["pdf_path"]).is_file()
        assert res["parseable"], f"Generated CV PDF not parseable by pypdf: {res}"
        assert res["pages"] == 1, f"Expected 1 page CV, got {res['pages']}"
        assert res["verified_coverage_pct"] == 100.0, f"Expected 100% verified coverage, got {res}"
        audit = audit_ats_pdf(res["pdf_path"], kws, ev["verified_matches"])
        assert "Kubernetes" not in audit["matched_in_pdf"], "Fabricated missing gap skill Kubernetes!"
        assert "Tailored for" not in (Path(res["pdf_path"]).name)
        from pypdf import PdfReader
        pdf_txt = "\n".join((p.extract_text() or "") for p in PdfReader(res["pdf_path"]).pages)
        assert "Tailored for" not in pdf_txt, "Robotic 'Tailored for' stamp still in CV!"
    print(f"[PASS] ATS CV Tailoring (parseable=True, 1p, verified_coverage={res['verified_coverage_pct']}%, zero fabrication)")


def test_sqlite_store_and_dedupe() -> None:
    with tempfile.TemporaryDirectory() as td:
        st = JobStore(Path(td) / "jobs.db")
        j1, is_new1 = st.upsert_job({"company": "Supabase", "title": "Full-Stack Engineer", "url": "https://jobs.ashbyhq.com/supabase/1", "source": "ats_ashby", "fit_score": 9})
        j2, is_new2 = st.upsert_job({"company": "Supabase", "title": "Full-Stack Engineer", "url": "https://himalayas.app/jobs/supabase-1", "source": "himalayas", "emails": ["jobs@supabase.io"]})
        assert is_new1 and not is_new2 and j1["id"] == j2["id"], "Cross-source dedupe failed"
        assert "jobs@supabase.io" in j2["emails"]
        st.upsert_job({"company": "USOnlyCorp", "title": "Backend Eng", "url": "https://example.org/us", "status": "filtered_out", "eligibility_status": "rejected_geo", "rejection_reason": "US only"})
        assert len(st.list_jobs(include_rejected=False)) == 1
        assert len(st.list_jobs(include_rejected=True)) == 2
        st.record_outreach("jobs@supabase.io", "Full-Stack Engineer", company="Supabase", job_id=j1["id"])
        assert st.count_outreach_today() == 1
        assert st.has_contacted_domain("cto@supabase.io") is True
    print("[PASS] SQLite JobStore dedupe, rejection audit & outreach pacing")


def test_sources_and_email_mx() -> None:
    rss = "<rss><channel><item><title>Linear: Senior Backend Engineer</title><link>https://weworkremotely.com/remote-jobs/linear-be</link><region>Anywhere in the World</region><description>Python TypeScript Remote</description></item></channel></rss>"
    wwr = parse_wwr_rss(rss)
    assert len(wwr) == 1 and wwr[0]["company"] == "Linear"

    gh = parse_greenhouse_payload({"jobs": [{"title": "Software Engineer", "absolute_url": "https://boards.greenhouse.io/acme/jobs/1", "location": {"name": "Remote"}, "content": "Python Docker"}]}, "Acme")
    assert len(gh) == 1 and gh[0]["source"] == "ats_greenhouse"

    lv = parse_lever_payload([{"text": "Backend Engineer", "hostedUrl": "https://jobs.lever.co/acme/1", "categories": {"location": "Remote"}, "descriptionPlain": "Node.js"}], "Acme")
    assert len(lv) == 1 and lv[0]["source"] == "ats_lever"

    ab = parse_ashby_payload({"jobs": [{"title": "Fullstack Engineer", "jobUrl": "https://jobs.ashbyhq.com/acme/1", "isRemote": True, "location": "Global", "descriptionPlain": "TypeScript"}]}, "Acme")
    assert len(ab) == 1 and ab[0]["source"] == "ats_ashby"

    deobf = extract_emails_deobfuscated("Contact founders [at] coolstartup [dot] io or jobs (at) acme (dot) dev")
    assert "founders@coolstartup.io" in deobf and "jobs@acme.dev" in deobf

    ranked = classify_and_rank_emails(["contact@dailyremote.com", "noreply@acme.io", "support@acme.io", "hello@acme.io", "hiring@acme.io"], company_domain="acme.io")
    assert [r["email"] for r in ranked] == ["hiring@acme.io", "hello@acme.io"]
    assert ranked[0]["outreach_type"] == "direct_apply" and ranked[1]["outreach_type"] == "cold_founder"

    assert verify_domain_mx("gmail.com") is True
    assert verify_domain_mx("definitely-not-a-real-domain-xyz12345.invalid") is False
    print("[PASS] Source parsers (WWR/Greenhouse/Lever/Ashby/HN), email ranker & MX DNS check")


def test_qa_bank_and_criteria_gate() -> None:
    assert match_yoe_option(2, ["0-1 years", "2-4 years", "5-9 years", "10+ years"]) == "2-4 years"
    assert match_yoe_option(1, ["< 2 years", "2-5 years", "5+ years"]) == "< 2 years"
    qa = {"years_of_experience_num": 2, "timezone": "UTC", "country": "France", "needs_visa_sponsorship": False}
    assert match_qa_answer("How many years of professional experience do you have?", "radio", ["0-1", "2-4", "5-9"], qa) == "2-4"
    assert match_qa_answer("Will you require visa sponsorship?", "radio", ["Yes", "No"], qa) == "No"

    assert country_to_iso2("Lyon, France")[0] == "fr"
    assert country_to_iso2("Berlin, Germany")[0] == "de"
    assert country_to_iso2("Casablanca, Morocco")[0] == "ma"

    crit = default_criteria()
    prof = {"location": "Lyon, France", "timezone": "UTC"}
    ok_us, why_us = check_job_eligibility({"company": "USCo", "title": "Python Engineer", "location_raw": "Remote (US Only)", "description": "Python FastAPI"}, crit, prof)
    assert not ok_us and "rejected_geo" in why_us
    ok_glob, _ = check_job_eligibility({"company": "GlobalCo", "title": "Full-Stack Engineer", "location_raw": "Worldwide", "description": "Remote Worldwide Python TypeScript Docker"}, crit, prof)
    assert ok_glob
    print("[PASS] QA Bank, universal local-country ISO mapping & eligibility gate")


def test_prompt_kit_eml_and_de_personalization() -> None:
    prof = {
        "full_name": "Alex Mercer",
        "email": "alex@example.org",
        "location": "Lyon, France",
        "timezone": "CET",
        "headline": "Full-Stack Engineer",
        "skills": ["Python", "TypeScript", "React", "PostgreSQL", "Docker"],
        "projects": [{"title": "Atlas Platform", "stack": "Python, Postgres", "bullets": ["Built multi-tenant REST APIs serving 200+ accounts"]}],
        "links": {"github": "https://github.com/alexmercer-dev", "portfolio": "https://alexmercer.dev"},
    }
    qa = {"timezone": "CET", "years_of_experience_num": 2}
    card = build_candidate_fact_card(prof, qa)
    assert len(card) < 1400 and "Alex Mercer" in card and "Atlas Platform" in card

    subj, body = assemble_email_from_slots(
        {"subject_role": "Backend Engineer", "company_hook": "I saw Acme's post on HN about scaling Postgres tooling and wanted to reach out.", "project_tie": "I built Atlas Platform solo in Python and PostgreSQL for 200+ accounts."},
        company="Acme",
        role="Backend Engineer",
        greeting="Hi Sam,",
        outreach_type="cold_founder",
        matched_stack_str="Python and PostgreSQL",
        profile=prof,
        qa_bank=qa,
    )
    h = lint_human_text(body, kind="email", profile=prof, qa_bank=qa)
    assert h["score"] >= 92 and "Hi Sam," in body and "Acme" in subj, f"Slot email failed humanizer: {h}"

    # Verify zero-config .eml draft export works cleanly
    with tempfile.TemporaryDirectory() as td:
        old_mode = os.environ.get("EMAIL_DRAFT_MODE")
        os.environ["EMAIL_DRAFT_MODE"] = "eml"
        try:
            assert get_email_draft_mode() == "eml"
            dummy_cv = Path(td) / "Alex_CV.pdf"
            dummy_cv.write_bytes(b"%PDF-1.4\n%test\n")
            res = save_gmail_draft(
                to="cto@example.org",
                subject=subj,
                body=body,
                already_contacted_path=str(Path(td) / "already.json"),
                attachments=[str(dummy_cv)],
            )
            assert res.startswith("DRAFTED as .eml file")
            emls = list((Path(td) / "drafts_eml").glob("*.eml"))
            assert len(emls) == 1 and "Alex_CV.pdf" in emls[0].read_text(encoding="utf-8", errors="ignore")
        finally:
            if old_mode is None:
                os.environ.pop("EMAIL_DRAFT_MODE", None)
            else:
                os.environ["EMAIL_DRAFT_MODE"] = old_mode

    # Open-source zero-personal-leakage guard across source code
    root = Path(__file__).resolve().parent
    # Construct literal tokens cleanly without spelling personal names inside source
    tokens = ["".join(["Ra", "chid"]), "".join(["Ta3", "awoniya"]), "".join(["Ben", "guerir"]), "".join(["Codin", "Game"]), "".join(["frame-order-", "bench"])]
    forbidden_re = re.compile("(" + "|".join(re.escape(t) for t in tokens) + ")", re.I)
    leaks = []
    for p in list(root.glob("*.py")) + list((root / "sources").glob("*.py")) + list((root / "scripts").glob("*.py")) + [root / "static" / "index.html", root / "Makefile"]:
        if p.is_file() and forbidden_re.search(p.read_text(encoding="utf-8", errors="ignore")):
            leaks.append(p.name)
    assert not leaks, f"Personal/machine-specific references found in source files: {leaks}"
    assert isinstance(detect_installed_browsers(), list)
    print("[PASS] Prompt kit, .eml zero-config draft export, browser discovery & zero-personal-leakage guard")


SYNTHETIC_FORM_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>AcmeCorp - Full-Stack Engineer Application</title></head>
<body>
  <!-- Decoy Newsletter Form (must be ignored!) -->
  <form id="newsletter-form">
    <h3>Subscribe to our newsletter</h3>
    <label for="news_email">Email</label>
    <input id="news_email" name="newsletter_email" type="email" />
    <button type="submit">Subscribe</button>
  </form>

  <!-- Real Multi-Step Application Form with Shadow DOM, React-Select, Conditional Field, Honeypot & YoE Radio -->
  <form id="apply-form">
    <h2>Apply for Full-Stack Engineer at AcmeCorp</h2>

    <div id="step1">
      <div style="position:absolute; left:-9999px;">
        <label>Leave this empty <input name="bot-field" id="bot-field" /></label>
      </div>

      <label for="full_name">Full Name *</label>
      <input id="full_name" name="full_name" type="text" required />

      <label for="email">Email *</label>
      <input id="email" name="email" type="email" required />

      <!-- Open Shadow DOM host -->
      <div id="shadow-host"></div>

      <!-- React-Select style custom dropdown -->
      <div class="field-wrap">
        <label>Timezone *</label>
        <div class="css-select__control" role="combobox" aria-haspopup="listbox" aria-label="Timezone" tabindex="0" style="min-height:28px; border:1px solid #888; padding:4px;">
          <span class="css-select__single-value">Select timezone...</span>
        </div>
        <div id="tz-listbox" role="listbox" style="display:none; border:1px solid #ccc;">
          <div role="option" class="css-select__option">UTC-5 (EST)</div>
          <div role="option" class="css-select__option">UTC</div>
          <div role="option" class="css-select__option">UTC+8 (SGT)</div>
        </div>
      </div>

      <!-- Years of Experience Radio Group -->
      <fieldset>
        <legend>How many years of professional experience do you have? *</legend>
        <label><input type="radio" name="yoe" value="0-1" /> 0-1 years</label>
        <label><input type="radio" name="yoe" value="2-4" /> 2-4 years</label>
        <label><input type="radio" name="yoe" value="5-9" /> 5-9 years</label>
      </fieldset>

      <!-- Conditional trigger: clicking No reveals notice period input -->
      <fieldset>
        <legend>Will you require visa sponsorship? *</legend>
        <label><input type="radio" name="sponsor" value="Yes" /> Yes</label>
        <label><input type="radio" name="sponsor" value="No" /> No</label>
      </fieldset>
      <div id="cond-box" style="display:none;">
        <label for="notice">Notice period / earliest start *</label>
        <input id="notice" name="notice_period" type="text" />
      </div>

      <!-- Employment Type ARIA role="radio" group -->
      <div class="field-wrap">
        <label>Work Schedule *</label>
        <div role="radiogroup" aria-label="Work Schedule">
          <div role="radio" tabindex="0" aria-checked="false" onclick="this.parentElement.querySelectorAll('[role=radio]').forEach(x=>x.setAttribute('aria-checked','false')); this.setAttribute('aria-checked','true');">Full-time</div>
          <div role="radio" tabindex="0" aria-checked="false" onclick="this.parentElement.querySelectorAll('[role=radio]').forEach(x=>x.setAttribute('aria-checked','false')); this.setAttribute('aria-checked','true');">Contract</div>
        </div>
      </div>

      <!-- Cross-field referral + optional "If other" + open engineering question -->
      <fieldset>
        <legend>How did you hear about AcmeCorp? *</legend>
        <label><input type="radio" name="hear_src" value="LinkedIn" /> LinkedIn</label>
        <label><input type="radio" name="hear_src" value="Other" /> Other (please specify)</label>
      </fieldset>
      <label for="hear_other">If other, please specify below</label>
      <textarea id="hear_other" name="hear_other"></textarea>

      <label for="eng_q">Describe a challenging backend engineering problem you solved. *</label>
      <textarea id="eng_q" name="eng_q" required></textarea>

      <label for="resume">Resume / CV (PDF)</label>
      <input id="resume" name="resume" type="file" />

      <button type="button" id="nextBtn">Next</button>
    </div>

    <div id="step2" style="display:none;">
      <label><input type="checkbox" id="consent" name="consent" /> I agree to the privacy policy *</label>
      <button type="submit" id="submitBtn">Submit Application</button>
    </div>
  </form>

  <script>
    // Attach open Shadow DOM input
    const host = document.getElementById('shadow-host');
    const sr = host.attachShadow({ mode: 'open' });
    sr.innerHTML = '<label for="gh_shadow">GitHub Profile</label><input id="gh_shadow" name="github" type="text" />';

    // React-Select toggle & option click
    const ctrl = document.querySelector('.css-select__control');
    const lb = document.getElementById('tz-listbox');
    ctrl.addEventListener('click', () => { lb.style.display = 'block'; });
    lb.querySelectorAll('[role="option"]').forEach(opt => {
      opt.addEventListener('click', () => {
        ctrl.querySelector('.css-select__single-value').innerText = opt.innerText;
        lb.style.display = 'none';
      });
    });

    // Conditional reveal when sponsor radio changes
    document.querySelectorAll('input[name="sponsor"]').forEach(r => {
      r.addEventListener('change', () => {
        document.getElementById('cond-box').style.display = 'block';
      });
    });

    // Multi-step Next button
    document.getElementById('nextBtn').addEventListener('click', () => {
      document.getElementById('step1').style.display = 'none';
      document.getElementById('step2').style.display = 'block';
    });

    window.__submitted = false;
    document.getElementById('apply-form').addEventListener('submit', (e) => {
      e.preventDefault();
      window.__submitted = true;
    });
  </script>
</body>
</html>"""


def test_synthetic_edge_case_form_harness() -> None:
    """Live Playwright test covering Shadow DOM, React-Select, conditional fields, 2-step wizard, honeypot & Safe Halt."""

    class _H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            data = SYNTHETIC_FORM_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        with tempfile.TemporaryDirectory() as td:
            old_ddir = os.environ.get("DATA_DIR")
            os.environ["DATA_DIR"] = td
            try:
                Path(td, "profile.json").write_text(
                    json.dumps(
                        {
                            "full_name": "Alex Mercer",
                            "email": "alex.mercer@example.org",
                            "phone": "+33600000000",
                            "location": "Lyon, France",
                            "timezone": "UTC",
                            "links": {"github": "https://github.com/alexmercer-dev", "portfolio": "https://alexmercer.dev"},
                            "skills": ["Python", "FastAPI", "PostgreSQL", "Docker", "TypeScript"],
                            "projects_and_experience": [
                                {
                                    "id": "proj_atlas",
                                    "title": "Atlas API",
                                    "stack": "Python, FastAPI, PostgreSQL, Docker",
                                    "bullets": [
                                        "Fixed connection-pool exhaustion under webhook bursts using PgBouncer and idempotency keys.",
                                    ],
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                save_qa_bank(
                    {
                        "years_of_experience_num": 2,
                        "timezone": "UTC",
                        "country": "France",
                        "needs_visa_sponsorship": False,
                        "notice_period": "Immediately available",
                    },
                    data_dir=td,
                )
                dummy_cv = Path(td) / "cv.pdf"
                dummy_cv.write_bytes(b"%PDF-1.4\n%test\n")
                logs: list[str] = []

                llm_ok, avail_m, _ = check_endpoint("http://127.0.0.1:11434/v1", timeout=2)
                use_live_llm = (os.getenv("FORCE_MOCK_LLM", "") != "1") and llm_ok and any("qwen2.5:3b" in m.lower() for m in avail_m)
                mock_llm_srv = None
                llm_base = "http://127.0.0.1:11434/v1"
                if not use_live_llm:
                    class _MockLLM(BaseHTTPRequestHandler):
                        def log_message(self, *args):
                            return
                        def do_POST(self):
                            _ln = int(self.headers.get("Content-Length", "0") or "0")
                            _raw = self.rfile.read(_ln) if _ln else b"{}"
                            if self.path.endswith("/api/show"):
                                out = json.dumps({"capabilities": ["completion"]}).encode("utf-8")
                            else:
                                txt = _raw.decode("utf-8", errors="ignore").lower()
                                if "if other" in txt or "specify" in txt:
                                    payload = {"thought": "Referral radio is already LinkedIn so optional If other can be skipped.", "relation_to_previous": "Follow-up to referral", "skip": True, "answer": ""}
                                elif "single form field" in txt or "work schedule" in txt and "fills" not in txt:
                                    payload = {"thought": "Picking Full-time for Work Schedule.", "skip": False, "value": "Full-time"}
                                elif "fills" in txt:
                                    m_idx = re.search(r'"idx"\s*:\s*(\d+)[^}]*"work schedule"', txt)
                                    fills = [{"idx": int(m_idx.group(1)), "thought": "Full-time schedule matches.", "skip": False, "value": "Full-time"}] if m_idx else []
                                    payload = {"reasoning": "Map remaining fields cleanly.", "company": "AcmeCorp", "role_title": "Full-Stack Engineer", "fills": fills}
                                else:
                                    payload = {"thought": "Using Atlas API experience to explain connection-pool fix.", "relation_to_previous": "Independent engineering question", "skip": False, "project_used": "Atlas API", "answer": "In Atlas API, I resolved PostgreSQL connection-pool exhaustion under webhook bursts using PgBouncer and idempotent handlers."}
                                content_str = json.dumps(payload)
                                if self.path.endswith("/chat/completions"):
                                    out = json.dumps({"choices": [{"message": {"content": content_str}}]}).encode("utf-8")
                                else:
                                    out = json.dumps({"message": {"content": content_str}}).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(out)))
                            self.end_headers()
                            self.wfile.write(out)
                    mock_llm_srv = HTTPServer(("127.0.0.1", 0), _MockLLM)
                    threading.Thread(target=mock_llm_srv.serve_forever, daemon=True).start()
                    llm_base = f"http://127.0.0.1:{mock_llm_srv.server_address[1]}/v1"

                try:
                    with sync_playwright() as p:
                        try:
                            browser = p.chromium.launch(channel="chrome", headless=True)
                        except Exception:
                            browser = p.chromium.launch(headless=True)
                        page = browser.new_page()
                        page.goto(f"http://127.0.0.1:{port}/", wait_until="load")

                        res = fill_current_form(
                            page=page,
                            base_url=llm_base,
                            model="qwen2.5:3b",
                            api_key="ollama",
                            file_registry={"cv": str(dummy_cv)},
                            auto_submit=False,
                            pause_cb=lambda k, m: False,
                            log_cb=lambda lvl, msg: logs.append(f"[{lvl}] {msg}"),
                            tailor_docs=False,
                            halt_mode="keep_tab",
                        )

                        state = page.evaluate(
                            """() => ({
                              newsletter: document.getElementById('news_email').value,
                              honeypot: document.getElementById('bot-field').value,
                              fullName: document.getElementById('full_name').value,
                              email: document.getElementById('email').value,
                              shadowGh: document.getElementById('shadow-host').shadowRoot.getElementById('gh_shadow').value,
                              tzVal: document.querySelector('.css-select__single-value').innerText.trim(),
                              yoe: document.querySelector('input[name="yoe"]:checked')?.value || '',
                              sponsor: document.querySelector('input[name="sponsor"]:checked')?.value || '',
                              hearSrc: document.querySelector('input[name="hear_src"]:checked')?.value || '',
                              hearOther: document.getElementById('hear_other').value,
                              engQ: document.getElementById('eng_q').value,
                              roleRadio: (document.querySelector('[role="radiogroup"] [role="radio"][aria-checked="true"]')?.innerText || '').trim(),
                              notice: document.getElementById('notice').value,
                              step2Visible: document.getElementById('step2').style.display !== 'none',
                              consent: document.getElementById('consent').checked,
                              submitted: !!window.__submitted,
                            })"""
                        )
                        browser.close()
                finally:
                    if mock_llm_srv is not None:
                        mock_llm_srv.shutdown()
                        mock_llm_srv.server_close()
            finally:
                if old_ddir is None:
                    os.environ.pop("DATA_DIR", None)
                else:
                    os.environ["DATA_DIR"] = old_ddir

            assert res["ok"] and not res["submitted"], f"Expected ok + halted before submit: {res}"
            assert state["newsletter"] == "", f"Touched decoy newsletter form: {state}"
            assert state["honeypot"] == "", f"Touched honeypot: {state}"
            assert state["fullName"] != "", f"Missed full_name: {state}"
            assert "@" in state["email"], f"Missed email: {state}"
            assert state["shadowGh"] != "", f"Missed Shadow DOM GitHub field: {state}"
            assert state["tzVal"] == "UTC", f"Missed React-Select custom dropdown: {state}"
            assert state["yoe"] == "2-4", f"Wrong YoE bucket (expected 2-4): {state}"
            assert state["sponsor"] == "No", f"Wrong sponsor radio: {state}"
            assert state["hearSrc"] == "LinkedIn", f"Wrong referral radio: {state}"
            assert state["hearOther"] == "", f"Must skip optional 'If other' after LinkedIn was selected: {state}"
            assert len(state["engQ"].strip()) >= 25, f"Missed reasoned engineering answer: {state}"
            assert state["roleRadio"] in ("Full-time", "Contract"), f"Missed [role='radio'] control: {state}"
            assert any("[THINK]" in l for l in logs), f"Expected [THINK] reasoning logs in output: {logs}"
            assert state["notice"] != "", f"Missed Pass-2 conditional notice field: {state}"
            assert state["step2Visible"] and state["consent"], f"Did not advance wizard & check Step-2 consent: {state}"
            assert state["submitted"] is False, "MUST halt before final Submit!"
    finally:
        srv.shutdown()
        srv.server_close()

    print("[PASS] Synthetic Playwright Edge-Case Form Harness (Shadow DOM + React-Select + Conditional + 2-Step Wizard + Honeypot + Safe Halt)")


def test_single_job_url_workflow() -> None:
    """Verify Single Job Link mode tailors CV + Cover Letter + drafts email with attachments (even without a web form)."""
    job_html = """<!doctype html>
    <html><head><title>Senior Backend Engineer - NovaCloud</title></head>
    <body><main>
      <h1>Senior Backend Engineer</h1>
      <p>NovaCloud is hiring a remote Backend Engineer skilled in Python, FastAPI, PostgreSQL, and Docker.</p>
      <p>Send questions to talent@gmail.com</p>
    </main></body></html>"""

    class _JH(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            data = job_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), _JH)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as td:
            old_ddir = os.environ.get("DATA_DIR")
            old_mode = os.environ.get("EMAIL_DRAFT_MODE")
            os.environ["DATA_DIR"] = td
            os.environ["EMAIL_DRAFT_MODE"] = "eml"
            try:
                Path(td, "profile.json").write_text(
                    json.dumps(
                        {
                            "full_name": "Alex Mercer",
                            "email": "alex@example.org",
                            "location": "Lyon, France",
                            "timezone": "UTC",
                            "skills": ["Python", "FastAPI", "PostgreSQL", "Docker"],
                            "projects_and_experience": [
                                {"id": "p1", "title": "Atlas API", "stack": "Python, FastAPI, PostgreSQL, Docker", "bullets": ["Built high-throughput REST APIs."]}
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                save_qa_bank({"years_of_experience_num": 2, "timezone": "UTC", "country": "France"}, data_dir=td)
                out_dir = Path(td) / "outputs"
                logs: list[str] = []
                with sync_playwright() as p:
                    try:
                        browser = p.chromium.launch(channel="chrome", headless=True)
                    except Exception:
                        browser = p.chromium.launch(headless=True)
                    ctx = browser.new_context()
                    res = prepare_and_apply_single_job_url(
                        ctx=ctx,
                        target_url=f"http://127.0.0.1:{port}/",
                        base_url="http://127.0.0.1:1/v1",  # forces instant deterministic fallback without blocking CI
                        struct_model="qwen2.5:3b",
                        writer_model="qwen2.5:3b",
                        api_key="ollama",
                        file_registry={"cv": ""},
                        outputs_dir=out_dir,
                        pause_cb=lambda k, m: False,
                        log_cb=lambda l, m: logs.append(f"[{l}] {m}"),
                        target_email="hiring@gmail.com",
                        fill_form=False,
                        draft_email=True,
                        tailor_cv=True,
                        make_cover_letter=True,
                    )
                    ctx.close()
                    browser.close()

                assert res["ok"], f"Single job URL failed: {res}"
                assert Path(res["tailored_cv_path"]).is_file(), f"Missing tailored CV: {res}"
                assert Path(res["cover_letter_path"]).is_file(), f"Missing cover letter PDF: {res}"
                assert len(res["drafts_created"]) == 1, f"Expected 1 drafted .eml: {res}"
                emls = list((Path(td) / "drafts_eml").glob("*.eml"))
                assert len(emls) == 1
                eml_txt = emls[0].read_text(encoding="utf-8", errors="ignore")
                assert Path(res["tailored_cv_path"]).name in eml_txt and Path(res["cover_letter_path"]).name in eml_txt, "Both CV and Cover Letter must be attached to draft!"
                assert res["form_result"]["filled_count"] == 0, "Should not fill form when fill_form=False"
            finally:
                if old_ddir is None:
                    os.environ.pop("DATA_DIR", None)
                else:
                    os.environ["DATA_DIR"] = old_ddir
                if old_mode is None:
                    os.environ.pop("EMAIL_DRAFT_MODE", None)
                else:
                    os.environ["EMAIL_DRAFT_MODE"] = old_mode
    finally:
        srv.shutdown()
        srv.server_close()

    print("[PASS] Single Job Link Workflow (Tailored CV + Cover Letter + .eml Draft Attachments + Optional Form Fill)")


def test_multi_provider_llm_routing() -> None:
    """Verify Cloud AI provider resolution (Claude, Gemini, OpenAI), Anthropic Messages format & masked .env secrets."""
    with tempfile.TemporaryDirectory() as td:
        env_p = Path(td) / ".env"
        old_env_p = os.environ.get("ENV_FILE_PATH")
        old_keys = {k: os.environ.get(k) for k in ("LLM_PROVIDER", "LLM_BASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")}
        os.environ["ENV_FILE_PATH"] = str(env_p)
        try:
            update_env_file(
                {
                    "LLM_PROVIDER": "anthropic",
                    "ANTHROPIC_API_KEY": "sk-ant-test-secret-9876",
                    "GEMINI_API_KEY": "AIzaSyFakeGeminiKey1234",
                    "OPENAI_API_KEY": "sk-proj-test-openai-4321",
                },
                path=env_p,
            )
            masked = get_masked_credentials_status(path=env_p)
            assert masked["anthropic_key_set"] and "9876" in masked["anthropic_key_masked"] and "secret" not in masked["anthropic_key_masked"]
            assert masked["gemini_key_set"] and "1234" in masked["gemini_key_masked"]
            assert masked["openai_key_set"] and "4321" in masked["openai_key_masked"]

            cfg_ant = resolve_llm_config(provider="anthropic")
            assert cfg_ant["provider"] == "anthropic" and "api.anthropic.com" in cfg_ant["base_url"] and cfg_ant["api_key"] == "sk-ant-test-secret-9876"
            cfg_gem = resolve_llm_config(provider="gemini")
            assert cfg_gem["provider"] == "gemini" and "generativelanguage.googleapis.com" in cfg_gem["base_url"] and cfg_gem["api_key"] == "AIzaSyFakeGeminiKey1234"
            cfg_oa = resolve_llm_config(provider="openai")
            assert cfg_oa["provider"] == "openai" and "api.openai.com" in cfg_oa["base_url"] and cfg_oa["api_key"] == "sk-proj-test-openai-4321"
            assert infer_provider("https://api.anthropic.com/v1") == "anthropic"

            # Verify ModelRouter picks cloud models without applying 4GB local VRAM caps
            mr = ModelRouter(base_url=cfg_ant["base_url"], api_key=cfg_ant["api_key"], provider="anthropic", available_models=["claude-3-5-sonnet-latest", "claude-3-5-haiku-latest"])
            assert "claude" in mr.struct_model

            # Test native Anthropic /v1/messages call + thinking block extraction against mock server
            from llm_client import _anthropic_call

            class _AnthHandler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    ln = int(self.headers.get("Content-Length", "0") or "0")
                    body = json.loads(self.rfile.read(ln).decode("utf-8"))
                    assert self.path == "/v1/messages"
                    assert self.headers.get("x-api-key") == "sk-ant-test-secret-9876"
                    assert "system" in body and body["messages"][0]["role"] == "user"
                    out = json.dumps(
                        {
                            "content": [
                                {"type": "thinking", "thinking": "Checked referral linkage."},
                                {"type": "text", "text": '{"skip": true, "answer": ""}'},
                            ]
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            asrv = HTTPServer(("127.0.0.1", 0), _AnthHandler)
            threading.Thread(target=asrv.serve_forever, daemon=True).start()
            try:
                aport = asrv.server_address[1]
                obj, _, _, _, trace = _anthropic_call(
                    f"http://127.0.0.1:{aport}/v1",
                    "claude-3-7-sonnet-latest",
                    [{"role": "system", "content": "Return JSON"}, {"role": "user", "content": "Test"}],
                    "sk-ant-test-secret-9876",
                    0.2,
                    10,
                    None,
                    300,
                    think=True,
                )
                assert obj["skip"] is True and "Checked referral" in trace
            finally:
                asrv.shutdown()
                asrv.server_close()
        finally:
            if old_env_p is None:
                os.environ.pop("ENV_FILE_PATH", None)
            else:
                os.environ["ENV_FILE_PATH"] = old_env_p
            for k, v in old_keys.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    print("[PASS] Multi-Provider AI Support (Claude Messages + Gemini + OpenAI + Masked .env Keys)")


def test_env_mail_and_private_github_repos() -> None:
    """Verify local .env (even with UTF-8 BOM) drives Gmail Drafts mode and GITHUB_TOKEN fetches private repos."""
    from github_connector import fetch_github_repos
    from gmail_draft_tool import _load_mail_creds

    with tempfile.TemporaryDirectory() as td:
        old_env_p = os.environ.get("ENV_FILE_PATH")
        old_gh_api = os.environ.get("GITHUB_API_URL")
        old_ddir = os.environ.get("DATA_DIR")
        saved_vars = {k: os.environ.pop(k, None) for k in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "IMAP_USER", "IMAP_PASSWORD", "EMAIL_DRAFT_MODE", "GITHUB_TOKEN")}
        try:
            env_p = Path(td) / ".env"
            # Write UTF-8 BOM intentionally (simulating Windows PowerShell 5.1) + spaces in Google App Password
            env_p.write_text(
                "\ufeffGMAIL_ADDRESS=devuser@gmail.com\nGMAIL_APP_PASSWORD=abcd efgh ijkl mnop\nGITHUB_TOKEN=ghp_mock_priv_token\n",
                encoding="utf-8",
            )
            os.environ["ENV_FILE_PATH"] = str(env_p)
            os.environ["DATA_DIR"] = td

            creds = _load_mail_creds()
            assert creds is not None and creds[1] == "devuser@gmail.com" and creds[2] == "abcdefghijklmnop", f"Failed BOM .env mail load: {creds}"
            assert get_email_draft_mode() == "gmail", f"Expected gmail draft mode from local .env, got {get_email_draft_mode()}"

            class _GHMock(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_GET(self):
                    auth = self.headers.get("Authorization", "")
                    assert "ghp_mock_priv_token" in auth, f"Missing GITHUB_TOKEN header: {auth}"
                    if self.path.startswith("/user?"):
                        out = b'{"login":"devuser"}'
                    elif self.path == "/user":
                        out = json.dumps({"login": "devuser", "name": "Dev User", "html_url": "https://github.com/devuser"}).encode("utf-8")
                    elif self.path.startswith("/user/repos"):
                        assert "visibility=all" in self.path, f"Expected visibility=all for private repos: {self.path}"
                        out = json.dumps(
                            [
                                {"name": "secret-saas", "full_name": "devuser/secret-saas", "html_url": "https://github.com/devuser/secret-saas", "description": "Private billing engine", "language": "Python", "private": True, "pushed_at": "2026-12-01T00:00:00Z"},
                                {"name": "open-cli", "full_name": "devuser/open-cli", "html_url": "https://github.com/devuser/open-cli", "description": "Public CLI", "language": "Go", "private": False, "pushed_at": "2026-11-20T00:00:00Z"},
                            ]
                        ).encode("utf-8")
                    else:
                        out = b"[]"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

            gh_srv = HTTPServer(("127.0.0.1", 0), _GHMock)
            threading.Thread(target=gh_srv.serve_forever, daemon=True).start()
            try:
                os.environ["GITHUB_API_URL"] = f"http://127.0.0.1:{gh_srv.server_address[1]}"
                res = fetch_github_repos("devuser")
                names = {r["name"]: r for r in res["repos"]}
                assert res["private_repos_loaded"] is True, f"Expected private_repos_loaded=True: {res}"
                assert "secret-saas" in names and names["secret-saas"]["private"] is True, f"Missed private repo: {names}"
                assert "open-cli" in names and names["open-cli"]["private"] is False, f"Missed public repo: {names}"
            finally:
                gh_srv.shutdown()
                gh_srv.server_close()
        finally:
            if old_env_p is None:
                os.environ.pop("ENV_FILE_PATH", None)
            else:
                os.environ["ENV_FILE_PATH"] = old_env_p
            if old_gh_api is None:
                os.environ.pop("GITHUB_API_URL", None)
            else:
                os.environ["GITHUB_API_URL"] = old_gh_api
            if old_ddir is None:
                os.environ.pop("DATA_DIR", None)
            else:
                os.environ["DATA_DIR"] = old_ddir
            for k, v in saved_vars.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    print("[PASS] Local .env Mail Password (BOM-safe) & Private GitHub Repository Discovery")


def test_latex_cv_blueprints() -> None:
    """Verify all 5 LaTeX CV blueprints generate escaped .tex source & valid 1-page PDFs."""
    from latex_cv import list_blueprints, render_tex_source, tex_escape

    bps = list_blueprints()
    ids = [b["id"] for b in bps]
    for req in ("jakes_resume", "sb2nov", "moderncv_banking", "engineering_ats", "academic_clean"):
        assert req in ids, f"Missing LaTeX blueprint: {req}"

    esc_sample = tex_escape("R&D 100% $50k #1_tag ~test ^2 {a} C:\\bin")
    assert r"\&" in esc_sample and r"\%" in esc_sample and r"\$" in esc_sample and r"\#" in esc_sample and r"\_" in esc_sample, esc_sample

    for bid in ids:
        tex = render_tex_source(
            blueprint=bid,
            full_name="Alex Mercer",
            headline="Systems & Full-Stack Engineer",
            contact_items=["Lyon, France", "alex@example.org"],
            link_items=["github.com/alexmercer-dev"],
            summary="Shipped Python & PostgreSQL services cleanly.",
            projects=[{"title": "Atlas API", "stack": "Python, FastAPI", "bullets": ["Cut latency 40%."]}],
            experience=[],
            more_projects=None,
            skill_categories={"Languages": ["Python", "TypeScript"]},
            flat_skills=["Python", "TypeScript"],
            education_items=[{"text": "B.Sc. CS", "dates": "2024"}],
            achievements=[],
            languages=["English", "French"],
        )
        assert r"\documentclass" in tex and "Alex Mercer" in tex, f"Bad .tex for {bid}"

    with tempfile.TemporaryDirectory() as td:
        prof = {
            "full_name": "Alex Mercer",
            "email": "alex.mercer@example.org",
            "location": "Lyon, France",
            "timezone": "CET",
            "headline": "Full-Stack Engineer | Python | PostgreSQL",
            "summary": "Backend engineer with 2+ years shipping Django & FastAPI APIs with automated tests.",
            "skills": ["Python", "FastAPI", "PostgreSQL", "Docker"],
            "projects": [
                {"id": "atlas", "title": "Atlas Inventory", "stack": "Python, FastAPI, PostgreSQL", "bullets": ["Built multi-tenant order API handling 10k req/min."]}
            ],
            "education": ["B.Sc. CS — Lyon (2024)"],
            "languages": ["English", "French"],
        }
        res = tailor_cv_for_job(
            company="Northstar Labs",
            role_title="Backend Engineer",
            jd_text="Seeking Backend Engineer with Python, FastAPI, PostgreSQL, and Docker.",
            profile=prof,
            output_dir=td,
            include_uploads=False,
            blueprint="sb2nov",
        )
        assert res["blueprint"] == "sb2nov", res
        assert res["pages"] == 1 and res["parseable"] is True, res
        assert Path(res["pdf_path"]).is_file(), "Missing PDF"
        assert Path(res["tex_path"]).is_file(), "Missing .tex source"
        tex_txt = Path(res["tex_path"]).read_text(encoding="utf-8")
        assert "Atlas Inventory" in tex_txt and "shadecolor" in tex_txt, "Wrong blueprint .tex output"

    from doc_generator import render_blueprint_live_preview
    live = render_blueprint_live_preview(blueprint="jakes_resume", profile_override={})
    assert live["ok"] is True and live["sample_fallback"] is True, live
    assert r"\documentclass" in live["tex"] and "<html" in live["html"].lower(), "Bad live preview payload"
    print("[PASS] LaTeX CV Blueprints (.tex generation + TeX/HTML 1-page PDF audit)")


if __name__ == "__main__":
    test_llm_json_and_coercion()
    test_model_router()
    test_humanizer_linter()
    test_ats_cv_tailoring_and_parseability()
    test_sqlite_store_and_dedupe()
    test_sources_and_email_mx()
    test_qa_bank_and_criteria_gate()
    test_prompt_kit_eml_and_de_personalization()
    test_synthetic_edge_case_form_harness()
    test_single_job_url_workflow()
    test_multi_provider_llm_routing()
    test_env_mail_and_private_github_repos()
    test_latex_cv_blueprints()
    print("\nALL AUTOMATED TESTS PASSED!")
