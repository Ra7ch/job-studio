"""Universal 2-Stage Batched Job Hunter (Multi-Source APIs + Direct ATS Boards + SQLite + Local LLM).

Architecture tuned for local 3B-4B Ollama models on 4 GB VRAM:
- Stage 0 (Collect & Dedupe): Queries CAPTCHA-free programmatic feeds (Direct Greenhouse/Lever/Ashby
  watchlists, Himalayas, Jobicy, WeWorkRemotely, RemoteOK, HN Algolia, Lobste.rs, Remotive, Arbeitnow,
  Bing ATS dorks) + optional LinkedIn/Indeed Safe Mode, saving & deduplicating into SQLite (`jobs.db`).
- Deterministic Criteria Gate (`check_job_eligibility`): Audits geo/timezone/YoE/stack/exclusions
  BEFORE calling any LLM, logging exact rejection reasons in `jobs.db`.
- Stage 1 (Fast Structured Batch — `struct_model` hot in VRAM, e.g. qwen2.5:3b):
  Scores all eligible jobs in one uninterrupted batch with 0 model swaps, then resolves apply URLs
  and harvests ranked company emails.
- Stage 2 (Writing & Application Batch — `writer_model` hot in VRAM, e.g. gemma3:4b):
  At most ONE model swap per run. Generates ATS-optimized Tailored CV PDFs (`ats_tailor.py`),
  always-humanized MX-checked Gmail Drafts (`email_outreach.py`), and fills application forms in
  non-blocking Chrome tabs (`form_filler.py`) ready for human review & Submit.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page

from ats_tailor import tailor_cover_letter_for_job, tailor_cv_for_job
from email_outreach import (
    AGGREGATOR_DOMAINS,
    classify_and_rank_emails,
    discover_company_emails,
    draft_smart_outreach_email,
)
from form_filler import fill_current_form, inspect_form
from llm_client import LLM, chat_json
from model_router import ModelRouter
from profile_store import compact_profile_brief, default_criteria, load_profile
from prompt_kit import SCORE_FEWSHOT_BLOCK, build_candidate_fact_card
from qa_bank import load_qa_bank
from sources import (
    COUNTRY_MAJOR_CITIES,
    country_to_iso2,
    discover_ats_from_url,
    extract_emails_deobfuscated,
    fetch_arbeitnow,
    fetch_ats_watchlist_jobs,
    fetch_bing_ats_dorks,
    fetch_himalayas,
    fetch_hn_who_is_hiring,
    fetch_jobicy,
    fetch_lobsters_hiring,
    fetch_local_market_jobs,
    fetch_remoteok,
    fetch_remotive,
    fetch_weworkremotely,
    scrape_indeed_safe,
    scrape_linkedin_safe,
    search_bing_jobs,
)
from storage import extract_domain, get_store


def search_duckduckgo_in_browser(page: Page, query: str, max_results: int = 6) -> list[dict[str, Any]]:
    """Backwards-compatible web search helper using Bing + redirect decoding (avoids DDG CAPTCHAs)."""
    hits = search_bing_jobs(query, limit=max_results)
    if hits and page is not None:
        try:
            page.goto(hits[0]["url"], wait_until="domcontentloaded", timeout=15000)
        except Exception:
            pass
    return [{"title": h["title"], "url": h["url"], "snippet": h.get("description", "")} for h in hits]


def draft_outreach_for_lead(
    lead: dict[str, Any],
    fit: dict[str, Any],
    base_url: str,
    model: str,
    api_key: str,
    profile: dict[str, Any],
    already_path: str,
    tailor_cv: bool,
    outputs_dir: Path,
    log_cb: Callable[[str, str], None],
) -> str:
    """Backwards-compatible outreach helper routed through smart MX-checked humanized email_outreach."""
    llm = LLM(base_url, model, api_key)
    cv_path = ""
    if tailor_cv:
        try:
            cv_res = tailor_cv_for_job(
                company=str(fit.get("company") or lead.get("company") or "Company"),
                role_title=str(fit.get("role") or lead.get("role") or "Software Engineer"),
                jd_text=str(lead.get("text") or lead.get("description") or ""),
                llm=llm,
                profile=profile,
                output_dir=outputs_dir,
            )
            cv_path = cv_res["pdf_path"]
        except Exception:
            pass
    eres = draft_smart_outreach_email(
        job={
            "company": fit.get("company") or lead.get("company") or "",
            "title": fit.get("role") or lead.get("role") or "",
            "description": lead.get("text") or lead.get("description") or "",
        },
        to_email=str(lead.get("email") or ""),
        llm=llm,
        outreach_type="direct_apply",
        tailored_cv_path=cv_path,
        profile=profile,
        save_to_gmail=True,
    )
    msg = str(eres.get("message") or "")
    log_cb("GMAIL", msg)
    return msg

ATS_HOST_RE = re.compile(
    r"(ashbyhq\.com|greenhouse\.io|lever\.co|workable\.com|recruitee\.com|breezy\.hr|teamtailor|wellfound|smartrecruiters|bamboohr|myworkdayjobs)",
    re.I,
)

GEO_LOCK_RE = re.compile(
    r"(remote\s*[\(\[]\s*(?:uk|u\.k\.|united kingdom|us|usa|u\.s\.|us/canada|north america|canada|eu|eu only|europe only|eea|germany|france|poland|india|latam|apac|australia|est|pst|cst|mst|americas)\s*(?:only)?\s*[\)\]]|"
    r"\b(?:us|u\.s\.|usa|uk|u\.k\.|eu|canada|germany|india|australia|north america)\s+remote\b|"
    r"\bremote\s+(?:in|within)\s+(?:the\s+)?(?:us|u\.s\.|usa|united states|uk|united kingdom|canada|germany|eu)\b|"
    r"\b(?:us|u\.s\.|uk|u\.k\.|eu|canada|germany|india|australia|london|nyc|bay area|san francisco|berlin|paris|toronto)\s+(?:only|residents only|based only|timezone only|hours only)\b|"
    r"\bmust be (?:located|based|residing|authorized to work) in (?:the )?(?:us|u\.s\.|united states|uk|united kingdom|eu|european union|canada|germany|india)\b|"
    r"\b(?:u\.?s\.?\s*citizens?|citizenship required|green card|w-?2 only|onsite only|on-site only|in-person only|no remote|not remote|5 days in[- ]office)\b)",
    re.I,
)
GLOBAL_OPEN_RE = re.compile(
    r"\b(worldwide|global|remote\s*\(?(?:global|worldwide|anywhere)\)?|anywhere in the world|work from anywhere|open to all countries|emea|africa)\b",
    re.I,
)
COUNTRY_LIST_LOCK_RE = re.compile(r"\bremote\s*\(([^)]{2,60})\)", re.I)
YEARS_REQ_RE = re.compile(r"\b(\d{1,2})\s*\+\s*years?(?:\s+of)?\s+(?:experience|exp\b|software|engineering)", re.I)

def _job_matches_candidate_country(loc_text: str, profile: dict[str, Any]) -> bool:
    cand_loc = (profile.get("location") or "").strip().lower()
    if not cand_loc:
        return False
    tokens = [t.strip() for t in re.split(r"[,/|]+", cand_loc) if len(t.strip()) >= 3]
    iso2, country_disp = country_to_iso2(cand_loc)
    if country_disp and len(country_disp) >= 3:
        tokens.append(country_disp.lower())
    if iso2 and iso2 in COUNTRY_MAJOR_CITIES:
        tokens.extend(COUNTRY_MAJOR_CITIES[iso2])
    low = (loc_text or "").lower()
    if any(re.search(rf"\b{re.escape(tok)}\b", low) for tok in set(tokens)):
        return True
    if iso2 and re.search(rf"\bsmartrecruiters_{re.escape(iso2)}\b", low):
        return True
    return False

NOISY_ROLE_RE = re.compile(
    r"\b("
    r"servicenow|sap\b|salesforce|oracle erp|dynamics 365|peoplesoft|delmia|apriso|uipath|axway|atlassian|jira|"
    r"magento|wordpress|drupal|sharepoint|active directory|microsoft 365|m365|exchange|"
    r"t[eé]l[eé]communications?|telecom|cuivre|fibre|ftth|radio|ran\b|5g|4g|noc\b|automotive|autosar|"
    r"fedramp|federal|il5|clearance|ts/sci|rf\s+and\s+technical|surveillance|public\s+sector|"
    r"android|ios\b|swift|kotlin|xamarin|mainframe|cobol|as400|abap|"
    r"dach|russian\s+or\s+hebrew|serbia|novi\s+sad|turkey"
    r")\b",
    re.I,
)

US_ONLY_WWR_COMPANIES = {
    "clover health", "upgrade", "upstart", "mercury", "maven clinic", "doximity",
    "talkspace", "carrot", "beyondtrust", "smartsheet", "keeper security",
    "dropbox", "reddit", "pinterest", "zoominfo", "zoominfo technologies llc", "anthropic",
}

FIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_compatible": {"type": "boolean"},
        "fit_score": {"type": "integer"},
        "reason": {"type": "string"},
    },
    "required": ["is_compatible", "fit_score", "reason"],
}

QUERY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "search_keywords": {"type": "string"},
        "web_queries": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["search_keywords"],
}


def extract_emails_from_text(text: str) -> list[str]:
    ranked = classify_and_rank_emails(extract_emails_deobfuscated(text))
    return [r["email"] for r in ranked]


def pick_best_apply_url(urls: list[str]) -> str:
    if not urls:
        return ""

    def _rank(u: str) -> tuple[int, int]:
        score = 0
        low = u.lower()
        if ATS_HOST_RE.search(low):
            score += 50
        if re.search(r"/(apply|application|c/new)\b", low):
            score += 35
        if re.search(r"/(jobs|careers|positions|openings)/[^/?#]+", low):
            score += 25
        if "#" in low:
            score += 8
        if re.search(r"linkedin\.com/jobs/?(?:\?|$)", low) or "linkedin.com/jobs/search" in low:
            score -= 60
        elif re.search(r"/(jobs|careers)/?$", low):
            score += 5
        if any(x in low for x in ("github.com/", "youtube.com/", "youtu.be/", "linkedin.com/company/", "news.ycombinator.com")):
            score -= 20
        return (score, len(u))

    return max(urls, key=_rank)


def check_job_eligibility(
    lead: dict[str, Any],
    criteria: dict[str, Any],
    profile: dict[str, Any],
) -> tuple[bool, str]:
    """Deterministic eligibility gate returning (is_eligible, reason_code_and_detail)."""
    company = str(lead.get("company") or "")
    title = str(lead.get("title") or lead.get("role") or "")
    loc_raw = str(lead.get("location_raw") or lead.get("location") or "")
    desc = str(lead.get("description") or lead.get("text") or "")
    text = f"{company} | {title} | {loc_raw}\n{desc}"
    low = text.lower()
    header = f"{company} {title} {loc_raw}".lower()

    cand_loc = (profile.get("location") or "").lower()
    cand_country = cand_loc.split(",")[-1].strip() if cand_loc else ""
    allowed_locs = [x.lower().strip() for x in (criteria.get("allowed_locations") or []) if x.strip()]
    source = str(lead.get("source") or "").lower()
    is_local_country = _job_matches_candidate_country(f"{loc_raw} {title} {source}", profile)

    # 0. Block known US-only WWR companies & noisy non-matching stacks (ERP/ServiceNow/Telecom/FedRAMP/Mobile-only)
    if source == "weworkremotely" and company.strip().lower() in US_ONLY_WWR_COMPANIES:
        return False, f"rejected_geo: US-only employer on WWR ({company[:40]})"
    if NOISY_ROLE_RE.search(f"{title} {loc_raw}"):
        return False, f"rejected_stack: unrelated domain/region ({title[:55]})"

    # 1. Geo / remote check (always allow jobs directly inside the candidate's own country)
    if criteria.get("require_remote_compatible", True) and not is_local_country:
        # 1A. Structured location_raw from ATS/APIs takes precedence over casual words like "global customers" in description
        if loc_raw:
            loc_low = loc_raw.lower()
            loc_explicitly_open = any(tok in loc_low for tok in ("worldwide", "anywhere", "global", "emea", "africa", cand_country or "___"))
            if not loc_explicitly_open:
                locked_region = re.search(
                    r"\b(united states|usa|us only|u\.s\.|north america|namer|noram|americas only|uk only|united kingdom|hybrid\s*\(uk\)|canada only|australia|india|noida|germany|brazil|latam|apac|europe only|eu only|los angeles|san francisco|foster city|bay area|california|new york|seattle|austin|boston|chicago|texas|virginia)\b",
                    loc_low,
                ) or re.search(r",\s*(?:CA|NY|WA|TX|MA|IL|CO|GA|FL|VA|NC|OR|PA|NJ|AZ|UT)\b", loc_raw)
                if locked_region and not any(
                    tok in loc_low for tok in allowed_locs if tok not in ("remote", "worldwide", "global", "anywhere", "async", "utc", "europe")
                ):
                    return False, f"rejected_geo: structured location restricted ({loc_raw[:55]})"

        has_global = bool(GLOBAL_OPEN_RE.search(text)) or (bool(cand_country) and cand_country in low)

        geo_hit = GEO_LOCK_RE.search(text)
        if geo_hit and not has_global:
            locked_phrase = geo_hit.group(0).lower()
            explicitly_allowed = any(tok in locked_phrase for tok in allowed_locs if tok not in ("remote", "worldwide", "global", "anywhere", "async"))
            if not explicitly_allowed:
                return False, f"rejected_geo: {geo_hit.group(0).strip()}"

        if not has_global:
            for cl in COUNTRY_LIST_LOCK_RE.finditer(text[:600]):
                inner = cl.group(1).lower().strip()
                if not inner or inner in ("full-time", "part-time", "contract", "hybrid"):
                    continue
                if not any(tok in inner for tok in allowed_locs if tok != "remote"):
                    return False, f"rejected_geo: Remote ({cl.group(1).strip()})"

        if "remote" not in low and "worldwide" not in low and "anywhere" not in low and not (cand_country and cand_country in low):
            return False, "rejected_geo: no remote option mentioned"
        if re.search(r"\b(?:[2-5]\s+days?\s+(?:a|per)\s+week|in[- ]office\s+[2-5]\s+days?|hybrid\s+(?:in|at)\s+(?:our\s+)?(?:foster city|san francisco|new york|seattle|london|hq))\b", low):
            return False, "rejected_geo: hybrid in-office attendance required outside candidate country"

    # 2. Exclude keywords check
    excludes = [x.lower().strip() for x in (criteria.get("exclude_keywords") or []) if x.strip()]
    for kw in excludes:
        if len(kw) < 2:
            continue
        if re.search(rf"\b{re.escape(kw)}\b", low):
            return False, f"rejected_exclude: matched '{kw}'"

    # 3. Years-of-experience & seniority title sanity check
    max_yoe = int(criteria.get("max_years_required", 5) or 5)
    if max_yoe <= 5 and re.search(
        r"\b(staff|principal|distinguished|director|vp|vice\s+president|head\s+of|chief\s+technology|cto|engineering\s+manager|senior\s+manager)\b",
        title.lower(),
    ):
        return False, f"rejected_yoe: executive/staff title ({title[:55]})"
    for m in YEARS_REQ_RE.finditer(text):
        yrs = int(m.group(1))
        if yrs >= max_yoe + 2:
            return False, f"rejected_yoe: requires {yrs}+ years (max={max_yoe + 1})"

    # 4. Primary stack match check
    must_any = [x.lower().strip() for x in (criteria.get("must_match_any") or []) if x.strip()]
    if must_any and not any(tok in low for tok in must_any):
        return False, "rejected_stack: no overlap with target stack"

    # 5. Pure non-engineering title guard
    if re.search(
        r"\b(account executive|sales manager|business development|marketing manager|people team|hr partner|finance manager|recruiter|customer success)\b",
        header,
    ) and not re.search(r"\b(engineer|developer|software|backend|full.?stack|systems|devops|ai|ml|architect)\b", header):
        return False, "rejected_role: non-engineering title"

    return True, "eligible"


def crawl_page_for_emails_and_apply(page: Page, url: str) -> dict[str, Any]:
    """Visit a job posting/company page briefly to harvest verified emails and direct apply/ATS links."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=22000)
        page.wait_for_timeout(1200)
        data = page.evaluate(
            """() => {
              const txt = (document.body ? document.body.innerText : '').slice(0, 8000);
              const mailtos = Array.from(document.querySelectorAll('a[href^="mailto:"]')).map(a => a.href.replace(/^mailto:/i, '').split('?')[0]);
              const links = Array.from(document.querySelectorAll('a[href]')).map(a => ({
                href: a.href,
                text: (a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 80)
              })).filter(x => x.href.startsWith('http'));
              return {txt, mailtos, links, finalUrl: location.href};
            }"""
        )
    except Exception:
        return {"emails": [], "apply_links": [], "text": "", "final_url": url}

    raw_emails = list(data.get("mailtos") or []) + extract_emails_deobfuscated(data.get("txt") or "")
    ranked = classify_and_rank_emails(raw_emails, company_domain=extract_domain(data.get("finalUrl") or url))

    apply_candidates: list[str] = []
    for lk in data.get("links") or []:
        href = lk["href"]
        ltxt = lk["text"].lower()
        hlow = href.lower()
        if any(agg in hlow for agg in ("facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com")):
            continue
        if ATS_HOST_RE.search(hlow) or re.search(r"\b(apply|application|careers?|jobs?|join\s+us|open\s+roles?)\b", ltxt):
            apply_candidates.append(href)
            discover_ats_from_url(href)

    best_apply = pick_best_apply_url(apply_candidates)
    return {
        "emails": [r["email"] for r in ranked],
        "ranked_emails": ranked,
        "apply_links": ([best_apply] + [u for u in apply_candidates if u != best_apply]) if best_apply else [],
        "text": data.get("txt") or "",
        "final_url": data.get("finalUrl") or url,
    }


