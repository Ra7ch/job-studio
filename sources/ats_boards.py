"""Direct Public ATS Board Collectors (Greenhouse, Lever, Ashby) — ZERO CAPTCHAs!

Queries official public JSON job-board APIs directly:
- Greenhouse: https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true
- Lever:      https://api.lever.co/v0/postings/{slug}?mode=json
- Ashby:      https://api.ashbyhq.com/posting-api/job-board/{slug}

Reads from a user-editable watchlist at <DATA_DIR>/ats_watchlist.json (seeded with ~30
remote-friendly engineering companies) AND auto-discovers new company slugs whenever a job URL
from another board points to greenhouse.io, lever.co, or ashbyhq.com.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import urllib.request
from pathlib import Path
from typing import Any

from profile_store import get_data_dir
from sources.remote_apis import USER_AGENT, strip_html

DEFAULT_ATS_WATCHLIST: list[dict[str, str]] = [
    # Ashby remote-friendly engineering / devtools / AI startups
    {"ats": "ashby", "slug": "supabase", "company": "Supabase"},
    {"ats": "ashby", "slug": "checkly", "company": "Checkly"},
    {"ats": "ashby", "slug": "Railway", "company": "Railway"},
    {"ats": "ashby", "slug": "Deepnote", "company": "Deepnote"},
    {"ats": "ashby", "slug": "ElevenLabs", "company": "ElevenLabs"},
    {"ats": "ashby", "slug": "Braintrust", "company": "Braintrust"},
    {"ats": "ashby", "slug": "Mastra", "company": "Mastra"},
    {"ats": "ashby", "slug": "linear", "company": "Linear"},
    {"ats": "ashby", "slug": "posthog", "company": "PostHog"},
    {"ats": "ashby", "slug": "resend", "company": "Resend"},
    {"ats": "ashby", "slug": "raycast", "company": "Raycast"},
    {"ats": "ashby", "slug": "modal", "company": "Modal"},
    {"ats": "ashby", "slug": "neon", "company": "Neon"},
    {"ats": "ashby", "slug": "fly", "company": "Fly.io"},
    {"ats": "ashby", "slug": "turso", "company": "Turso"},
    {"ats": "ashby", "slug": "cal", "company": "Cal.com"},
    {"ats": "ashby", "slug": "twenty", "company": "Twenty"},
    {"ats": "ashby", "slug": "formbricks", "company": "Formbricks"},
    {"ats": "ashby", "slug": "infisical", "company": "Infisical"},
    {"ats": "ashby", "slug": "langfuse", "company": "Langfuse"},
    {"ats": "ashby", "slug": "n8n", "company": "n8n"},
    {"ats": "ashby", "slug": "convex", "company": "Convex"},
    {"ats": "ashby", "slug": "clerk", "company": "Clerk"},
    {"ats": "ashby", "slug": "e2b", "company": "E2B"},
    {"ats": "ashby", "slug": "browserbase", "company": "Browserbase"},
    {"ats": "ashby", "slug": "firecrawl", "company": "Firecrawl"},
    {"ats": "ashby", "slug": "helicone", "company": "Helicone"},
    {"ats": "ashby", "slug": "pydantic", "company": "Pydantic"},
    {"ats": "ashby", "slug": "astral", "company": "Astral"},
    {"ats": "ashby", "slug": "tinybird", "company": "Tinybird"},
    {"ats": "ashby", "slug": "directus", "company": "Directus"},
    {"ats": "ashby", "slug": "appwrite", "company": "Appwrite"},
    {"ats": "ashby", "slug": "replit", "company": "Replit"},
    {"ats": "ashby", "slug": "zapier", "company": "Zapier"},
    # Greenhouse remote-friendly tech & infra companies
    {"ats": "greenhouse", "slug": "planetscale", "company": "PlanetScale"},
    {"ats": "greenhouse", "slug": "cloudflare", "company": "Cloudflare"},
    {"ats": "greenhouse", "slug": "wikimedia", "company": "Wikimedia"},
    {"ats": "greenhouse", "slug": "neo4j", "company": "Neo4j"},
    {"ats": "greenhouse", "slug": "consensys", "company": "Consensys"},
    {"ats": "greenhouse", "slug": "gitlab", "company": "GitLab"},
    {"ats": "greenhouse", "slug": "vercel", "company": "Vercel"},
    {"ats": "greenhouse", "slug": "grafanalabs", "company": "Grafana Labs"},
    {"ats": "greenhouse", "slug": "canonical", "company": "Canonical"},
    {"ats": "greenhouse", "slug": "sourcegraph", "company": "Sourcegraph"},
    {"ats": "greenhouse", "slug": "datadog", "company": "Datadog"},
    {"ats": "greenhouse", "slug": "render", "company": "Render"},
    {"ats": "greenhouse", "slug": "tailscale", "company": "Tailscale"},
    {"ats": "greenhouse", "slug": "duckduckgo", "company": "DuckDuckGo"},
    {"ats": "greenhouse", "slug": "automattic", "company": "Automattic"},
    {"ats": "greenhouse", "slug": "bitwarden", "company": "Bitwarden"},
    {"ats": "greenhouse", "slug": "mattermost", "company": "Mattermost"},
    {"ats": "greenhouse", "slug": "sentry", "company": "Sentry"},
    {"ats": "greenhouse", "slug": "airbyte", "company": "Airbyte"},
    {"ats": "greenhouse", "slug": "clickhouse", "company": "ClickHouse"},
    {"ats": "greenhouse", "slug": "redpanda", "company": "Redpanda"},
    {"ats": "greenhouse", "slug": "meilisearch", "company": "Meilisearch"},
    {"ats": "greenhouse", "slug": "sanity", "company": "Sanity"},
    {"ats": "greenhouse", "slug": "strapi", "company": "Strapi"},
    {"ats": "greenhouse", "slug": "remotecom", "company": "Remote"},
    {"ats": "greenhouse", "slug": "deel", "company": "Deel"},
    {"ats": "greenhouse", "slug": "huggingface", "company": "Hugging Face"},
    # Lever remote-friendly engineering companies
    {"ats": "lever", "slug": "mistral", "company": "Mistral AI"},
    {"ats": "lever", "slug": "netlify", "company": "Netlify"},
    {"ats": "lever", "slug": "alchemy", "company": "Alchemy"},
    {"ats": "lever", "slug": "dune", "company": "Dune"},
]

SMARTRECRUITERS_ENTERPRISE_COMPANIES: list[str] = [
    "ALTEN", "Devoteam", "Capgemini", "CGI", "PublicisSapient", "SopraSteria",
    "Inetum", "Atos", "Orange", "Accenture", "Oracle", "IBM", "Dell",
    "SocieteGenerale", "BNPParibas", "AXA", "DXC", "SQLI", "Worldline", "Deloitte",
]

COUNTRY_TO_ISO2: dict[str, str] = {
    "morocco": "ma", "maroc": "ma", "france": "fr", "germany": "de", "deutschland": "de",
    "united kingdom": "gb", "uk": "gb", "england": "gb", "spain": "es", "espana": "es",
    "italy": "it", "netherlands": "nl", "belgium": "be", "switzerland": "ch", "poland": "pl",
    "portugal": "pt", "ireland": "ie", "sweden": "se", "norway": "no", "denmark": "dk",
    "finland": "fi", "austria": "at", "romania": "ro", "czechia": "cz", "czech republic": "cz",
    "united states": "us", "usa": "us", "u.s.": "us", "canada": "ca", "brazil": "br",
    "mexico": "mx", "argentina": "ar", "colombia": "co", "india": "in", "singapore": "sg",
    "australia": "au", "japan": "jp", "uae": "ae", "united arab emirates": "ae",
    "saudi arabia": "sa", "egypt": "eg", "tunisia": "tn", "south africa": "za", "nigeria": "ng",
}


COUNTRY_MAJOR_CITIES: dict[str, tuple[str, ...]] = {
    "ma": ("morocco", "maroc", "casablanca", "rabat", "marrakech", "tanger", "tangier", "tetouan", "fes", "fez", "agadir", "kenitra", "sale", "technopolis", "casanearshore"),
    "fr": ("france", "paris", "lyon", "marseille", "toulouse", "nantes", "bordeaux", "lille"),
    "de": ("germany", "deutschland", "berlin", "munich", "hamburg", "frankfurt", "cologne"),
    "gb": ("united kingdom", "london", "manchester", "edinburgh", "bristol", "cambridge"),
    "es": ("spain", "madrid", "barcelona", "valencia", "seville"),
    "ca": ("canada", "toronto", "vancouver", "montreal", "ottawa", "waterloo"),
    "us": ("united states", "new york", "san francisco", "austin", "seattle", "boston", "chicago"),
}


def country_to_iso2(country_or_location: str) -> tuple[str, str]:
    """Map a candidate location string (e.g. 'Lyon, France' or 'Morocco') to (iso2, display_country)."""
    raw = (country_or_location or "").strip()
    if not raw:
        return "", ""
    part = raw.split(",")[-1].strip()
    low = part.lower()
    if len(low) == 2 and low.isalpha():
        return low, part.upper()
    for name, code in COUNTRY_TO_ISO2.items():
        if name in low or low == name:
            return code, part
    return "", part


def get_watchlist_path(data_dir: Path | str | None = None) -> Path:
    base = Path(data_dir) if data_dir else get_data_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / "ats_watchlist.json"


def load_ats_watchlist(data_dir: Path | str | None = None) -> list[dict[str, str]]:
    path = get_watchlist_path(data_dir)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return [
                    {
                        "ats": str(it.get("ats", "")).strip().lower(),
                        "slug": str(it.get("slug", "")).strip(),
                        "company": str(it.get("company") or it.get("slug") or "").strip(),
                    }
                    for it in data
                    if isinstance(it, dict) and it.get("ats") and it.get("slug")
                ]
        except Exception:
            pass
    save_ats_watchlist(DEFAULT_ATS_WATCHLIST, data_dir=data_dir)
    return list(DEFAULT_ATS_WATCHLIST)


def save_ats_watchlist(entries: list[dict[str, str]], data_dir: Path | str | None = None) -> list[dict[str, str]]:
    path = get_watchlist_path(data_dir)
    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for it in entries:
        ats = str(it.get("ats", "")).strip().lower()
        slug = str(it.get("slug", "")).strip().lower()
        if ats not in ("greenhouse", "lever", "ashby") or not slug:
            continue
        if (ats, slug) in seen:
            continue
        seen.add((ats, slug))
        deduped.append({"ats": ats, "slug": slug, "company": str(it.get("company") or slug).strip()})
    path.write_text(json.dumps(deduped, indent=2, ensure_ascii=False), encoding="utf-8")
    return deduped


def discover_ats_from_url(url: str, company: str = "", data_dir: Path | str | None = None) -> dict[str, str] | None:
    """Detect Greenhouse / Lever / Ashby board slug from a job URL and persist it to watchlist."""
    u = (url or "").strip()
    patterns = [
        ("greenhouse", r"boards\.greenhouse\.io/([a-zA-Z0-9_\-]+)"),
        ("greenhouse", r"job-boards\.greenhouse\.io/([a-zA-Z0-9_\-]+)"),
        ("lever", r"jobs\.lever\.co/([a-zA-Z0-9_\-]+)"),
        ("ashby", r"jobs\.ashbyhq\.com/([a-zA-Z0-9_\-\.]+)"),
    ]
    for ats, pat in patterns:
        m = re.search(pat, u, flags=re.I)
        if m:
            slug = m.group(1).strip().lower()
            if slug in ("embed", "jobs", "apply"):
                continue
            entry = {"ats": ats, "slug": slug, "company": company.strip() or slug.title()}
            wl = load_ats_watchlist(data_dir=data_dir)
            if not any(x["ats"] == ats and x["slug"] == slug for x in wl):
                wl.append(entry)
                save_ats_watchlist(wl, data_dir=data_dir)
            return entry
    return None


def _get_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def parse_greenhouse_payload(data: dict[str, Any], company: str, limit: int = 15) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in (data.get("jobs") or [])[:limit]:
        loc = ""
        loc_obj = it.get("location")
        if isinstance(loc_obj, dict):
            loc = str(loc_obj.get("name") or "")
        elif isinstance(loc_obj, str):
            loc = loc_obj
        url = str(it.get("absolute_url") or "").strip()
        out.append(
            {
                "source": "ats_greenhouse",
                "company": company,
                "title": str(it.get("title") or "").strip(),
                "url": url,
                "apply_url": url,
                "location_raw": loc.strip(),
                "salary_raw": "",
                "seniority": "",
                "description": strip_html(str(it.get("content") or "")),
                "posted_at": str(it.get("updated_at") or it.get("first_published") or "")[:10],
                "emails": [],
            }
        )
    return out


def parse_lever_payload(data: list[dict[str, Any]], company: str, limit: int = 15) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(data, list):
        return []
    for it in data[:limit]:
        cats = it.get("categories") or {}
        loc = str(cats.get("location") or it.get("workplaceType") or "").strip()
        workplace = str(it.get("workplaceType") or "").strip()
        if workplace and workplace.lower() not in loc.lower():
            loc = f"{loc} ({workplace})".strip()
        url = str(it.get("hostedUrl") or it.get("applyUrl") or "").strip()
        apply_url = str(it.get("applyUrl") or url).strip()
        desc = str(it.get("descriptionPlain") or strip_html(str(it.get("description") or "")))[:2400]
        out.append(
            {
                "source": "ats_lever",
                "company": company,
                "title": str(it.get("text") or "").strip(),
                "url": url,
                "apply_url": apply_url,
                "location_raw": loc,
                "salary_raw": "",
                "seniority": str(cats.get("commitment") or ""),
                "description": desc,
                "posted_at": str(it.get("publishedAt") or "")[:10],
                "emails": [],
            }
        )
    return out


def parse_ashby_payload(data: dict[str, Any], company: str, limit: int = 15) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for it in (data.get("jobs") or [])[:limit]:
        loc = str(it.get("location") or "").strip()
        if it.get("isRemote") and "remote" not in loc.lower():
            loc = f"Remote - {loc}" if loc else "Remote"
        url = str(it.get("jobUrl") or it.get("applyUrl") or "").strip()
        apply_url = str(it.get("applyUrl") or url).strip()
        desc = str(it.get("descriptionPlain") or strip_html(str(it.get("descriptionHtml") or "")))[:2400]
        out.append(
            {
                "source": "ats_ashby",
                "company": company,
                "title": str(it.get("title") or "").strip(),
                "url": url,
                "apply_url": apply_url,
                "location_raw": loc,
                "salary_raw": "",
                "seniority": str(it.get("employmentType") or ""),
                "description": desc,
                "posted_at": str(it.get("publishedAt") or "")[:10],
                "emails": [],
            }
        )
    return out


def _title_looks_engineering(title: str) -> bool:
    return bool(
        re.search(
            r"\b(?:engineer|developer|software|full[\s-]?stack|backend|back[\s-]?end|frontend|front[\s-]?end|systems?|platform|infrastructure|devops|sre|python|typescript|c\+\+|rust|golang|ai|ml|web|application)\b",
            title or "",
            flags=re.I,
        )
    )


def _fetch_single_watchlist_board(entry: dict[str, str], per_board_limit: int, engineering_only: bool) -> list[dict[str, Any]]:
    ats = entry["ats"]
    slug = entry["slug"]
    company = entry["company"]
    try:
        if ats == "greenhouse":
            data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true", timeout=9)
            jobs = parse_greenhouse_payload(data, company, limit=per_board_limit * 3)
        elif ats == "lever":
            data = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=9)
            jobs = parse_lever_payload(data, company, limit=per_board_limit * 3)
        elif ats == "ashby":
            data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=9)
            jobs = parse_ashby_payload(data, company, limit=per_board_limit * 3)
        else:
            return []
        if engineering_only:
            jobs = [j for j in jobs if _title_looks_engineering(j.get("title", ""))]
        return jobs[:per_board_limit]
    except Exception:
        return []


def fetch_ats_watchlist_jobs(
    max_boards: int = 60,
    per_board_limit: int = 10,
    engineering_only: bool = True,
    data_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Query public Greenhouse, Lever, and Ashby JSON APIs in parallel for fast multi-board discovery."""
    wl = load_ats_watchlist(data_dir=data_dir)
    # Merge any newly added default boards so existing watchlists automatically gain new remote companies
    existing_keys = {(x["ats"].lower(), x["slug"].lower()) for x in wl}
    merged = list(wl)
    for d in DEFAULT_ATS_WATCHLIST:
        if (d["ats"].lower(), d["slug"].lower()) not in existing_keys:
            merged.append(d)
    target_boards = merged[:max_boards]
    out: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(_fetch_single_watchlist_board, e, per_board_limit, engineering_only) for e in target_boards]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result() or [])
            except Exception:
                pass
    return out


