"""CAPTCHA-free public remote job APIs & RSS feeds (stdlib only).

Sources:
- Himalayas JSON API (https://himalayas.app/jobs/api) — structured location/timezone/salary/seniority
- Jobicy JSON API (https://jobicy.com/api/v2/remote-jobs)
- WeWorkRemotely RSS feeds (programming / fullstack / devops)
- RemoteOK JSON API (https://remoteok.com/api)
- Remotive JSON API (https://remotive.com/api/remote-jobs)
- Arbeitnow JSON API (https://www.arbeitnow.com/api/job-board-api)
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


def strip_html(raw: str, max_len: int = 2400) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<(br|p|div|li|h[1-6])[^>]*>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()[:max_len]


def _http_get_text(url: str, timeout: int = 18) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, application/xml, text/xml, */*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _http_get_json(url: str, timeout: int = 18) -> Any:
    return json.loads(_http_get_text(url, timeout=timeout))


def fetch_himalayas(limit: int = 40) -> list[dict[str, Any]]:
    """Himalayas public JSON API — high-signal structured remote tech jobs."""
    out: list[dict[str, Any]] = []
    try:
        data = _http_get_json(f"https://himalayas.app/jobs/api?limit={min(50, max(10, limit))}")
        for it in (data.get("jobs") or [])[:limit]:
            locs = it.get("locationRestrictions") or []
            tzs = it.get("timezoneRestrictions") or []
            loc_str = ", ".join(str(x) for x in locs) if locs else "Worldwide"
            if tzs:
                tz_txt = ", ".join(f"UTC{int(t):+d}" if isinstance(t, (int, float)) else str(t) for t in tzs[:4])
                loc_str = f"{loc_str} ({tz_txt})"
            sal = ""
            if it.get("minSalary") or it.get("maxSalary"):
                cur = it.get("currency") or "USD"
                sal = f"{cur} {it.get('minSalary') or ''}-{it.get('maxSalary') or ''}".strip("-")
            sen = ", ".join(str(s) for s in (it.get("seniority") or [])) if isinstance(it.get("seniority"), list) else str(it.get("seniority") or "")
            out.append(
                {
                    "source": "himalayas",
                    "company": str(it.get("companyName") or "").strip(),
                    "title": str(it.get("title") or "").strip(),
                    "url": str(it.get("guid") or it.get("applicationLink") or "").strip(),
                    "apply_url": str(it.get("applicationLink") or it.get("guid") or "").strip(),
                    "location_raw": loc_str,
                    "salary_raw": sal,
                    "seniority": sen,
                    "description": strip_html(str(it.get("description") or it.get("excerpt") or "")),
                    "emails": [],
                }
            )
    except Exception:
        pass
    return out


def fetch_jobicy(limit: int = 35, tag: str = "") -> list[dict[str, Any]]:
    """Jobicy v2 public remote jobs API."""
    out: list[dict[str, Any]] = []
    try:
        q = f"count={min(50, max(10, limit))}&industry=engineering"
        if tag:
            q += f"&tag={urllib.parse.quote(tag)}"
        data = _http_get_json(f"https://jobicy.com/api/v2/remote-jobs?{q}")
        for it in (data.get("jobs") or [])[:limit]:
            sal = ""
            if it.get("annualSalaryMin") or it.get("annualSalaryMax"):
                sal = f"{it.get('salaryCurrency') or 'USD'} {it.get('annualSalaryMin') or ''}-{it.get('annualSalaryMax') or ''}".strip("-")
            out.append(
                {
                    "source": "jobicy",
                    "company": str(it.get("companyName") or "").strip(),
                    "title": html.unescape(str(it.get("jobTitle") or "")).strip(),
                    "url": str(it.get("url") or "").strip(),
                    "apply_url": str(it.get("url") or "").strip(),
                    "location_raw": str(it.get("jobGeo") or "Anywhere").strip(),
                    "salary_raw": sal,
                    "seniority": str(it.get("jobLevel") or "").strip(),
                    "description": strip_html(str(it.get("jobDescription") or it.get("jobExcerpt") or "")),
                    "emails": [],
                }
            )
    except Exception:
        pass
    return out


def parse_wwr_rss(xml_text: str, limit: int = 35) -> list[dict[str, Any]]:
    """Parse WeWorkRemotely RSS XML into unified JobPosting dicts (pure function, unit-testable)."""
    out: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_text)
        for item in root.findall(".//item")[:limit]:
            raw_title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = strip_html(item.findtext("description") or "")
            region = ""
            for child in item:
                if child.tag.endswith("region") and child.text:
                    region = child.text.strip()
            if ":" in raw_title:
                company, title = [p.strip() for p in raw_title.split(":", 1)]
            else:
                company, title = "WWR Company", raw_title
            out.append(
                {
                    "source": "weworkremotely",
                    "company": company,
                    "title": title,
                    "url": link,
                    "apply_url": link,
                    "location_raw": region or "Remote",
                    "salary_raw": "",
                    "seniority": "",
                    "description": desc,
                    "emails": [],
                }
            )
    except Exception:
        pass
    return out


def fetch_weworkremotely(limit: int = 35) -> list[dict[str, Any]]:
    feeds = [
        "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
        "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
        "https://weworkremotely.com/categories/remote-programming-jobs.rss",
    ]
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    per_feed = max(12, limit // len(feeds) + 5)
    for url in feeds:
        try:
            xml_text = _http_get_text(url, timeout=16)
            for job in parse_wwr_rss(xml_text, limit=per_feed):
                if job["url"] and job["url"] not in seen_urls:
                    seen_urls.add(job["url"])
                    out.append(job)
        except Exception:
            continue
        if len(out) >= limit:
            break
    return out[:limit]


def fetch_remoteok(limit: int = 35) -> list[dict[str, Any]]:
    """RemoteOK public JSON API (first element is legal metadata)."""
    out: list[dict[str, Any]] = []
    try:
        data = _http_get_json("https://remoteok.com/api", timeout=18)
        if not isinstance(data, list):
            return []
        for it in data:
            if not isinstance(it, dict) or not it.get("position"):
                continue
            sal = ""
            if it.get("salary_min") or it.get("salary_max"):
                sal = f"USD {it.get('salary_min') or ''}-{it.get('salary_max') or ''}".strip("-")
            url = str(it.get("apply_url") or it.get("url") or "").strip()
            out.append(
                {
                    "source": "remoteok",
                    "company": str(it.get("company") or "").strip(),
                    "title": str(it.get("position") or "").strip(),
                    "url": str(it.get("url") or url).strip(),
                    "apply_url": url,
                    "location_raw": str(it.get("location") or "Worldwide").strip() or "Worldwide",
                    "salary_raw": sal,
                    "seniority": "",
                    "description": strip_html(str(it.get("description") or "") + " " + " ".join(it.get("tags") or [])),
                    "emails": [],
                }
            )
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out


def fetch_remotive(limit: int = 35, search: str = "") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        url = "https://remotive.com/api/remote-jobs?category=software-dev"
        if search:
            url += "&search=" + urllib.parse.quote(search)
        data = _http_get_json(url, timeout=18)
        for it in (data.get("jobs") or [])[:limit]:
            out.append(
                {
                    "source": "remotive",
                    "company": str(it.get("company_name") or "").strip(),
                    "title": str(it.get("title") or "").strip(),
                    "url": str(it.get("url") or "").strip(),
                    "apply_url": str(it.get("url") or "").strip(),
                    "location_raw": str(it.get("candidate_required_location") or "Worldwide").strip(),
                    "salary_raw": str(it.get("salary") or "").strip(),
                    "seniority": "",
                    "description": strip_html(str(it.get("description") or "")),
                    "emails": [],
                }
            )
    except Exception:
        pass
    return out


def fetch_arbeitnow(limit: int = 35) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        data = _http_get_json("https://www.arbeitnow.com/api/job-board-api", timeout=18)
        for it in (data.get("data") or [])[:limit]:
            loc = str(it.get("location") or "").strip()
            if it.get("remote"):
                loc = f"Remote ({loc})" if loc else "Remote"
            out.append(
                {
                    "source": "arbeitnow",
                    "company": str(it.get("company_name") or "").strip(),
                    "title": str(it.get("title") or "").strip(),
                    "url": str(it.get("url") or "").strip(),
                    "apply_url": str(it.get("url") or "").strip(),
                    "location_raw": loc or "Europe / Remote",
                    "salary_raw": "",
                    "seniority": "",
                    "description": strip_html(str(it.get("description") or "")),
                    "emails": [],
                }
            )
    except Exception:
        pass
    return out