NON_FORM_URL_RE = re.compile(
    r"(news\.ycombinator\.com|ycombinator\.com/apply|apply\.ycombinator\.com|account\.ycombinator\.com|/login\b|/signin\b|/authwall\b)",
    re.I,
)


def _drill_to_form_on_page(form_page: Page, log_cb: Callable[[str, str], None]) -> tuple[bool, str, dict[str, Any]]:
    """Inspect `form_page` and drill up to 3 hops to locate an application form. Returns (has_form, err_reason, form_info)."""
    info: dict[str, Any] = {"fields": [], "title": "", "url": form_page.url or "", "headerText": ""}
    for _hop in range(3):
        if NON_FORM_URL_RE.search(form_page.url or ""):
            return False, "Redirected to non-application URL (login/YC).", info
        btxt = (form_page.title() + " " + (form_page.inner_text("body")[:600] if form_page.locator("body").count() else "")).lower()
        if any(k in btxt for k in ("attention required!", "sorry, you have been blocked", "verify you are human")):
            log_cb("INFO", f"Anti-bot/Cloudflare gate on {form_page.url}; skipping (never bypassing).")
            return False, "Anti-bot/Cloudflare gate on target site", info

        if "linkedin.com/jobs/" in (form_page.url or "").lower():
            opened_easy = False
            try:
                easy_btn = form_page.get_by_role("button", name=re.compile(r"easy\s*apply", re.I)).first
                if easy_btn.count() > 0 and easy_btn.is_visible():
                    log_cb("STEP", f"Clicking LinkedIn Easy Apply on {form_page.url[:80]}")
                    easy_btn.click()
                    form_page.wait_for_selector(
                        'dialog input, dialog select, dialog button, [role="dialog"] input, [role="dialog"] select, [role="dialog"] button, [data-testid="dialog"] input',
                        timeout=6000,
                    )
                    form_page.wait_for_timeout(800)
                    opened_easy = True
            except Exception:
                pass
            if opened_easy:
                info = inspect_form(form_page)
                return True, "", info
            if "/jobs/view/" in (form_page.url or "").lower():
                try:
                    ext_href = form_page.evaluate(
                        """() => {
                            const a = Array.from(document.querySelectorAll('a[href]')).find(x =>
                                /apply/i.test(x.innerText || x.getAttribute('aria-label') || '') &&
                                !/linkedin\\.com\\/jobs/i.test(x.href || '')
                            );
                            return a ? a.href : '';
                        }"""
                    )
                    if ext_href:
                        from urllib.parse import parse_qs, unquote, urlparse
                        if "linkedin.com/safety/go" in ext_href:
                            qs = parse_qs(urlparse(ext_href).query)
                            if qs.get("url"):
                                ext_href = unquote(qs["url"][0])
                        if ext_href and "linkedin.com/jobs" not in ext_href.lower():
                            log_cb("STEP", f"Following external LinkedIn Apply link: {ext_href[:85]}")
                            form_page.goto(ext_href, wait_until="domcontentloaded", timeout=22000)
                            form_page.wait_for_timeout(1200)
                            continue
                except Exception:
                    pass
                return False, "LinkedIn job has no Easy Apply modal and no resolvable external ATS link.", info
            return False, "Skipped generic LinkedIn jobs page (not an application form).", info

        for btn_pat in (re.compile(r"^apply(\s+(now|here|for\s+this(\s+job|\s+role|\s+position)?))?$", re.I), re.compile(r"^engineering$", re.I)):
            try:
                btn = form_page.get_by_role("button", name=btn_pat).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click()
                    form_page.wait_for_timeout(700)
            except Exception:
                pass

        info = inspect_form(form_page)
        has_ats_iframe = any(
            any(k in (fr.url or "").lower() for k in ("ashby", "greenhouse", "lever", "recruitee", "workable", "typeform", "tally", "airtable", "workday"))
            for fr in form_page.frames
        )
        if len(info["fields"]) >= 2 or has_ats_iframe:
            return True, "", info

        try:
            links = form_page.evaluate(
                """() => Array.from(document.querySelectorAll('a[href]')).map(a => ({
                  href: a.href, text: (a.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 80)
                })).filter(x => x.href.startsWith('http'))"""
            )
            cands = [
                lk["href"]
                for lk in (links or [])
                if lk["href"] != form_page.url
                and (
                    ATS_HOST_RE.search(lk["href"])
                    or re.search(r"\b(apply|application|software|engineer|developer|full.?stack|backend|careers?|jobs?)\b", lk["text"], re.I)
                )
            ]
            next_url = pick_best_apply_url(cands)
            if next_url and next_url != form_page.url:
                log_cb("STEP", f"Drilling to application page: {next_url[:85]}")
                form_page.goto(next_url, wait_until="domcontentloaded", timeout=22000)
                form_page.wait_for_timeout(1300)
                continue
        except Exception:
            pass
        break
    return len(info.get("fields") or []) >= 1, "", info