def _fetch_smartrecruiters_country_company(company: str, iso2: str, country_label: str, limit: int = 20) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{company}/postings?country={iso2}&limit={limit}", timeout=9)
        for it in data.get("content") or []:
            title = str(it.get("name") or "").strip()
            if not _title_looks_engineering(title) and not re.search(r"\b(d[eé]veloppeur|ing[eé]nieur|ia|cloud|data|qa)\b", title, re.I):
                continue
            loc_obj = it.get("location") or {}
            city = str(loc_obj.get("city") or country_label).strip()
            loc = f"{city}, {country_label}" if country_label.lower() not in city.lower() else city
            pid = str(it.get("id") or "").strip()
            comp_name = str((it.get("company") or {}).get("name") or company).strip()
            apply_url = f"https://jobs.smartrecruiters.com/{company}/{pid}"
            dept = str((it.get("department") or {}).get("label") or "")
            out.append(
                {
                    "source": f"smartrecruiters_{iso2}",
                    "company": comp_name,
                    "title": title,
                    "url": apply_url,
                    "apply_url": apply_url,
                    "location_raw": loc,
                    "salary_raw": "",
                    "seniority": "",
                    "description": f"{title} at {comp_name} in {loc}. Department: {dept}.",
                    "posted_at": str(it.get("releasedDate") or "")[:10],
                    "emails": [],
                }
            )
    except Exception:
        pass
    return out


def fetch_local_market_jobs(country_or_location: str = "", limit: int = 60) -> list[dict[str, Any]]:
    """Collect fresh local-country software/AI/cloud/DevOps roles via SmartRecruiters for ANY user country."""
    iso2, country_label = country_to_iso2(country_or_location)
    if not iso2:
        return []
    out: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [
            pool.submit(_fetch_smartrecruiters_country_company, c, iso2, country_label or iso2.upper(), 20)
            for c in SMARTRECRUITERS_ENTERPRISE_COMPANIES
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result() or [])
            except Exception:
                pass
    out.sort(key=lambda x: str(x.get("posted_at") or ""), reverse=True)
    return out[:limit]
