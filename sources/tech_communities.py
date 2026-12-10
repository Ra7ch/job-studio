"""Tech community hiring sources: Hacker News 'Who is hiring?' (Algolia API) & Lobste.rs RSS/JSON.

High-signal direct-to-founder/hiring-manager posts, with built-in email de-obfuscation
(e.g. `jobs [at] company [dot] io` -> `jobs@company.io`).
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

from sources.remote_apis import USER_AGENT, strip_html

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", flags=re.I)


PROSE_BEFORE_AT_STOPWORDS = {
    "listed", "available", "located", "found", "posted", "hosted", "based", "working", "work",
    "join", "apply", "view", "see", "more", "here", "read", "visit", "look", "check", "learn",
    "started", "live", "built", "running", "open", "hiring", "company", "site", "website",
    "page", "blog", "docs", "us", "me", "you", "it", "is", "be", "are", "was", "were", "in",
    "on", "to", "for", "of", "the", "a", "an", "and", "or", "details", "info", "salaries",
}


PLACEHOLDER_EMAIL_RE = re.compile(
    r"^(?:your|you|name|email|test|foo|bar|user|someone|firstname|first\.last)@|"
    r"@(?:email\.com|domain\.com|company\.com|foo\.com|bar\.com|test\.com|example\.org|example\.com|ycombinator\.com)$|"
    r"\.(?:edu|gov|mil)$",
    re.I,
)


def extract_emails_deobfuscated(text: str) -> list[str]:
    """Extract normal AND intentionally obfuscated emails ('name [at] company [dot] com')
    without false-matching normal English prose like 'listed at linear.app' or placeholders.
    """
    if not text:
        return []
    normalized = html.unescape(text)
    # Explicit bracketed/parenthesized obfuscation: `jobs [at] company [dot] io`
    normalized = re.sub(r"\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*", "@", normalized, flags=re.I)
    normalized = re.sub(r"\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*", ".", normalized, flags=re.I)
    normalized = re.sub(r"(@[a-zA-Z0-9\-]{2,30})\s+dot\s+([a-zA-Z]{2,10}\b)", r"\1.\2", normalized, flags=re.I)
    # Only convert bare `word at domain.tld` when `dot` was also obfuscated OR word is NOT common English prose
    def _maybe_at(m: re.Match) -> str:
        word = m.group(1)
        if word.lower() in PROSE_BEFORE_AT_STOPWORDS:
            return m.group(0)
        return f"{word}@{m.group(2)}"
    normalized = re.sub(
        r"\b([a-zA-Z0-9._%+\-]{2,30})\s+at\s+([a-zA-Z0-9\-]+\s*(?:\[dot\]|\(dot\)|\s+dot\s+)[a-zA-Z]{2,10})\b",
        _maybe_at,
        normalized,
        flags=re.I,
    )
    normalized = re.sub(r"(@[a-zA-Z0-9\-]{2,30})\s+dot\s+([a-zA-Z]{2,10}\b)", r"\1.\2", normalized, flags=re.I)
    found = sorted({m.group(0).strip(".,;:!?)").lower() for m in EMAIL_RE.finditer(normalized)})
    return [
        e for e in found
        if not e.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"))
        and not PLACEHOLDER_EMAIL_RE.search(e)
        and not any(e.startswith(p + "@") for p in ("listed", "available", "posted", "website", "roles"))
    ]


def _get_json(url: str, timeout: int = 18) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_hn_who_is_hiring(limit: int = 75, max_threads: int = 3) -> list[dict[str, Any]]:
    """Fetch top-level comments across the latest major HN 'Ask HN: Who is hiring?' threads."""
    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    try:
        q = urllib.parse.quote("Ask HN: Who is hiring?")
        search = _get_json(f"https://hn.algolia.com/api/v1/search_by_date?query={q}&tags=story&hitsPerPage=12")
        story_ids: list[str] = []
        for h in search.get("hits") or []:
            t = str(h.get("title") or "")
            if "who is hiring" in t.lower() and "wants to be hired" not in t.lower() and int(h.get("num_comments") or 0) >= 30:
                sid = str(h.get("objectID") or "")
                if sid:
                    story_ids.append(sid)
                if len(story_ids) >= max_threads:
                    break
        if not story_ids:
            return []

        for story_id in story_ids:
            comments = _get_json(
                f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{story_id}&hitsPerPage={min(150, max(50, limit * 2))}"
            )
            for hit in comments.get("hits") or []:
                if str(hit.get("parent_id") or "") != story_id:
                    continue
                raw_text = str(hit.get("comment_text") or "")
                plain = re.sub(r"<p>", "\n", raw_text, flags=re.I)
                plain = strip_html(plain, max_len=2400)
                if len(plain) < 55:
                    continue
                first_line = plain.splitlines()[0].strip()
                parts = [p.strip() for p in re.split(r"\s*\|\s*|\s+--\s+|\s+—\s+", first_line) if p.strip()]
                raw_comp = parts[0] if parts else first_line
                company = re.sub(r"\s*https?://\S+", "", raw_comp)
                company = re.sub(r"\s*\([^)]*\)?", "", company).strip(" -–—:(")
                company = re.sub(
                    r"^(?:we(?:'re|\s+are)\s+hiring|hiring\s+(?:a|an|for|part[- ]time|full[- ]time)?[^|]{0,55}?\b(?:at|into|for)\s+)",
                    "",
                    company,
                    flags=re.I,
                ).strip(" -–—:(")[:55]
                emails = extract_emails_deobfuscated(raw_text)
                urls = [u.rstrip(".,;)") for u in URL_RE.findall(plain) if "news.ycombinator.com" not in u.lower()]
                if (not company or len(company) > 28 or company.lower().startswith("hiring ")) and emails:
                    dom_stem = emails[0].split("@", 1)[-1].split(".")[0]
                    if dom_stem and dom_stem not in ("gmail", "yahoo", "outlook", "proton", "protonmail"):
                        company = dom_stem.capitalize()
                company = company or "HN Startup"
                non_url_parts = [p for p in parts[1:] if not re.match(r"^https?://", p, re.I)]
                title = non_url_parts[0][:90] if non_url_parts else "Software Engineer"
                loc_parts = [p for p in parts[1:] if re.search(r"remote|onsite|hybrid|utc|cet|est|pst|eu|us|worldwide|global|emea|uk|berlin|london|sf|nyc|los angeles", p, flags=re.I)]
                location_raw = " | ".join(loc_parts) if loc_parts else ("Remote" if "remote" in plain.lower() else "")

                apply_url = next((u for u in urls if any(k in u.lower() for k in ("greenhouse", "lever.co", "ashbyhq", "apply", "jobs", "careers", "workable", "recruitee"))), urls[0] if urls else "")
                hn_url = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                dedupe_k = (emails[0] if emails else (apply_url or company.lower()))
                if dedupe_k in seen_keys:
                    continue
                seen_keys.add(dedupe_k)

                out.append(
                    {
                        "source": "hn_hiring",
                        "company": company,
                        "title": title,
                        "url": apply_url or hn_url,
                        "apply_url": apply_url,
                        "location_raw": location_raw,
                        "salary_raw": "",
                        "seniority": "",
                        "description": plain,
                        "posted_at": str(hit.get("created_at") or "")[:10],
                        "emails": emails,
                    }
                )
                if len(out) >= limit:
                    return out
    except Exception:
        pass
    return out


def fetch_lobsters_hiring(limit: int = 20) -> list[dict[str, Any]]:
    """Fetch recent Lobste.rs job / hiring posts via public JSON/RSS."""
    out: list[dict[str, Any]] = []
    try:
        data = _get_json("https://lobste.rs/t/job.json", timeout=15)
        if isinstance(data, list):
            for it in data[:limit]:
                title = str(it.get("title") or "").strip()
                url = str(it.get("url") or it.get("comments_url") or "").strip()
                desc = strip_html(str(it.get("description") or title))
                company = title.split(" is hiring")[0].split("-")[0].strip()[:60] or "Lobsters Company"
                out.append(
                    {
                        "source": "lobsters",
                        "company": company,
                        "title": title,
                        "url": url,
                        "apply_url": url,
                        "location_raw": "Remote" if "remote" in (title + " " + desc).lower() else "",
                        "salary_raw": "",
                        "seniority": "",
                        "description": desc,
                        "emails": extract_emails_deobfuscated(desc),
                    }
                )
    except Exception:
        try:
            req = urllib.request.Request("https://lobste.rs/t/job.rss", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp:
                xml_txt = resp.read().decode("utf-8", errors="replace")
            root = ET.fromstring(xml_txt)
            for item in root.findall(".//item")[:limit]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                desc = strip_html(item.findtext("description") or title)
                out.append(
                    {
                        "source": "lobsters",
                        "company": title.split(" is hiring")[0][:60] or "Lobsters Company",
                        "title": title,
                        "url": link,
                        "apply_url": link,
                        "location_raw": "Remote" if "remote" in (title + " " + desc).lower() else "",
                        "salary_raw": "",
                        "seniority": "",
                        "description": desc,
                        "emails": extract_emails_deobfuscated(desc),
                    }
                )
        except Exception:
            pass
    return out