def _infer_single_job_meta(page: Page, target_url: str) -> dict[str, Any]:
    """Extract company, role title, description, and contact emails from a live job page."""
    snap = page.evaluate(
        """() => {
          const h1 = document.querySelector('h1');
          const mainEl = document.querySelector('main, article, [role="main"]') || document.body;
          const mailtos = Array.from(document.querySelectorAll('a[href^="mailto:"]'))
            .map(a => (a.getAttribute('href') || '').replace(/^mailto:/i, '').split('?')[0].trim())
            .filter(Boolean);
          return {
            url: location.href,
            title: document.title || '',
            h1: h1 ? h1.innerText.trim() : '',
            text: (mainEl ? mainEl.innerText : '').trim().slice(0, 4500),
            mailtos,
          };
        }"""
    )
    raw_title = str(snap.get("title") or "").strip()
    h1_text = str(snap.get("h1") or "").strip()
    body_text = str(snap.get("text") or "").strip()
    cur_url = str(snap.get("url") or target_url)

    # Extract company from ATS URL slug if available, else title/host
    company = ""
    ats_slug = re.search(r"(?:jobs\.ashbyhq\.com|boards\.greenhouse\.io|jobs\.lever\.co|apply\.workable\.com)/([^/?#]+)", cur_url, re.I)
    if ats_slug and ats_slug.group(1).lower() not in ("jobs", "embed", "v1"):
        company = re.sub(r"[-_]+", " ", ats_slug.group(1)).strip().title()
    parts = [p.strip() for p in re.split(r"\s*[|—–]\s*|\s+-\s+|\s+@\s+", raw_title) if p.strip()]
    generic_seg = re.compile(r"^(apply(\s+now)?|application|careers?|jobs?|job\s+openings?|remote|home)$", re.I)
    clean_parts = [p for p in parts if not generic_seg.match(p)]
    if not company:
        if len(clean_parts) >= 2:
            company = clean_parts[-1] if re.search(r"(engineer|developer|architect|lead|intern|designer|manager)", clean_parts[0], re.I) else clean_parts[0]
        elif clean_parts:
            company = clean_parts[0]
        else:
            host = re.sub(r"^www\.", "", extract_domain(cur_url) or "TargetCompany")
            company = re.sub(r"\..*$", "", host).title() or "TargetCompany"

    role_title = ""
    if h1_text and 3 <= len(h1_text) <= 90 and h1_text.lower() != company.lower():
        role_title = re.sub(r"\s*\|\s*.*$", "", h1_text).strip()
    if not role_title:
        role_title = next((p for p in clean_parts if p.lower() != company.lower()), "") or "Software Engineer"

    found_emails = list(dict.fromkeys((snap.get("mailtos") or []) + extract_emails_deobfuscated(body_text)))
    return {
        "url": cur_url,
        "company": company[:60],
        "title": role_title[:90],
        "description": body_text,
        "emails": found_emails,
        "domain": extract_domain(cur_url),
    }


