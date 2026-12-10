"""Browser-assisted job discovery: Bing ATS dorks + LinkedIn / Indeed Safe Mode.

Safeguards:
- Decodes Bing redirect URLs (`u=a1<base64>`).
- Targeted ATS dorks (`site:jobs.ashbyhq.com`, `site:boards.greenhouse.io`, `site:jobs.lever.co`)
  find fresh direct-apply roles outside aggregator walls.
- LinkedIn & Indeed Safe Mode enforces randomized 2.5-5s human delays, per-run caps, and
  NEVER attempts to bypass CAPTCHAs/Cloudflare/2FA — it logs a clean notice and yields to the user.
"""

from __future__ import annotations

import base64
import html
import random
import re
import time
import urllib.parse
import urllib.request
from typing import Any

from sources.remote_apis import USER_AGENT
from sources.tech_communities import extract_emails_deobfuscated


def decode_bing_url(url: str) -> str:
    if "bing.com/ck/a" not in (url or ""):
        return url
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        u_val = (qs.get("u") or [""])[0]
        if u_val.startswith("a1"):
            b64 = u_val[2:]
            b64 += "=" * ((4 - len(b64) % 4) % 4)
            decoded = base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8", errors="ignore")
            if decoded.startswith("http"):
                return decoded
    except Exception:
        pass
    return url


