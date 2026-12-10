"""Universal Answer Memory Bank (<DATA_DIR>/qa_bank.json).

Prevents small local 3B-4B models from contradicting the candidate's facts on recurring ATS screening
questions (e.g. picking '5-9 years' instead of '2-4 years', guessing wrong timezone, or contradicting
work authorization / salary / notice period).

- Bootstraps automatically from the active user's profile.json (universal for any user).
- Fully editable via the Web Dashboard.
- Provides deterministic option-bucket matching before any LLM call is made.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from profile_store import get_data_dir, load_profile


def get_qa_bank_path(data_dir: Path | str | None = None) -> Path:
    base = Path(data_dir) if data_dir else get_data_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / "qa_bank.json"


def _infer_yoe_from_profile(profile: dict[str, Any]) -> int:
    if profile.get("years_of_experience") is not None:
        try:
            return max(0, int(profile["years_of_experience"]))
        except Exception:
            pass
    blob = " ".join(
        [
            str(profile.get("summary") or ""),
            str(profile.get("headline") or ""),
            " ".join(str(p.get("title") or "") for p in (profile.get("projects_and_experience") or [])),
        ]
    )
    m = re.search(r"\b(\d{1,2})\+?\s*(?:years?|yrs?)\b", blob, flags=re.I)
    if m:
        return min(30, int(m.group(1)))
    return 2


def _infer_country_and_city(location: str) -> tuple[str, str]:
    loc = (location or "").strip()
    if "," in loc:
        parts = [p.strip() for p in loc.split(",") if p.strip()]
        return parts[0], parts[-1]
    return loc, loc


def build_default_qa_bank(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    prof = profile or load_profile()
    city, country = _infer_country_and_city(str(prof.get("location") or ""))
    yoe = _infer_yoe_from_profile(prof)
    projects = prof.get("projects_and_experience") or []
    proud = ""
    if projects:
        p0 = projects[0]
        b0 = "; ".join(str(b) for b in (p0.get("bullets") or [])[:2])
        proud = f"{p0.get('title', '')} ({p0.get('stack', '')}): {b0}".strip(": ")
    langs = [str(l) for l in (prof.get("languages") or [])]

    return {
        "years_of_experience_num": yoe,
        "current_city": city,
        "country": country,
        "timezone": str(prof.get("timezone") or "UTC").strip(),
        "work_authorization": str(prof.get("work_authorization") or "Authorized to work remotely as an independent contractor / remote employee").strip(),
        "needs_visa_sponsorship": False,
        "willing_to_relocate": True,
        "remote_preference": "Remote (full-time or contract)",
        "notice_period": str(prof.get("availability") or "Immediately available").strip(),
        "salary_expectation_usd": "",
        "languages_spoken": ", ".join(langs) if langs else "English",
        "how_did_you_hear": "Company career page / Job board",
        "proud_project_story": proud,
        "why_remote_story": (
            "I work well in async-first engineering teams with clear written specs, regular PR reviews, "
            "and strong overlap across EU/UK/US-East working hours."
        ),
        "custom_qa": {},
        "pending_qa": [],
    }


def load_qa_bank(data_dir: Path | str | None = None, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    path = get_qa_bank_path(data_dir)
    defaults = build_default_qa_bank(profile)
    if path.is_file():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                merged = {**defaults, **saved}
                if not isinstance(merged.get("custom_qa"), dict):
                    merged["custom_qa"] = {}
                if not isinstance(merged.get("pending_qa"), list):
                    merged["pending_qa"] = []
                return merged
        except Exception:
            pass
    save_qa_bank(defaults, data_dir=data_dir)
    return defaults


def save_qa_bank(data: dict[str, Any], data_dir: Path | str | None = None) -> dict[str, Any]:
    path = get_qa_bank_path(data_dir)
    clean = dict(data)
    if "years_of_experience_num" in clean:
        try:
            clean["years_of_experience_num"] = max(0, int(clean["years_of_experience_num"]))
        except Exception:
            clean["years_of_experience_num"] = 2
    path.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
    return clean


def log_pending_qa(question: str, answer: str, data_dir: Path | str | None = None) -> None:
    """Record a newly LLM-answered screening question so the user can approve it into custom_qa."""
    q = (question or "").strip()
    a = (answer or "").strip()
    if not q or not a or len(q) < 6:
        return
    bank = load_qa_bank(data_dir=data_dir)
    pending = list(bank.get("pending_qa") or [])
    if any(str(p.get("question", "")).lower() == q.lower() for p in pending if isinstance(p, dict)):
        return
    if any(k.lower() == q.lower() for k in (bank.get("custom_qa") or {})):
        return
    pending.insert(0, {"question": q[:200], "answer": a[:500]})
    bank["pending_qa"] = pending[:25]
    save_qa_bank(bank, data_dir=data_dir)


def match_yoe_option(yoe: int, options: list[str]) -> str | None:
    """Pick the exact range/bucket option containing `yoe` (e.g. yoe=2 -> '2-4 years', never '5-9')."""
    best: tuple[int, str] | None = None
    for opt in options:
        text = str(opt).strip()
        if not text:
            continue
        # Range like "2-4", "2 - 4 years", "2 to 5"
        m_range = re.search(r"(\d+)\s*(?:-|–|—|to)\s*(\d+)", text, flags=re.I)
        if m_range:
            lo, hi = int(m_range.group(1)), int(m_range.group(2))
            if lo <= yoe <= hi:
                span = hi - lo
                if best is None or span < best[0]:
                    best = (span, text)
            continue
        # Less than / under
        m_lt = re.search(r"(?:<|less\s+than|under)\s*(\d+)", text, flags=re.I)
        if m_lt:
            hi = int(m_lt.group(1))
            if yoe < hi:
                return text
            continue
        # Plus like "5+", "3+ years"
        m_plus = re.search(r"(\d+)\s*\+", text)
        if m_plus:
            lo = int(m_plus.group(1))
            if yoe >= lo:
                if best is None or (100 - lo) < best[0]:
                    best = (100 - lo, text)
            continue
        # Exact single number like "2 years" or "2"
        m_exact = re.fullmatch(r"\s*(\d+)\s*(?:years?|yrs?)?\s*", text, flags=re.I)
        if m_exact and int(m_exact.group(1)) == yoe:
            return text
    return best[1] if best else None


def _pick_yes_no(options: list[str], value: bool) -> str | None:
    target = "yes" if value else "no"
    for opt in options:
        low = str(opt).strip().lower()
        if low == target or low.startswith(target + " ") or low.startswith(target + ","):
            return str(opt)
    return "Yes" if value else "No"


def match_qa_answer(
    label: str,
    field_type: str,
    options: list[str] | None,
    qa_bank: dict[str, Any],
    profile: dict[str, Any] | None = None,
) -> str | None:
    """Deterministically answer recurring ATS screening questions using qa_bank.

    Returns None when the question is job-specific / open-ended and should go to the LLM.
    """
    lbl = (label or "").strip().lower()
    opts = [str(o).strip() for o in (options or []) if str(o).strip()]
    if not lbl:
        return None

    # 1. Exact/substring match in user's custom_qa bank first
    for q_key, q_val in (qa_bank.get("custom_qa") or {}).items():
        if q_key and q_key.strip().lower() in lbl and str(q_val).strip():
            return str(q_val).strip()

    # 2A. "At least N years of experience..." Yes/No screening gate
    m_min_yrs = re.search(r"\b(?:at\s+least|minimum\s+(?:of\s+)?|>=?)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", lbl)
    if m_min_yrs and opts and any("yes" in o.lower() for o in opts) and any("no" in o.lower() for o in opts):
        yoe = int(qa_bank.get("years_of_experience_num", 2))
        return _pick_yes_no(opts, yoe >= int(m_min_yrs.group(1)))

    # 2. Years of experience (radio/select/number/text)
    if re.search(r"\b(?:years?\s+of\s+(?:relevant\s+|professional\s+|industry\s+|work\s+)?experience|how\s+many\s+years|yoe)\b", lbl):
        yoe = int(qa_bank.get("years_of_experience_num", 2))
        if opts:
            picked = match_yoe_option(yoe, opts)
            if picked:
                return picked
        return str(yoe)

    # 3. Visa sponsorship
    if re.search(r"\b(?:visa|sponsorship|sponsor)\b", lbl):
        needs = bool(qa_bank.get("needs_visa_sponsorship", False))
        if opts:
            return _pick_yes_no(opts, needs)
        return "Yes" if needs else "No"

    # 4. Relocation
    if re.search(r"\b(?:relocat(?:e|ion)|willing\s+to\s+move)\b", lbl):
        reloc = bool(qa_bank.get("willing_to_relocate", True))
        if opts:
            return _pick_yes_no(opts, reloc)
        return "Yes" if reloc else "No"

    # 5. Timezone
    if re.search(r"\b(?:time\s*zone|timezone|utc|gmt)\b", lbl):
        tz = str(qa_bank.get("timezone") or (profile or {}).get("timezone") or "UTC").strip()
        if opts:
            for o in opts:
                if tz.lower() in o.lower() or ("utc+0" in o.lower() and tz.upper() == "UTC") or ("gmt+0" in o.lower() and tz.upper() == "UTC"):
                    return o
        return tz

    # 6. Country / Location (never hijack phone "country code" fields)
    if not re.search(r"\b(?:phone|tel|mobile|whatsapp|country\s+code)\b", lbl) and re.search(
        r"\b(?:country(?!\s+code)|where\s+are\s+you\s+(?:located|based)|location\s*\(?country)\b", lbl
    ):
        country = str(qa_bank.get("country") or "").strip()
        if country:
            if opts:
                for o in opts:
                    if country.lower() in o.lower():
                        return o
                for fb in ("somewhere else", "other", "worldwide", "international", "outside"):
                    for o in opts:
                        if fb in o.lower():
                            return o
            return country

    # 7. Notice period / availability / start date
    if re.search(r"\b(?:notice\s+period|when\s+can\s+you\s+start|earliest\s+start|availability)\b", lbl):
        avail = str(qa_bank.get("notice_period") or "Immediately available").strip()
        if opts:
            for key in ("immediate", "asap", "now", "0 week", "1 week", "2 week", "two week", "up to", "1 month", "< 1", "less than"):
                for o in opts:
                    if key in o.lower():
                        return o
        return avail

    # 8. Salary expectation (only if user configured one)
    if re.search(r"\b(?:salary|compensation|pay\s+expectation|desired\s+rate)\b", lbl):
        sal = str(qa_bank.get("salary_expectation_usd") or "").strip()
        if sal:
            return sal

    # 9. How did you hear about us?
    if re.search(r"\b(?:how\s+(?:did\s+you\s+hear|you\s+heard)|where\s+did\s+you\s+(?:find|see)|referral\s+source)\b", lbl):
        src = str(qa_bank.get("how_did_you_hear") or "LinkedIn / Company career page").strip()
        if opts:
            # Prefer real specific sources before falling back to "Other (please specify)"
            for key in ("career", "website", "job board", "linkedin", "hacker news", "social", "news", "online", "user", "other"):
                for o in opts:
                    if key in o.lower():
                        return o
        return src

    # 10. Languages spoken
    if re.search(r"\b(?:languages?\s+(?:spoken|you\s+speak)|english\s+proficiency|level\s+(?:of|in)\s+english|fluent\s+in\s+english)\b", lbl):
        if "english" in lbl and opts:
            if any("yes" in o.lower() for o in opts) and any("no" in o.lower() for o in opts):
                return _pick_yes_no(opts, True)
            for key in ("fluent", "native", "professional", "full", "c1", "c2", "b2", "advanced"):
                for o in opts:
                    if key in o.lower():
                        return o
        return str(qa_bank.get("languages_spoken") or "English").strip()

    # 11. Tech / AI-tooling Yes-No questions grounded directly in candidate skills
    if opts and any("yes" in o.lower() for o in opts) and any("no" in o.lower() for o in opts):
        if re.search(r"\b(?:ai\s+coding\s+tools|claude\s+code|cursor|github\s+copilot|ai[- ]assisted)\b", lbl):
            prof_skills = " ".join(str(s).lower() for s in ((profile or {}).get("skills") or []))
            if qa_bank.get("uses_ai_coding_tools") is not None:
                return _pick_yes_no(opts, bool(qa_bank["uses_ai_coding_tools"]))
            if any(k in prof_skills for k in ("ai", "llm", "rag", "langchain", "claude", "cursor", "copilot")):
                return _pick_yes_no(opts, True)
        if re.search(r"\b(?:experience\s+with|worked\s+with|proficient\s+(?:in|with)|familiar\s+with|hands[- ]on)\b", lbl):
            prof = profile or {}
            skill_tokens = [str(s).lower().strip() for s in (prof.get("skills") or []) if len(str(s).strip()) >= 3]
            for gh in (prof.get("github_projects") or []):
                skill_tokens.extend([x.lower().strip() for x in re.split(r"[,·/|]+", str(gh.get("stack") or "")) if len(x.strip()) >= 3])
            for sk in skill_tokens:
                if re.search(rf"(?<![a-z0-9]){re.escape(sk)}(?![a-z0-9])", lbl):
                    return _pick_yes_no(opts, True)

    return None


_DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "systems": ("c", "c++", "socket", "http", "server", "network", "kernel", "linux", "nginx", "docker", "k3s", "kubernetes", "devops", "ops", "outage", "incident", "latency", "performance", "concurrency", "non-blocking"),
    "realtime": ("websocket", "socket.io", "chat", "multiplayer", "live", "real-time", "realtime", "stream", "channels", "redis", "async"),
    "backend": ("api", "rest", "django", "fastapi", "spring", "node", "express", "postgres", "postgresql", "sql", "database", "auth", "jwt", "scale", "security", "bug", "architecture"),
    "frontend": ("react", "next.js", "nextjs", "typescript", "javascript", "ui", "ux", "tailwind", "redux", "three.js", "mobile", "react native", "maps"),
    "ai": ("ai", "llm", "rag", "langchain", "vector", "embedding", "bm25", "chatbot", "search", "whisper"),
    "testing": ("test", "vitest", "playwright", "ci/cd", "github actions", "qa", "reliability"),
}


def rank_projects_for_question(
    question: str,
    profile: dict[str, Any] | None,
    role_context: str = "",
    exclude_titles: set[str] | list[str] | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Select the most relevant candidate projects/experience for a specific form question, diversifying across entries."""
    prof = profile or {}
    q_low = (question or "").lower()
    ctx_low = f"{q_low} {(role_context or '').lower()}"
    excluded = {str(t).strip().lower() for t in (exclude_titles or ()) if str(t).strip()}

    raw_items: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    for group_key in ("projects", "experience", "projects_and_experience", "github_projects"):
        for item in (prof.get(group_key) or []):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title or title.lower() in seen_titles:
                continue
            seen_titles.add(title.lower())
            raw_items.append(item)

    more_txt = str((prof.get("more_projects_section") or {}).get("text") or "").strip()
    if more_txt:
        for chunk in re.split(r"\s*·\s*", more_txt):
            chunk = chunk.strip().rstrip(".")
            if len(chunk) >= 8 and chunk.lower() not in seen_titles:
                seen_titles.add(chunk.lower())
                raw_items.append({"title": chunk, "stack": "", "dates": "", "bullets": [chunk]})

    if not raw_items:
        return []

    q_tokens = {w for w in re.findall(r"[a-z0-9.+#-]{3,}", q_low)}
    ctx_tokens = {w for w in re.findall(r"[a-z0-9.+#-]{3,}", ctx_low)}

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for idx, item in enumerate(raw_items):
        title = str(item.get("title") or "")
        stack = str(item.get("stack") or "")
        bullets = [str(b) for b in (item.get("bullets") or []) if str(b).strip()]
        blob = f"{title} {stack} {' '.join(bullets)}".lower()

        sc = 0.0
        # Exact token match with question gets higher weight than general job header context
        for tok in q_tokens:
            if tok in blob:
                sc += 3.0
        for tok in ctx_tokens - q_tokens:
            if tok in blob:
                sc += 1.0

        # Domain affinity match (maps problem/incident/scaling/team questions to fitting projects)
        for _dom, kws in _DOMAIN_HINTS.items():
            if any(k in q_low for k in kws):
                dom_hits = sum(1 for k in kws if k in blob)
                sc += min(6.0, dom_hits * 1.5)

        if any(w in q_low for w in ("team", "collaborat", "intern", "company", "work experience", "production")):
            if any(w in blob for w in ("team", "intern", "freelance", "live", "production", "500+")):
                sc += 2.5

        # Diversity penalty so multiple questions on one form don't repeat Project #0 every time
        if title.lower() in excluded:
            sc -= 50.0
        else:
            # Slight tie-breaker favoring curated primary entries over 1-line side projects when ties happen
            sc += max(0.0, (len(bullets) - 0.5)) * 0.4 - idx * 0.05

        scored.append((sc, -idx, item))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored[: max(1, limit)]]