def prepare_and_apply_single_job_url(
    ctx: BrowserContext,
    target_url: str,
    base_url: str,
    struct_model: str,
    writer_model: str,
    api_key: str,
    file_registry: dict[str, str],
    outputs_dir: Path,
    pause_cb: Callable[[str, str], bool],
    log_cb: Callable[[str, str], None],
    target_email: str = "",
    fill_form: bool = True,
    draft_email: bool = True,
    tailor_cv: bool = True,
    make_cover_letter: bool = True,
    attach_cv_on_cold: bool = True,
    auto_submit: bool = False,
    form_thinking: bool = True,
    review_tabs: list[tuple[Page, str]] | None = None,
    model_mode: str = "single",
) -> dict[str, Any]:
    """Process a single user-supplied job URL: scrape JD, tailor CV + Cover Letter, optionally draft email & fill form if present."""
    if NON_FORM_URL_RE.search(target_url or ""):
        return {"ok": False, "reason": "Skipped non-application URL (HN/YC/login page)."}

    profile = load_profile()
    qa_bank = load_qa_bank(profile=profile)
    router = ModelRouter(base_url=base_url, api_key=api_key, mode=model_mode, struct_model=struct_model, writer_model=writer_model)
    writer_llm = router.for_writing()
    store = get_store()

    job_page = ctx.new_page()
    try:
        job_page.bring_to_front()
    except Exception:
        pass
    try:
        job_page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
        try:
            job_page.wait_for_selector("main, article, h1, input:not([type='hidden']), textarea, select, iframe", timeout=6000)
        except Exception:
            pass
        job_page.wait_for_timeout(1100)
    except Exception as exc:
        job_page.close()
        return {"ok": False, "reason": f"Navigation error: {exc}"}

    btxt = (job_page.title() + " " + (job_page.inner_text("body")[:600] if job_page.locator("body").count() else "")).lower()
    if any(k in btxt for k in ("attention required!", "sorry, you have been blocked", "verify you are human")):
        job_page.close()
        return {"ok": False, "reason": "Blocked by Cloudflare/anti-bot gate on target page (never bypassing)."}

    meta = _infer_single_job_meta(job_page, target_url)
    company = meta["company"]
    role_title = meta["title"]
    jd_text = meta["description"]
    found_emails = list(meta["emails"])
    if target_email.strip() and target_email.strip() not in found_emails:
        found_emails.insert(0, target_email.strip())

    job_row, _ = store.upsert_job(
        {
            "company": company,
            "title": role_title,
            "source": "direct_url",
            "url": target_url,
            "apply_url": meta["url"],
            "domain": meta["domain"],
            "description": jd_text,
            "emails": found_emails,
            "fit_score": 9,
            "fit_reason": "Single job URL submitted manually",
            "eligibility_status": "eligible",
            "status": "queued",
        }
    )
    log_cb("STEP", f"Analyzed single job URL: {role_title} @ {company} (emails={found_emails or ['none']})")

    job_files = dict(file_registry)
    generated_files: list[str] = []
    drafts_created: list[str] = []
    cv_path = ""
    cl_path = ""
    ats_pct = 0.0
    h_score = 100

    if tailor_cv:
        try:
            cv_res = tailor_cv_for_job(
                company=company,
                role_title=role_title,
                jd_text=jd_text,
                llm=writer_llm,
                profile=profile,
                qa_bank=qa_bank,
                output_dir=outputs_dir,
            )
            cv_path = cv_res["pdf_path"]
            ats_pct = float(cv_res.get("ats_score_pct") or 0.0)
            h_score = min(h_score, int(cv_res.get("humanize_score") or 100))
            job_files["tailored_cv"] = cv_path
            job_files["_tailored_for_" + target_url] = "1"
            job_files["_tailored_for_" + meta["url"]] = "1"
            generated_files.append(cv_path)
            log_cb("DOC", f"ATS-Tailored CV PDF: {cv_res['filename']} (ATS {ats_pct:.0f}%, Humanize {cv_res['humanize_score']}/100)")
        except Exception as exc:
            log_cb("ERROR", f"ATS CV tailoring skipped: {exc}")

    if make_cover_letter:
        try:
            cl_res = tailor_cover_letter_for_job(
                company=company,
                role_title=role_title,
                jd_text=jd_text,
                llm=writer_llm,
                profile=profile,
                qa_bank=qa_bank,
                output_dir=outputs_dir,
            )
            if cl_res.get("pdf_path"):
                cl_path = cl_res["pdf_path"]
                job_files["cover_letter"] = cl_path
                generated_files.append(cl_path)
            if cl_res.get("body"):
                job_files["_cover_letter_text"] = cl_res["body"]
            h_score = min(h_score, int(cl_res.get("humanize_score") or 100))
            if cl_res.get("filename"):
                log_cb("DOC", f"Humanized Cover Letter PDF: {cl_res['filename']} ({cl_res.get('humanize_score', 100)}/100)")
        except Exception as exc:
            log_cb("ERROR", f"Cover letter generation failed: {exc}")

    store.update_job(
        job_row["id"],
        tailored_cv_path=cv_path,
        cover_letter_path=cl_path,
        ats_score_pct=ats_pct,
        humanize_score=h_score,
    )

    draft_msg = ""
    if draft_email:
        chosen_email = target_email.strip()
        outreach_type = "direct_apply"
        if not chosen_email and found_emails:
            ranked = classify_and_rank_emails(found_emails, company_domain=meta["domain"] or "")
            if ranked:
                chosen_email = ranked[0]["email"]
                outreach_type = ranked[0]["outreach_type"]
            else:
                chosen_email = found_emails[0]
        if chosen_email:
            eres = draft_smart_outreach_email(
                job=job_row,
                to_email=chosen_email,
                llm=writer_llm,
                outreach_type=outreach_type,
                tailored_cv_path=cv_path,
                cover_letter_path=cl_path,
                attach_cv_on_cold=attach_cv_on_cold,
                profile=profile,
                qa_bank=qa_bank,
                save_to_gmail=True,
            )
            draft_msg = str(eres.get("message") or "")
            log_cb("GMAIL", f"[{company}] -> {chosen_email}: {draft_msg}")
            if draft_msg.startswith("DRAFTED"):
                drafts_created.append(draft_msg)
        else:
            log_cb("INFO", f"No Target Email provided or found on {company} page; skipped email draft.")

    form_res: dict[str, Any] = {"ok": False, "filled_count": 0, "submitted": False}
    if fill_form:
        has_form, err_reason, _ = _drill_to_form_on_page(job_page, log_cb)
        if has_form:
            job_files["_tailored_for_" + (job_page.url or "")] = "1"
            form_res = fill_current_form(
                page=job_page,
                base_url=base_url,
                model=router.struct_model,
                writer_model=router.writer_model,
                api_key=api_key,
                file_registry=job_files,
                auto_submit=auto_submit,
                pause_cb=pause_cb,
                log_cb=log_cb,
                tailor_docs=False,  # CV & Cover Letter already tailored cleanly above
                outputs_dir=outputs_dir,
                halt_mode="keep_tab",
                company_hint=company,
                role_hint=role_title,
                jd_hint=jd_text,
                form_thinking=form_thinking,
            )
            if form_res.get("ok"):
                new_status = "submitted" if form_res.get("submitted") else "ready_to_submit"
                store.update_job(job_row["id"], status=new_status, apply_url=job_page.url or meta["url"])
                if review_tabs is not None and not form_res.get("submitted"):
                    review_tabs.append((job_page, f"{role_title} @ {company} ({job_page.url})"))
            else:
                try:
                    job_page.close()
                except Exception:
                    pass
        else:
            log_cb("INFO", f"No fillable web form found on URL ({err_reason or 'no form inputs'}); CV/Cover Letter/Draft preserved.")
            try:
                job_page.close()
            except Exception:
                pass
    else:
        log_cb("INFO", "Fill Application Forms is unchecked — prepared CV/Cover Letter/Draft without filling a form.")
        try:
            job_page.close()
        except Exception:
            pass

    return {
        "ok": bool(cv_path or cl_path or drafts_created or form_res.get("ok")),
        "company": company,
        "role": role_title,
        "tailored_cv_path": cv_path,
        "cover_letter_path": cl_path,
        "generated_files": generated_files,
        "drafts_created": drafts_created,
        "draft_message": draft_msg,
        "form_result": form_res,
        "submitted": bool(form_res.get("submitted")),
    }