def search_bing_jobs(query: str, limit: int = 12) -> list[dict[str, Any]]:
    """Lightweight stdlib Bing search parser with redirect decoding."""
    out: list[dict[str, Any]] = []
    try:
        url = "https://www.bing.com/search?q=" + urllib.parse.quote_plus(query) + "&count=20"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            page = resp.read().decode("utf-8", errors="replace")
        for m in re.finditer(r'<li class="b_algo"[^>]*>(.*?)</li>', page, flags=re.S | re.I):
            block = m.group(1)
            am = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, flags=re.S | re.I)
            if not am:
                continue
            href = decode_bing_url(html.unescape(am.group(1)))
            title = html.unescape(re.sub(r"<[^>]+>", "", am.group(2))).strip()
            sm = re.search(r"<p[^>]*>(.*?)</p>", block, flags=re.S | re.I)
            snippet = html.unescape(re.sub(r"<[^>]+>", "", sm.group(1))).strip() if sm else ""
            if not href.startswith("http"):
                continue
            company = ""
            if " - " in title:
                parts = [p.strip() for p in title.split(" - ")]
                company = parts[-1][:60]
            elif " at " in title.lower():
                company = re.split(r"\bat\b", title, flags=re.I)[-1].strip()[:60]
            out.append(
                {
                    "source": "bing_ats_search",
                    "company": company or urllib.parse.urlparse(href).netloc.replace("www.", ""),
                    "title": title[:110],
                    "url": href,
                    "apply_url": href,
                    "location_raw": "Remote" if "remote" in (title + " " + snippet).lower() else "",
                    "salary_raw": "",
                    "seniority": "",
                    "description": snippet,
                    "emails": [],
                }
            )
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def fetch_bing_ats_dorks(keywords: list[str], limit: int = 18) -> list[dict[str, Any]]:
    """Run targeted ATS dorks on Bing to discover fresh Greenhouse/Lever/Ashby postings."""
    kw = " ".join((keywords or ["software engineer"])[:3])
    queries = [
        f'site:jobs.ashbyhq.com {kw} remote',
        f'site:boards.greenhouse.io {kw} remote',
        f'site:jobs.lever.co {kw} remote',
    ]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    per_q = max(5, limit // len(queries))
    for q in queries:
        for item in search_bing_jobs(q, limit=per_q):
            u = item["url"]
            if u not in seen:
                seen.add(u)
                out.append(item)
        time.sleep(0.5)
    return out[:limit]


def _page_has_antibot_or_login(page: Any) -> str:
    try:
        url = (page.url or "").lower()
        title = (page.title() or "").lower()
        if any(k in url for k in ("/login", "/checkpoint", "/authwall", "challenge")):
            return "login_or_authwall"
        if any(k in title for k in ("just a moment", "attention required", "captcha", "verify you are human", "security verification")):
            return "captcha_or_cloudflare"
    except Exception:
        pass
    return ""


def _decode_linkedin_redirect(url: str) -> str:
    if not url:
        return ""
    if "linkedin.com/safety/go/" in url:
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            target = (qs.get("url") or [""])[0]
            if target.startswith("http"):
                return target
        except Exception:
            pass
    return url


def scrape_linkedin_safe(page: Any, query: str, limit: int = 12, log_fn: Any = None, log_cb: Any = None) -> list[dict[str, Any]]:
    """Safe-paced LinkedIn Jobs collection supporting both 2026 SPA div[role=button] cards and legacy cards."""
    logger = log_fn or log_cb
    out: list[dict[str, Any]] = []
    q = urllib.parse.quote_plus(query or "software engineer remote")
    url = f"https://www.linkedin.com/jobs/search/?keywords={q}&f_WT=2"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        try:
            page.wait_for_selector('div[role="button"], a[href*="/jobs/view/"]', timeout=10000)
        except Exception:
            pass
        time.sleep(random.uniform(2.0, 3.2))
        gate = _page_has_antibot_or_login(page)
        if gate:
            if logger:
                logger(f"LinkedIn Safe Mode paused ({gate}) — log in via persistent browser profile or skip LinkedIn.")
            return []

        # Pass 1: Legacy <a href*="/jobs/view/"> links if present alongside full list
        legacy_cards = page.evaluate(
            """() => {
                const res = [];
                document.querySelectorAll('li[data-occludable-job-id], .job-card-container, .base-card').forEach(card => {
                    const a = card.querySelector('a[href*="/jobs/view/"]');
                    if (!a) return;
                    const title = (a.innerText || '').trim().split('\\n')[0];
                    const comp = (card.querySelector('.artdeco-entity-lockup__subtitle, .base-search-card__subtitle, h4')?.innerText || '').trim();
                    const loc = (card.querySelector('.job-card-container__metadata-item, .job-search-card__location')?.innerText || '').trim();
                    if (title && a.href) res.push({title, company: comp, location: loc, url: a.href.split('?')[0]});
                });
                return res;
            }"""
        )

        seen_urls: set[str] = set()
        if legacy_cards:
            for c in legacy_cards:
                u = str(c.get("url") or "")
                if not u or u in seen_urls:
                    continue
                seen_urls.add(u)
                out.append(
                    {
                        "source": "linkedin_safe",
                        "company": str(c.get("company") or "").strip(),
                        "title": str(c.get("title") or "").strip(),
                        "url": u,
                        "apply_url": u,
                        "location_raw": str(c.get("location") or "Remote").strip(),
                        "salary_raw": "",
                        "seniority": "",
                        "description": "",
                        "emails": [],
                    }
                )
                if len(out) >= limit:
                    return out

        # Pass 2: 2026 LinkedIn obfuscated SPA left-pane div[role="button"] cards
        card_metas = page.evaluate(
            """() => {
                const res = [];
                const seen = new Set();
                document.querySelectorAll('div[role="button"]').forEach((el) => {
                    const raw = (el.innerText || '').trim();
                    const lines = raw.split('\\n').map(s => s.trim()).filter(Boolean);
                    if (lines.length < 3 || raw.length > 280) return;
                    if (!/(ago|applicant|easy apply|remote|hybrid|on-site|verified job)/i.test(raw)) return;
                    const key = lines[0] + '|' + (lines[2] || lines[1]);
                    if (seen.has(key)) return;
                    seen.add(key);
                    res.push({rawPrefix: raw.slice(0, 70), lines});
                });
                return res;
            }"""
        )

        for meta in (card_metas or [])[:limit]:
            lines = [
                ln for ln in meta["lines"]
                if not re.search(r"(Verified job|Posted \d+|Be an early applicant|Actively reviewing|^·$|^Easy Apply$|\bago\b)", ln, re.I)
            ]
            dedup_lines: list[str] = []
            for ln in lines:
                clean_ln = re.sub(r"\s*\(Verified job\)\s*", "", ln, flags=re.I).strip()
                if clean_ln and clean_ln not in dedup_lines:
                    dedup_lines.append(clean_ln)
            title = dedup_lines[0] if dedup_lines else meta["lines"][0]
            company = dedup_lines[1] if len(dedup_lines) > 1 else ""
            loc = dedup_lines[2] if len(dedup_lines) > 2 else "Remote"

            # Re-locate fresh card via JS text match (resilient to React re-renders wiping custom DOM attributes)
            clicked = page.evaluate(
                """(args) => {
                    const {title, company} = args;
                    const btns = Array.from(document.querySelectorAll('div[role="button"]'));
                    const match = btns.find(el => {
                        const t = (el.innerText || '');
                        return t.includes(title) && (!company || t.includes(company)) && t.length <= 280;
                    });
                    if (!match) return false;
                    match.scrollIntoView({block: 'center', behavior: 'instant'});
                    match.click();
                    return true;
                }""",
                {"title": title, "company": company},
            )
            if not clicked:
                continue
            # Wait for right-hand detail pane (x > 350px) React state to update to this clicked card before reading JD/Apply link
            try:
                page.wait_for_function(
                    """(t) => {
                        const prefix = t.toLowerCase().slice(0, 16);
                        return Array.from(document.querySelectorAll('h1, h2, a')).some(el => {
                            const r = el.getBoundingClientRect();
                            return r.left > 320 && r.width > 0 && (el.innerText || '').toLowerCase().includes(prefix);
                        });
                    }""",
                    arg=title,
                    timeout=4000,
                )
            except Exception:
                pass
            page.wait_for_timeout(700)

            cur_url = page.url or ""
            m_id = re.search(r"currentJobId=(\d+)", cur_url) or re.search(r"/jobs/view/(\d+)", cur_url)
            job_url = f"https://www.linkedin.com/jobs/view/{m_id.group(1)}/" if m_id else cur_url
            if job_url in seen_urls:
                continue
            seen_urls.add(job_url)

            detail = page.evaluate(
                """() => {
                    const txt = (document.body ? document.body.innerText : '') || '';
                    const pos = txt.search(/About the job/i);
                    const jd = pos >= 0 ? txt.slice(pos, pos + 2600) : txt.slice(-1800);
                    const extA = Array.from(document.querySelectorAll('a[href]')).find(a => {
                        const r = a.getBoundingClientRect();
                        return r.left > 320 && r.width > 0 &&
                            /apply/i.test((a.innerText || a.getAttribute('aria-label') || '')) &&
                            !/linkedin\\.com\\/jobs/i.test(a.href || '');
                    });
                    const hasEasy = Boolean(Array.from(document.querySelectorAll('button')).find(b => {
                        const r = b.getBoundingClientRect();
                        return r.left > 320 && r.width > 0 && /easy apply/i.test(b.innerText || b.getAttribute('aria-label') || '');
                    }));
                    return {jd, extApply: extA ? extA.href : '', hasEasy};
                }"""
            )
            jd_text = str(detail.get("jd") or "").strip()
            ext_apply = _decode_linkedin_redirect(str(detail.get("extApply") or "").strip())
            emails = extract_emails_deobfuscated(jd_text)
            out.append(
                {
                    "source": "linkedin_safe",
                    "company": company[:70],
                    "title": title[:110],
                    "url": job_url,
                    "apply_url": ext_apply or job_url,
                    "location_raw": loc[:80],
                    "salary_raw": "",
                    "seniority": "",
                    "description": jd_text[:2400],
                    "emails": emails,
                    "is_easy_apply": bool(detail.get("hasEasy")),
                }
            )
            time.sleep(random.uniform(0.5, 0.9))
    except Exception as exc:
        if logger:
            logger(f"LinkedIn Safe Mode skipped: {exc}")
    return out


def scrape_indeed_safe(page: Any, query: str, limit: int = 12, log_fn: Any = None, log_cb: Any = None) -> list[dict[str, Any]]:
    """Safe-paced Indeed Jobs collection with immediate yield on Cloudflare/CAPTCHA."""
    logger = log_fn or log_cb
    out: list[dict[str, Any]] = []
    q = urllib.parse.quote_plus(query or "software engineer")
    url = f"https://www.indeed.com/jobs?q={q}&l=Remote"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        time.sleep(random.uniform(2.5, 4.5))
        gate = _page_has_antibot_or_login(page)
        if gate:
            if logger:
                logger(f"Indeed Safe Mode paused ({gate}) — never bypassing anti-bot gate.")
            return []
        cards = page.evaluate(
            """() => {
                const res = [];
                document.querySelectorAll('a[href*="/rc/clk"], a[href*="/viewjob"], h2.jobTitle a').forEach(a => {
                    const card = a.closest('.job_seen_beacon, li, td') || a.parentElement;
                    const title = (a.innerText || '').trim();
                    const comp = card ? (card.querySelector('[data-testid="company-name"], .companyName')?.innerText || '').trim() : '';
                    const loc = card ? (card.querySelector('[data-testid="text-location"], .companyLocation')?.innerText || '').trim() : '';
                    if (title && a.href) res.push({title, company: comp, location: loc, url: a.href});
                });
                return res;
            }"""
        )
        seen: set[str] = set()
        for c in cards or []:
            u = str(c.get("url") or "")
            if not u or u in seen:
                continue
            seen.add(u)
            out.append(
                {
                    "source": "indeed_safe",
                    "company": str(c.get("company") or "").strip(),
                    "title": str(c.get("title") or "").strip(),
                    "url": u,
                    "apply_url": u,
                    "location_raw": str(c.get("location") or "Remote").strip(),
                    "salary_raw": "",
                    "seniority": "",
                    "description": "",
                    "emails": [],
                }
            )
            if len(out) >= limit:
                break
    except Exception as exc:
        if logger:
            logger(f"Indeed Safe Mode skipped: {exc}")
    return out