def _open_form_and_fill_in_new_tab(
    ctx: BrowserContext,
    apply_url: str,
    base_url: str,
    struct_model: str,
    writer_model: str,
    api_key: str,
    file_registry: dict[str, str],
    auto_submit: bool,
    pause_cb: Callable[[str, str], bool],
    log_cb: Callable[[str, str], None],
    outputs_dir: Path,
    company_hint: str = "",
    role_hint: str = "",
    jd_hint: str = "",
    form_thinking: bool = True,
) -> tuple[Page | None, dict[str, Any]]:
    """Open `apply_url` in a fresh Chrome tab, drill up to 3 hops through career/apply links,
    and fill using non-blocking `keep_tab` mode.
    """
    if NON_FORM_URL_RE.search(apply_url or ""):
        return None, {"ok": False, "reason": "Skipped non-application URL (HN/YC/login page)."}

    form_page = ctx.new_page()
    try:
        form_page.bring_to_front()
    except Exception:
        pass
    try:
        form_page.goto(apply_url, wait_until="domcontentloaded", timeout=25000)
        try:
            form_page.bring_to_front()
        except Exception:
            pass
        try:
            form_page.wait_for_selector("input:not([type='hidden']), textarea, select, iframe", timeout=7000)
        except Exception:
            pass
        form_page.wait_for_timeout(1200)
    except Exception as exc:
        form_page.close()
        return None, {"ok": False, "reason": f"Navigation error: {exc}"}

    has_form, err_reason, _ = _drill_to_form_on_page(form_page, log_cb)
    if err_reason or not has_form:
        form_page.close()
        return None, {"ok": False, "reason": err_reason or "No application form fields found on this page."}

    fres = fill_current_form(
        page=form_page,
        base_url=base_url,
        model=struct_model,
        writer_model=writer_model,
        api_key=api_key,
        file_registry=dict(file_registry),
        auto_submit=auto_submit,
        pause_cb=pause_cb,
        log_cb=log_cb,
        tailor_docs=True,
        outputs_dir=outputs_dir,
        halt_mode="keep_tab",
        company_hint=company_hint,
        role_hint=role_hint,
        jd_hint=jd_hint,
        form_thinking=form_thinking,
    )
    if not fres.get("ok"):
        try:
            form_page.close()
        except Exception:
            pass
        return None, fres
    return form_page, fres


def _deterministic_fit_score(job: dict[str, Any], profile: dict[str, Any], criteria: dict[str, Any]) -> int:
    """Compute a grounded 0-10 fit baseline from verified candidate skills, role title, and geo."""
    title = str(job.get("title") or "").lower()
    desc = str(job.get("description") or "")[:1500].lower()
    loc = str(job.get("location_raw") or "").lower()
    blob = f"{title} {desc}"

    score = 5.5
    # Role alignment
    if re.search(r"\b(full[\s-]?stack|fullstack|backend|back[\s-]?end|software engineer|web developer|d[eé]veloppeur|founding engineer|product engineer|ai engineer|qa automation|playwright|solutions? engineer)\b", title):
        score += 1.5
    if re.search(r"\b(junior|graduate|entry|mid|intern|pfe)\b", title):
        score += 0.8
    # Stack overlap against candidate skills
    cand_skills = [str(s).lower().strip() for s in (profile.get("skills") or []) if len(str(s).strip()) >= 2]
    hits = 0
    for sk in cand_skills:
        if re.search(rf"(?<![a-z0-9]){re.escape(sk)}(?![a-z0-9])", blob):
            hits += 1
    score += min(2.4, hits * 0.45)
    # Local country / direct email bonus
    if _job_matches_candidate_country(loc, profile):
        score += 0.6
    if job.get("emails"):
        score += 0.4
    return max(1, min(10, int(round(score))))


def _expand_sources(sources: list[str]) -> list[str]:
    """Expand friendly source groups ('boards', 'hn', 'local_country', 'all', 'fast') into collectors."""
    expanded: list[str] = []
    for s in sources or ["local_country", "ats_boards", "boards", "hn"]:
        low = str(s).strip().lower()
        if low in ("all", "fast"):
            expanded.extend(["local_country", "ats_boards", "himalayas", "jobicy", "weworkremotely", "remoteok", "hn_hiring", "lobsters", "remotive", "arbeitnow", "bing_ats"])
        elif low in ("local_country", "local", "morocco", "ma"):
            expanded.append("local_country")
        elif low == "boards":
            expanded.extend(["himalayas", "jobicy", "weworkremotely", "remoteok", "remotive", "arbeitnow"])
        elif low in ("hn", "startups", "cto"):
            expanded.extend(["hn_hiring", "lobsters"])
        elif low in ("ats", "ats_boards"):
            expanded.append("ats_boards")
        elif low in ("web", "bing", "bing_ats"):
            expanded.append("bing_ats")
        else:
            expanded.append(low)
    return list(dict.fromkeys(expanded))


def run_hunt_mission(
    ctx: BrowserContext,
    page: Page,
    goal: str,
    sources: list[str],
    base_url: str,
    model: str,
    api_key: str,
    max_leads: int,
    draft_emails: bool,
    fill_forms: bool,
    auto_submit: bool,
    outputs_dir: Path,
    already_path: str,
    file_registry: dict[str, str],
    pause_cb: Callable[[str, str], bool],
    log_cb: Callable[[str, str], None],
    stop_check: Callable[[], bool],
    review_tabs: list[tuple[Page, str]] | None = None,
    model_mode: str = "batched",
    writer_model: str = "",
    attach_cv_on_cold: bool = False,
    form_thinking: bool = True,
) -> dict[str, Any]:
    """2-Stage Batched Job Hunt: Collect -> SQLite Dedupe -> Criteria Gate -> Stage 1 Score -> Stage 2 Write/Apply."""
    profile = load_profile()
    qa_bank = load_qa_bank(profile=profile)
    criteria = {**default_criteria(), **(profile.get("criteria") or {})}
    min_score = int(criteria.get("min_fit_score", 7) or 7)
    profile_brief = compact_profile_brief(profile)
    store = get_store()

    router = ModelRouter(
        base_url=base_url,
        api_key=api_key,
        mode=model_mode,
        struct_model=model,
        writer_model=writer_model,
    )
    struct_llm = router.for_structured()
    writer_llm = router.for_writing()
    active_sources = _expand_sources(sources)

    run_id = store.start_run(router.mode, struct_llm.model, writer_llm.model, active_sources)
    log_cb(
        "INFO",
        f"2-Stage Hunt started | mode={router.mode} | Stage1={struct_llm.model} | Stage2={writer_llm.model} | "
        f"min_score={min_score}/10 | sources={active_sources}",
    )

    # ── Stage 0A: Compact keyword planning (Stage 1 model hot in VRAM) ──
    kw_list = [s.lower() for s in (criteria.get("must_match_any") or [])[:5]] or ["python", "typescript", "react", "node", "docker"]
    try:
        qplan = struct_llm.ask(
            system="Return JSON with search_keywords (3-5 concise tech keywords) matching the user's goal & profile.",
            user=f"GOAL: {goal}\nPROFILE:\n{profile_brief[:550]}",
            schema=QUERY_SCHEMA,
            max_tokens=160,
            temperature=0.1,
        )
        raw_kw = str(qplan.get("search_keywords") or "")
        toks = [re.sub(r"[^a-zA-Z0-9.+#\-]", "", t.lower()) for t in re.split(r"[,;\s]+", raw_kw)]
        stop_words = {"remote", "software", "engineer", "developer", "role", "roles", "job", "jobs", "and", "or"}
        parsed_kw = [t for t in dict.fromkeys(toks) if len(t) >= 2 and t not in stop_words][:6]
        if parsed_kw:
            kw_list = parsed_kw
    except Exception:
        pass
    kw_str = " ".join(kw_list[:5])
    log_cb("STEP", f"Search keywords: {kw_str!r}")

    # ── Stage 0B: Multi-Source CAPTCHA-Free Collection ──
    collected: list[dict[str, Any]] = []
    per_src = max(15, max_leads * 4)

    local_iso, local_label = country_to_iso2(str(profile.get("location") or ""))
    local_src_label = f"Local Country Direct ATS ({local_label or local_iso or 'from Profile'})"

    collectors: list[tuple[str, str, Callable[[], list[dict[str, Any]]]]] = [
        ("local_country", local_src_label, lambda: fetch_local_market_jobs(str(profile.get("location") or ""), limit=max(40, max_leads * 4))),
        ("ats_boards", "Direct ATS Watchlist (65 Greenhouse/Lever/Ashby APIs)", lambda: fetch_ats_watchlist_jobs(max_boards=60, per_board_limit=8)),
        ("himalayas", "Himalayas JSON API", lambda: fetch_himalayas(limit=per_src)),
        ("jobicy", "Jobicy Remote API", lambda: fetch_jobicy(limit=per_src)),
        ("weworkremotely", "WeWorkRemotely RSS", lambda: fetch_weworkremotely(limit=per_src)),
        ("remoteok", "RemoteOK JSON API", lambda: fetch_remoteok(limit=per_src)),
        ("hn_hiring", "Hacker News 'Who is hiring?' (Multi-Month CTO/Startups)", lambda: fetch_hn_who_is_hiring(limit=max(60, per_src * 2), max_threads=3)),
        ("lobsters", "Lobste.rs Hiring Feed", lambda: fetch_lobsters_hiring(limit=15)),
        ("remotive", "Remotive API", lambda: fetch_remotive(limit=per_src)),
        ("arbeitnow", "Arbeitnow API", lambda: fetch_arbeitnow(limit=per_src)),
        ("bing_ats", "Bing ATS Dorks (Ashby/Greenhouse/Lever)", lambda: fetch_bing_ats_dorks(kw_list, limit=15)),
    ]

    for src_key, label, fn in collectors:
        if src_key in active_sources and not stop_check():
            log_cb("STEP", f"Collecting from {label}...")
            try:
                items = fn()
                log_cb("OBS", f"{label}: {len(items)} raw postings")
                collected.extend(items)
            except Exception as exc:
                log_cb("ERROR", f"{label} error: {exc}")

    if "linkedin" in active_sources and not stop_check():
        log_cb("STEP", f"LinkedIn Safe Mode search: {kw_str}")
        try:
            collected.extend(scrape_linkedin_safe(page, kw_str, limit=min(12, max_leads * 2), log_fn=lambda m: log_cb("INFO", m)))
        except Exception as exc:
            log_cb("ERROR", f"LinkedIn Safe Mode error: {exc}")

    if "indeed" in active_sources and not stop_check():
        log_cb("STEP", f"Indeed Safe Mode search: {kw_str}")
        try:
            collected.extend(scrape_indeed_safe(page, kw_str, limit=min(12, max_leads * 2), log_fn=lambda m: log_cb("INFO", m)))
        except Exception as exc:
            log_cb("ERROR", f"Indeed Safe Mode error: {exc}")

    # ── Stage 0C: SQLite Dedupe + Deterministic Criteria Audit Gate ──
    eligible_jobs: list[dict[str, Any]] = []
    rejected_count = 0

    for raw in collected:
        if not raw.get("title") and not raw.get("company"):
            continue
        # Auto-discover any new Greenhouse/Lever/Ashby boards for future runs!
        discover_ats_from_url(str(raw.get("apply_url") or raw.get("url") or ""), company=str(raw.get("company") or ""))

        ok_pre, reason = check_job_eligibility(raw, criteria, profile)
        if not ok_pre:
            rejected_count += 1
            elig_code = reason.split(":", 1)[0]
            store.upsert_job({**raw, "eligibility_status": elig_code, "rejection_reason": reason, "status": "filtered_out"})
            continue

        saved, is_new = store.upsert_job({**raw, "eligibility_status": "eligible", "rejection_reason": ""})
        # Skip jobs already drafted/submitted/ready in previous runs
        if saved.get("status") in ("drafted", "ready_to_submit", "submitted", "replied", "archived"):
            continue
        eligible_jobs.append(saved)

    # Interleave Local-Country Roles, Direct CTO/Startup Emails, and Worldwide Direct ATS + cap per company (max 2, Canonical max 1)
    eligible_jobs.sort(
        key=lambda j: (
            _deterministic_fit_score(j, profile, criteria),
            2 if j.get("emails") else 0,
            1 if (ATS_HOST_RE.search(str(j.get("apply_url") or "")) and "canonical" not in str(j.get("company") or "").lower()) else 0,
            str(j.get("posted_at") or j.get("created_at") or "")[:10],
        ),
        reverse=True,
    )
    comp_seen: dict[str, int] = {}
    b_local: list[dict[str, Any]] = []
    b_emails: list[dict[str, Any]] = []
    b_global_ats: list[dict[str, Any]] = []
    for j in eligible_jobs:
        ck = re.sub(r"\W+", "", str(j.get("company") or "").lower()) or "unknown"
        cap = 1 if ck == "canonical" else 2
        if comp_seen.get(ck, 0) >= cap:
            continue
        comp_seen[ck] = comp_seen.get(ck, 0) + 1
        loc_l = f"{j.get('location_raw','')} {j.get('source','')}"
        if _job_matches_candidate_country(loc_l, profile):
            b_local.append(j)
        elif j.get("emails"):
            b_emails.append(j)
        else:
            b_global_ats.append(j)

    diverse_eligible: list[dict[str, Any]] = []
    buckets = [b_emails, b_global_ats, b_local]
    while any(buckets):
        for bk in buckets:
            if bk:
                diverse_eligible.append(bk.pop(0))

    score_cap = min(len(diverse_eligible), max(max_leads * 2 + 6, 18))
    to_score = diverse_eligible[:score_cap]

    log_cb(
        "INFO",
        f"Stage 1 ({struct_llm.model}): {len(collected)} collected -> {len(eligible_jobs)} eligible ({len(diverse_eligible)} diverse, {rejected_count} filtered out). Scoring top {len(to_score)}...",
    )

    # ── Stage 1: Hybrid Deterministic + Few-Shot Grounded Local LLM Scoring ──
    fact_card = build_candidate_fact_card(profile, qa_bank)
    static_score_sys = (
        f"Score software job compatibility (0-10) using the CANDIDATE FACT CARD below.\n"
        f"{fact_card}\n"
        f"TARGET ROLES: {', '.join(criteria.get('target_roles') or [])} | MaxYoE={criteria.get('max_years_required', 5)}\n"
        f"{SCORE_FEWSHOT_BLOCK}"
        "- NEVER penalize the candidate's country when location is local-country, Worldwide, Global, EMEA, or Remote.\n"
        'Return ONLY compact JSON: {"is_compatible": true, "fit_score": 8, "reason": "1 short sentence"}.'
    )

    matched_jobs: list[dict[str, Any]] = []
    for idx, job in enumerate(to_score, 1):
        if stop_check() or len(matched_jobs) >= max_leads:
            break
        det_score = _deterministic_fit_score(job, profile, criteria)
        geo_note = "CONFIRMED LOCAL/GLOBAL COMPATIBLE" if (GLOBAL_OPEN_RE.search(f"{job.get('location_raw','')} {job.get('description','')}") or _job_matches_candidate_country(f"{job.get('location_raw','')} {job.get('source','')}", profile)) else f"Location listed: {job.get('location_raw') or 'Remote'}"
        user_msg = (
            f"Company: {job['company']}\nRole: {job['title']}\nSource: {job['source']}\n"
            f"Location Check: {geo_note}\nEmails: {job.get('emails') or 'none'}\n"
            f"Baseline Stack Match: {det_score}/10\n"
            f"Description:\n{(job.get('description') or '')[:900]}"
        )
        llm_score = det_score
        llm_compat = det_score >= min_score
        reason = f"Deterministic stack/geo match ({det_score}/10)"
        try:
            fit = struct_llm.ask(
                system='Return compact JSON with exact keys: is_compatible (bool), fit_score (0-10 int), reason (1 short sentence).',
                static_prefix=static_score_sys,
                user=user_msg,
                schema=FIT_SCHEMA,
                max_tokens=110,
                temperature=0.1,
                timeout=35,
            )
            llm_score = max(0, min(10, int(fit.get("fit_score") or det_score)))
            llm_compat = bool(fit.get("is_compatible", llm_score >= min_score))
            reason = str(fit.get("reason") or reason)[:180]
        except Exception as exc:
            log_cb("INFO", f"LLM score fallback on {job['company']} ({exc}); using deterministic {det_score}/10.")

        # Blend deterministic baseline with bounded LLM judgment so 3B models never over-reject strong matches
        bounded_llm = max(det_score - 2, min(det_score + 2, llm_score))
        score = max(0, min(10, int(round(0.55 * det_score + 0.45 * bounded_llm))))
        ok = score >= min_score and (llm_compat or det_score >= max(8, min_score))
        log_cb("OBS", f"[{idx}/{len(to_score)}] {job['company']} | {job['title']} -> {score}/10 (det={det_score}, llm={llm_score}) ok={ok}: {reason[:85]}")

        updated = store.update_job(
            job["id"],
            fit_score=score,
            fit_reason=reason,
            status="queued" if ok else "new",
        )
        if ok and updated:
            matched_jobs.append(updated)

    # Enrich matched jobs with deep company emails / resolved apply URLs before Stage 2 writing
    for job in matched_jobs:
        if stop_check():
            break
        if not job.get("emails") and job.get("url"):
            # Try fast HTTP company contact discovery first, then browser crawl if needed
            found_ranked = discover_company_emails(job.get("apply_url") or job["url"], extra_text=job.get("description", ""))
            if not found_ranked and any(agg in (job.get("url") or "").lower() for agg in AGGREGATOR_DOMAINS):
                crawled = crawl_page_for_emails_and_apply(page, job["url"])
                if crawled["emails"]:
                    job["emails"] = crawled["emails"]
                if crawled["apply_links"]:
                    best_crawled = crawled["apply_links"][0]
                    if not re.search(r"linkedin\.com/jobs/?(?:\?|$)|linkedin\.com/jobs/search", best_crawled, re.I):
                        job["apply_url"] = best_crawled
                store.update_job(job["id"], emails=job["emails"], apply_url=job["apply_url"])
            elif found_ranked:
                job["emails"] = [r["email"] for r in found_ranked]
                store.update_job(job["id"], emails=job["emails"])

    # ── Stage 2A: Batch ALL Writer-Model Work (ATS CVs + Humanized Gmail Drafts — 1 single VRAM swap!) ──
    log_cb("INFO", f"Stage 2A ({writer_llm.model}): Tailoring ATS CVs & drafting humanized emails for {len(matched_jobs)} matched job(s)...")
    drafts_count = 0
    forms_count = 0
    prepared_jobs: list[tuple[dict[str, Any], str, float, int]] = []

    for job in matched_jobs:
        if stop_check():
            break

        cv_path = job.get("tailored_cv_path") or ""
        ats_pct = float(job.get("ats_score_pct") or 0.0)
        h_score = int(job.get("humanize_score") or 100)
        try:
            cv_res = tailor_cv_for_job(
                company=job["company"],
                role_title=job["title"],
                jd_text=job.get("description") or "",
                llm=writer_llm,
                profile=profile,
                qa_bank=qa_bank,
                output_dir=outputs_dir,
            )
            cv_path = cv_res["pdf_path"]
            ats_pct = float(cv_res["ats_score_pct"])
            h_score = int(cv_res["humanize_score"])
            store.update_job(job["id"], tailored_cv_path=cv_path, ats_score_pct=ats_pct, humanize_score=h_score)
            log_cb(
                "DOC",
                f"ATS CV for {job['company']}: {cv_res['filename']} (ATS {ats_pct:.0f}%, Humanize {h_score}/100, {cv_res['pages']}p)",
            )
        except Exception as exc:
            log_cb("ERROR", f"ATS CV tailor skipped for {job['company']}: {exc}")

        ranked_emails = classify_and_rank_emails(job.get("emails") or [], company_domain=job.get("domain") or "")
        if ranked_emails and draft_emails:
            best_contact = ranked_emails[0]
            eres = draft_smart_outreach_email(
                job=job,
                to_email=best_contact["email"],
                llm=writer_llm,
                outreach_type=best_contact["outreach_type"],
                tailored_cv_path=cv_path,
                attach_cv_on_cold=attach_cv_on_cold,
                profile=profile,
                qa_bank=qa_bank,
                save_to_gmail=True,
            )
            log_cb("GMAIL", f"{best_contact['email']} ({best_contact['outreach_type']}): {eres.get('message','')}")
            if eres.get("status") == "drafted":
                drafts_count += 1

        prepared_jobs.append((job, cv_path, ats_pct, h_score))

    # ── Stage 2B: Batch ALL Form Filling Together (keeps fast GPU struct_model hot — zero 4B CPU-spill freezes!) ──
    if fill_forms and prepared_jobs and not stop_check():
        log_cb("INFO", f"Stage 2B ({struct_llm.model}): Opening & filling application forms in non-blocking Chrome tabs...")
        for job, cv_path, ats_pct, h_score in prepared_jobs:
            if stop_check() or forms_count >= max(3, max_leads):
                break
            apply_target = (job.get("apply_url") or "").strip()
            if not apply_target:
                continue
            if re.search(r"news\.ycombinator\.com|ycombinator\.com/apply", apply_target, re.I):
                continue
            # Protect candidacy on employers with explicit human-only anti-AI disqualification rules
            if "canonical" in apply_target.lower() or "canonical" in str(job.get("company") or "").lower():
                log_cb("INFO", f"Skipped automated fill for Canonical ({job['title']}) due to anti-AI attestation policy; tailored CV saved for manual apply.")
                store.update_job(job["id"], status="manual_only", notes="Canonical requires human-only anti-AI attestation; apply manually with tailored CV.")
                continue

            log_cb("STEP", f"Opening NEW tab for application form: {apply_target[:90]}")
            job_files = dict(file_registry)
            if cv_path:
                job_files["tailored_cv"] = cv_path
                job_files["_tailored_for_" + apply_target] = "1"

            form_tab, fres = _open_form_and_fill_in_new_tab(
                ctx=ctx,
                apply_url=apply_target,
                base_url=base_url,
                struct_model=struct_llm.model,
                writer_model=struct_llm.model,
                api_key=api_key,
                file_registry=job_files,
                auto_submit=auto_submit,
                pause_cb=pause_cb,
                log_cb=log_cb,
                outputs_dir=outputs_dir,
                company_hint=job["company"],
                role_hint=job["title"],
                jd_hint=job.get("description") or "",
                form_thinking=form_thinking,
            )
            if fres.get("ok"):
                forms_count += 1
                new_status = "submitted" if fres.get("submitted") else "ready_to_submit"
                store.update_job(
                    job["id"],
                    status=new_status,
                    tailored_cv_path=fres.get("tailored_cv_path") or cv_path,
                    cover_letter_path=fres.get("cover_letter_path") or "",
                    ats_score_pct=fres.get("ats_score_pct") or ats_pct,
                    humanize_score=min(h_score, int(fres.get("humanize_score") or 100)),
                )
                if form_tab is not None and review_tabs is not None and not fres.get("submitted"):
                    review_tabs.append((form_tab, f"{job['title']} @ {job['company']} ({fres.get('url', apply_target)})"))
            else:
                log_cb("INFO", f"No fillable form on {job['company']} ({fres.get('reason', '')}); continuing.")

    summary = (
        f"2-Stage Hunt done ({router.mode}: {struct_llm.model} -> {writer_llm.model}): "
        f"{len(collected)} collected, {len(eligible_jobs)} eligible ({rejected_count} filtered out), "
        f"{len(matched_jobs)} matched (>={min_score}/10), {drafts_count} Gmail drafts, {forms_count} form tab(s) ready."
    )
    store.finish_run(
        run_id,
        collected_count=len(collected),
        eligible_count=len(eligible_jobs),
        matched_count=len(matched_jobs),
        forms_filled=forms_count,
        drafts_created=drafts_count,
        summary=summary,
    )
    log_cb("DONE", summary)
    return {
        "summary": summary,
        "collected": len(collected),
        "eligible": len(eligible_jobs),
        "pre_rejected": rejected_count,
        "matches": len(matched_jobs),
        "drafts": drafts_count,
        "forms": forms_count,
        "run_id": run_id,
    }
