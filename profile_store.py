"""Universal document storage, text extraction (PDF/TXT/MD), local-LLM profile analyzer,
job suitability criteria, and persistent job-leads queue.
"""

from __future__ import annotations

import json
import os
import re
import uuid
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any

from llm_client import chat_json

ROOT = Path(__file__).resolve().parent


def get_env_file_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    override = os.getenv("ENV_FILE_PATH", "").strip()
    return Path(override) if override else (ROOT / ".env")


def parse_env_file(path: Path | None = None) -> dict[str, str]:
    target = get_env_file_path(path)
    out: dict[str, str] = {}
    if not target.is_file():
        return out
    for raw in target.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        clean_k = k.strip().lstrip("\ufeff")
        if clean_k:
            out[clean_k] = v.strip().strip('"').strip("'")
    return out


def load_env_file(path: Path | None = None, override: bool = False) -> None:
    for k, v in parse_env_file(path).items():
        if override or k not in os.environ or not os.environ.get(k):
            os.environ[k] = v


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 6:
        return "•" * len(s)
    prefix = s[:4] if s.startswith(("ghp_", "github_pat_")) else ""
    return f"{prefix}{'•' * 8}{s[-4:]}"


def update_env_file(updates: dict[str, str | None], path: Path | None = None) -> Path:
    """Safely update keys in .env while preserving comments/other settings, and sync os.environ live.

    Pass empty string '' or None for a key in `updates` to remove/unset that key from .env and os.environ.
    """
    target = get_env_file_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    else:
        ex = ROOT / ".env.example"
        lines = ex.read_text(encoding="utf-8", errors="replace").splitlines() if ex.is_file() else []

    remaining = {str(k).strip(): ("" if v is None else str(v).strip()) for k, v in updates.items() if str(k).strip()}
    new_lines: list[str] = []
    handled: set[str] = set()

    for ln in lines:
        stripped = ln.strip()
        # Match active KEY=... or commented template # KEY=...
        m = re.match(r"^(?:#\s*)?([A-Z0-9_]+)\s*=", stripped)
        if m and m.group(1) in remaining and not m.group(1) in handled:
            key = m.group(1)
            new_val = remaining[key]
            handled.add(key)
            if new_val:
                new_lines.append(f"{key}={new_val}")
            # If clearing a key that was active, drop the active line cleanly
            continue
        new_lines.append(ln)

    for key, new_val in remaining.items():
        if key not in handled and new_val:
            new_lines.append(f"{key}={new_val}")

    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    for key, new_val in remaining.items():
        if new_val:
            os.environ[key] = new_val
        else:
            os.environ.pop(key, None)
    return target


def get_masked_credentials_status(path: Path | None = None) -> dict[str, Any]:
    """Return masked status of .env secrets without exposing raw tokens, keys, or app passwords."""
    load_env_file(path, override=True)
    gh_tok = os.getenv("GITHUB_TOKEN", "").strip()
    gmail_addr = os.getenv("GMAIL_ADDRESS", "").strip()
    gmail_name = os.getenv("GMAIL_DISPLAY_NAME", "").strip()
    gmail_pw = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    oa_key = os.getenv("OPENAI_API_KEY", "").strip()
    ant_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    gem_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    raw_llm_key = os.getenv("LLM_API_KEY", "").strip()
    custom_key = "" if raw_llm_key.lower() == "ollama" else raw_llm_key
    return {
        "env_path": str(get_env_file_path(path)),
        "github_token_set": bool(gh_tok),
        "github_token_masked": _mask_secret(gh_tok),
        "gmail_address": gmail_addr,
        "gmail_display_name": gmail_name,
        "gmail_app_password_set": bool(gmail_pw),
        "gmail_app_password_masked": _mask_secret(re.sub(r"\s+", "", gmail_pw)),
        "llm_provider": os.getenv("LLM_PROVIDER", "").strip().lower(),
        "llm_base_url": os.getenv("LLM_BASE_URL", "http://localhost:11434/v1").strip(),
        "llm_struct_model": os.getenv("LLM_STRUCT_MODEL", "").strip(),
        "llm_writer_model": os.getenv("LLM_WRITER_MODEL", "").strip(),
        "openai_key_set": bool(oa_key),
        "openai_key_masked": _mask_secret(oa_key),
        "anthropic_key_set": bool(ant_key),
        "anthropic_key_masked": _mask_secret(ant_key),
        "gemini_key_set": bool(gem_key),
        "gemini_key_masked": _mask_secret(gem_key),
        "openrouter_key_set": bool(or_key),
        "openrouter_key_masked": _mask_secret(or_key),
        "groq_key_set": bool(groq_key),
        "groq_key_masked": _mask_secret(groq_key),
        "custom_llm_key_set": bool(custom_key),
        "custom_llm_key_masked": _mask_secret(custom_key),
    }


load_env_file()

BASIC_PROFILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "full_name": {"type": "string"},
        "email": {"type": "string"},
        "phone": {"type": "string"},
        "location": {"type": "string"},
        "timezone": {"type": "string"},
        "years_of_experience": {"type": "integer"},
        "work_authorization": {"type": "string"},
        "availability": {"type": "string"},
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "github": {"type": "string"},
        "linkedin": {"type": "string"},
        "portfolio": {"type": "string"},
        "skills": {"type": "array", "items": {"type": "string"}},
        "education": {"type": "array", "items": {"type": "string"}},
        "languages": {"type": "array", "items": {"type": "string"}},
        "document_guidance": {"type": "string"},
    },
    "required": ["full_name", "email", "location", "summary", "skills"],
}

PROJECTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "projects_and_experience": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "stack": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "title", "stack", "bullets"],
            },
        },
    },
    "required": ["projects_and_experience"],
}


def get_data_dir() -> Path:
    raw = os.getenv("DATA_DIR", "").strip()
    d = Path(raw) if raw else (ROOT / "data")
    (d / "uploads").mkdir(parents=True, exist_ok=True)
    (d / "outputs").mkdir(parents=True, exist_ok=True)
    return d


def _manifest_path() -> Path:
    return get_data_dir() / "docs_manifest.json"


def _profile_path() -> Path:
    return get_data_dir() / "profile.json"


def _leads_path() -> Path:
    return get_data_dir() / "leads.json"


def default_criteria() -> dict[str, Any]:
    return {
        "target_roles": [
            "Full-Stack Engineer",
            "Backend Engineer",
            "Software Engineer",
            "Systems Engineer",
            "AI / RAG Engineer",
            "Product Engineer",
        ],
        "must_match_any": [
            "python", "django", "fastapi", "typescript", "javascript", "next.js", "nextjs",
            "react", "node", "node.js", "postgres", "postgresql", "c++", "docker", "kubernetes",
            "linux", "spring", "java", "ai", "llm", "rag",
        ],
        "exclude_keywords": [
            "sales", "account executive", "business development", "recruiter", "esl teacher",
            "customer support", "commission only", "unpaid", "security clearance", "us citizen only",
        ],
        "allowed_locations": [
            "worldwide", "global", "anywhere", "async",
            "emea", "utc", "gmt", "cet", "europe", "remote",
        ],
        "max_years_required": 5,
        "min_fit_score": 7,
        "require_remote_compatible": True,
    }


def default_profile() -> dict[str, Any]:
    return {
        "full_name": "",
        "email": "",
        "phone": "",
        "location": "",
        "timezone": "",
        "work_authorization": "",
        "availability": "Immediately / flexible",
        "headline": "Software Engineer",
        "summary": "",
        "links": {"github": "", "linkedin": "", "portfolio": ""},
        "skills": [],
        "projects_and_experience": [],
        "github_projects": [],
        "github_repos_selected": [],
        "education": [],
        "languages": [],
        "document_guidance": "",
        "criteria": default_criteria(),
    }


def load_profile() -> dict[str, Any]:
    p = _profile_path()
    base = default_profile()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            base.update(data)
            if isinstance(data.get("links"), dict):
                base["links"] = {**default_profile()["links"], **data["links"]}
            if isinstance(data.get("criteria"), dict):
                base["criteria"] = {**default_criteria(), **data["criteria"]}
            return base
        except Exception:
            pass
    return base


def save_profile(profile: dict[str, Any]) -> dict[str, Any]:
    base = default_profile()
    base.update(profile)
    if isinstance(profile.get("links"), dict):
        base["links"] = {**default_profile()["links"], **profile["links"]}
    if isinstance(profile.get("criteria"), dict):
        base["criteria"] = {**default_criteria(), **profile["criteria"]}
    _profile_path().write_text(json.dumps(base, indent=2, ensure_ascii=False), encoding="utf-8")
    return base


def load_manifest() -> list[dict[str, Any]]:
    mp = _manifest_path()
    if mp.is_file():
        try:
            items = json.loads(mp.read_text(encoding="utf-8"))
            if isinstance(items, list):
                return items
        except Exception:
            pass
    return []


def save_manifest(items: list[dict[str, Any]]) -> None:
    _manifest_path().write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")


def _extract_pdf_pure_python(pdf_bytes: bytes) -> str:
    chunks: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, flags=re.S):
        stream = m.group(1)
        data = stream
        try:
            data = zlib.decompress(stream)
        except Exception:
            pass
        for lit in re.findall(rb"\(([^()\\]*(?:\\.[^()\\]*)*)\)", data):
            try:
                s = lit.decode("latin-1").replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
                if any(c.isalnum() for c in s):
                    chunks.append(s)
            except Exception:
                pass
    return re.sub(r"\s+", " ", " ".join(chunks)).strip()


def extract_text_from_file(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".txt", ".md", ".markdown", ".json", ".csv"):
        return path.read_text(encoding="utf-8", errors="replace").strip()

    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore

            reader = PdfReader(str(path))
            pages = [(pg.extract_text() or "").strip() for pg in reader.pages]
            joined = "\n\n".join(p for p in pages if p)
            if joined.strip():
                return joined.strip()
        except Exception:
            pass
        try:
            import fitz  # type: ignore

            doc = fitz.open(str(path))
            joined = "\n\n".join(page.get_text() for page in doc)
            doc.close()
            if joined.strip():
                return joined.strip()
        except Exception:
            pass
        return _extract_pdf_pure_python(path.read_bytes())

    return ""


def _safe_filename(name: str) -> str:
    base = Path(name).name
    cleaned = re.sub(r"[^a-zA-Z0-9._\- ]+", "_", base).strip()
    return cleaned or f"document_{uuid.uuid4().hex[:6]}.pdf"


def add_uploaded_document(
    filename: str,
    content: bytes,
    role: str = "supporting",
    description: str = "",
) -> dict[str, Any]:
    role_clean = role.strip().lower()
    if role_clean not in ("cv", "transcript", "supporting"):
        role_clean = "supporting"

    uploads_dir = get_data_dir() / "uploads"
    safe = _safe_filename(filename)
    target = uploads_dir / safe
    manifest = load_manifest()
    if target.exists():
        manifest = [m for m in manifest if m.get("filename") != safe]

    target.write_bytes(content)
    extracted = extract_text_from_file(target)
    (uploads_dir / f"{safe}.extracted.txt").write_text(extracted, encoding="utf-8")

    default_desc = {
        "cv": "Primary CV / Resume",
        "transcript": "Academic / Coding School Transcript (attach as additional file for engineering/academic roles)",
        "supporting": "Supporting document (projects, certificates, or notes)",
    }[role_clean]

    entry = {
        "id": uuid.uuid4().hex[:10],
        "filename": safe,
        "role": role_clean,
        "description": description.strip() or default_desc,
        "path": str(target),
        "size_kb": round(len(content) / 1024, 1),
        "extracted_chars": len(extracted),
        "text_excerpt": extracted[:300],
        "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    manifest.insert(0, entry)
    save_manifest(manifest)
    return entry


def delete_uploaded_document(doc_id: str) -> bool:
    manifest = load_manifest()
    kept = []
    removed = False
    for m in manifest:
        if m.get("id") == doc_id:
            removed = True
            p = Path(m.get("path", ""))
            if p.is_file():
                p.unlink(missing_ok=True)
            (p.parent / f"{p.name}.extracted.txt").unlink(missing_ok=True)
        else:
            kept.append(m)
    if removed:
        save_manifest(kept)
    return removed


def get_document_by_role(role: str) -> Path | None:
    for m in load_manifest():
        if m.get("role") == role:
            p = Path(m.get("path", ""))
            if p.is_file():
                return p
    return None


def _clean_date_split(line: str) -> tuple[str, str]:
    """Split trailing date range (e.g. '2025 – Present' or '2025 – 2026' or '2026') from a heading line."""
    m = re.search(r"\s+((?:19|20)\d{2}(?:\s*[–\-—]\s*(?:Present|Current|(?:19|20)\d{2}))?)\s*$", line)
    if m:
        return line[: m.start()].strip(), m.group(1).strip()
    return line.strip(), ""


def _split_title_and_stack(head: str) -> tuple[str, str]:
    """Split inline tech stack separated by 2+ spaces or ' · ' cluster from entry title."""
    # Pattern like "ProjectAlpha: B2B Platform   Django · Channels · PostgreSQL"
    m = re.search(r"\s{2,}(.+)$", head)
    if m:
        return head[: m.start()].strip(), m.group(1).strip()
    return head.strip(), ""


def parse_cv_sections_lossless(cv_text: str) -> dict[str, Any]:
    """Universally & losslessly parse a standard multi-section CV text without dropping any bullets or sections."""
    lines = [ln.rstrip() for ln in (cv_text or "").splitlines() if ln.strip()]
    if not lines:
        return {}

    sec_re = re.compile(
        r"^(SUMMARY|PROFILE|ABOUT|PROJECTS|SELECTED\s+PROJECTS|EXPERIENCE|WORK\s+EXPERIENCE|"
        r"PROFESSIONAL\s+EXPERIENCE|TECHNICAL\s+SKILLS|SKILLS|EDUCATION|ACHIEVEMENTS(?:\s*&\s*LANGUAGES)?|"
        r"AWARDS|LANGUAGES|MORE\s+FROM.+|SIDE\s+PROJECTS|OTHER\s+PROJECTS)$",
        re.I,
    )

    # Extract header (lines before first section heading)
    first_sec_idx = len(lines)
    for i, ln in enumerate(lines):
        if sec_re.match(ln.strip()):
            first_sec_idx = i
            break

    header_lines = lines[:first_sec_idx]
    sections: list[tuple[str, list[str]]] = []
    cur_name = ""
    cur_lines: list[str] = []
    for ln in lines[first_sec_idx:]:
        if sec_re.match(ln.strip()):
            if cur_name:
                sections.append((cur_name, cur_lines))
            cur_name = ln.strip()
            cur_lines = []
        else:
            cur_lines.append(ln)
    if cur_name:
        sections.append((cur_name, cur_lines))

    if len(sections) < 2:
        return {}

    result: dict[str, Any] = {}

    # Parse header (name, headline, contact, links)
    if header_lines:
        h0 = header_lines[0].strip()
        # Handle pypdf concatenating Name + Headline on line 1 (e.g. "Alex MercerFull-Stack Developer · React...")
        m_cat = re.match(r"^([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})([A-Z][a-zA-Z0-9\-\s/]+·.+)$", h0)
        if m_cat:
            result["full_name"] = m_cat.group(1).strip()
            result["headline"] = re.sub(r"\s{2,}", " ", m_cat.group(2).strip())
        else:
            result["full_name"] = h0
            if len(header_lines) > 1 and "@" not in header_lines[1] and "http" not in header_lines[1].lower() and "github" not in header_lines[1].lower():
                result["headline"] = re.sub(r"\s{2,}", " ", header_lines[1].strip())
        header_blob = " ".join(header_lines)
        em = re.search(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", header_blob)
        if em:
            result["email"] = em.group(0)
        ph = re.search(r"\+\d[\d\s\-]{7,18}", header_blob)
        if ph:
            result["phone"] = ph.group(0).strip()
        links: dict[str, str] = {}
        gh = re.search(r"(?:https?://)?(?:www\.)?github\.com/[a-zA-Z0-9_\-]+", header_blob, re.I)
        if gh:
            links["github"] = gh.group(0) if gh.group(0).startswith("http") else "https://" + gh.group(0)
        li = re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[a-zA-Z0-9_\-]+", header_blob, re.I)
        if li:
            links["linkedin"] = li.group(0) if li.group(0).startswith("http") else "https://" + li.group(0)
        pf = re.search(r"(?:https?://)?[a-zA-Z0-9\-]+\.(?:vercel\.app|netlify\.app|dev|io|me)(?:/[^\s|]*)?", header_blob, re.I)
        if pf and "github" not in pf.group(0).lower() and "linkedin" not in pf.group(0).lower():
            links["portfolio"] = pf.group(0) if pf.group(0).startswith("http") else "https://" + pf.group(0)
        if links:
            result["links"] = links

    def _parse_entries(sec_lines: list[str], prefix: str) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        cur: dict[str, Any] | None = None
        for raw in sec_lines:
            is_bullet = bool(re.match(r"^(?:\s{2,}|\s*[\x7f•\-\*▪●◦\uf0b7]\s*)", raw))
            stripped = re.sub(r"^[\x7f•\-\*▪●◦\uf0b7\s]+", "", raw.strip()).strip()
            if not stripped:
                continue
            head_no_date, dates = _clean_date_split(stripped)
            # Entry title lines are unindented AND usually carry a date range or bold project/role format
            is_new_entry = (not is_bullet) and (
                bool(dates)
                or (cur is None)
                or (":" in stripped and len(stripped) < 120 and not stripped.endswith("."))
            )
            if is_new_entry:
                title, stack = _split_title_and_stack(head_no_date)
                slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:24] or f"{prefix}_{len(entries)+1}"
                cur = {"id": slug, "title": title, "stack": stack, "dates": dates, "bullets": []}
                entries.append(cur)
            elif cur is not None:
                # Continuation of wrapped bullet line vs new bullet
                if is_bullet or not cur["bullets"]:
                    cur["bullets"].append(stripped)
                else:
                    # Wrapped line (no leading indent/bullet) -> append to previous bullet cleanly
                    cur["bullets"][-1] = (cur["bullets"][-1] + " " + stripped).strip()
        return entries

    projects: list[dict[str, Any]] = []
    experience: list[dict[str, Any]] = []
    skill_groups: dict[str, list[str]] = {}
    all_skills: list[str] = []
    education: list[dict[str, str]] = []
    achievements: list[str] = []
    languages: list[str] = []
    more_projects_section: dict[str, str] | None = None

    for sec_name, slines in sections:
        up = sec_name.upper()
        if up in ("SUMMARY", "PROFILE", "ABOUT"):
            result["summary"] = re.sub(r"\s+", " ", " ".join(s.strip() for s in slines)).strip()
        elif "MORE FROM" in up or "SIDE PROJECTS" in up or "OTHER PROJECTS" in up:
            more_projects_section = {
                "heading": sec_name.strip(),
                "text": re.sub(r"\s+", " ", " ".join(s.strip() for s in slines)).strip(),
            }
        elif "PROJECT" in up:
            projects.extend(_parse_entries(slines, "proj"))
        elif "EXPERIENCE" in up:
            experience.extend(_parse_entries(slines, "exp"))
        elif "SKILL" in up:
            for ln in slines:
                s = ln.strip()
                if not s:
                    continue
                m_cat = re.match(r"^([A-Za-z][A-Za-z0-9 &/\-]{1,22}?)(?:\s*:\s*|\s+)(.+)$", s)
                if m_cat and "," in m_cat.group(2):
                    cat = m_cat.group(1).strip().rstrip(":")
                    items = [x.strip() for x in m_cat.group(2).split(",") if x.strip()]
                    skill_groups[cat] = items
                    all_skills.extend(items)
                else:
                    items = [x.strip() for x in re.split(r"[,·•|]+", s) if x.strip()]
                    all_skills.extend(items)
        elif "EDUCATION" in up:
            for ln in slines:
                s = ln.strip()
                if not s:
                    continue
                txt, dt = _clean_date_split(s)
                education.append({"text": txt, "dates": dt})
        elif "ACHIEVEMENT" in up or "AWARD" in up or "LANGUAGE" in up:
            joined_bullets: list[str] = []
            for raw in slines:
                is_b = bool(re.match(r"^(?:\s{2,}|\s*[\x7f•\-\*▪●◦\uf0b7]\s*)", raw))
                st = re.sub(r"^[\x7f•\-\*▪●◦\uf0b7\s]+", "", raw.strip()).strip()
                if not st:
                    continue
                if is_b or not joined_bullets:
                    joined_bullets.append(st)
                else:
                    joined_bullets[-1] = (joined_bullets[-1] + " " + st).strip()
            for item in joined_bullets:
                if item.lower().startswith("languages:"):
                    raw_langs = item.split(":", 1)[1].strip()
                    languages.extend([x.strip() for x in re.split(r"[·•,|]+", raw_langs) if x.strip()])
                elif up == "LANGUAGES":
                    languages.extend([x.strip() for x in re.split(r"[·•,|]+", item) if x.strip()])
                else:
                    achievements.append(item)

    if projects:
        result["projects"] = projects
    if experience:
        result["experience"] = experience
    if projects or experience:
        result["projects_and_experience"] = experience + projects
    if more_projects_section:
        result["more_projects_section"] = more_projects_section
    if skill_groups:
        result["skill_groups"] = skill_groups
    if all_skills:
        result["skills"] = list(dict.fromkeys(all_skills))
    if education:
        result["education"] = [f"{e['text']} ({e['dates']})" if e.get("dates") else e["text"] for e in education]
        result["education_items"] = education
    if achievements:
        result["achievements"] = achievements
    if languages:
        result["languages"] = languages

    return result


def refresh_extractions() -> list[dict[str, Any]]:
    manifest = load_manifest()
    uploads_dir = get_data_dir() / "uploads"
    changed = False
    for m in manifest:
        p = Path(m.get("path", ""))
        cache = uploads_dir / f"{p.name}.extracted.txt"
        txt = cache.read_text(encoding="utf-8", errors="replace").strip() if cache.is_file() else ""
        if not txt and p.is_file():
            txt = extract_text_from_file(p)
            if txt:
                cache.write_text(txt, encoding="utf-8")
        if txt and (m.get("extracted_chars") != len(txt) or m.get("text_excerpt") != txt[:300]):
            m["extracted_chars"] = len(txt)
            m["text_excerpt"] = txt[:300]
            changed = True
        m["extracted_text"] = txt
    if changed:
        # Don't bloat manifest.json on disk with full extracted_text
        save_manifest([{k: v for k, v in item.items() if k != "extracted_text"} for item in manifest])
    return manifest


def sync_profile_from_cv_lossless() -> dict[str, Any]:
    """Losslessly hydrate profile.json with every section/bullet/skill/achievement from the uploaded CV PDF."""
    manifest = refresh_extractions()
    cv_doc = next((m for m in manifest if m.get("role") == "cv"), None)
    if not cv_doc or not cv_doc.get("extracted_text"):
        return load_profile()
    parsed = parse_cv_sections_lossless(cv_doc["extracted_text"])
    if not parsed:
        return load_profile()
    existing = load_profile()
    merged = {**existing, **parsed}
    if existing.get("links") and parsed.get("links"):
        merged["links"] = {**existing["links"], **parsed["links"]}
    if existing.get("criteria"):
        merged["criteria"] = existing["criteria"]
    gh_projs = list(existing.get("github_projects") or [])
    if gh_projs:
        merged["github_projects"] = gh_projs
        cur_pe = list(merged.get("projects_and_experience") or [])
        seen_ids = {str(p.get("id") or "") for p in cur_pe}
        merged["projects_and_experience"] = (cur_pe + [g for g in gh_projs if str(g.get("id") or "") not in seen_ids])[:14]
    return save_profile(merged)


def analyze_uploaded_documents(base_url: str, model: str, api_key: str = "ollama") -> dict[str, Any]:
    """Read all uploaded documents and use two compact passes to build profile.json."""
    manifest = refresh_extractions()
    if not manifest:
        raise ValueError("No uploaded documents found. Upload your CV, transcript, or notes first.")

    uploads_dir = get_data_dir() / "uploads"
    bundle_parts: list[str] = []
    for m in manifest:
        p = Path(m.get("path", ""))
        cache = uploads_dir / f"{p.name}.extracted.txt"
        txt = cache.read_text(encoding="utf-8", errors="replace") if cache.is_file() else (extract_text_from_file(p) if p.is_file() else "")
        limit = 5500 if m.get("role") == "cv" else 1600
        bundle_parts.append(f"=== {m['filename']} (role={m['role']}) ===\n{txt[:limit]}\n")

    combined = "\n".join(bundle_parts)[:7500]
    existing = load_profile()
    # First parse the uploaded CV losslessly so ZERO projects, internships, skills, or achievements are ever lost!
    cv_doc = next((m for m in manifest if m.get("role") == "cv"), None)
    lossless_cv = parse_cv_sections_lossless(str(cv_doc.get("extracted_text") or "")) if cv_doc else {}

    p1_prompt = (
        "Extract truthful candidate info ONLY from these documents. Never invent facts.\n"
        'Return JSON matching: {"full_name":"","email":"","phone":"","location":"","timezone":"","years_of_experience":2,"work_authorization":"","availability":"","headline":"","summary":"<=2 plain sentences","github":"","linkedin":"","portfolio":"","skills":["..."],"education":["..."],"languages":["..."],"document_guidance":"how to use CV + transcript"}\n\n'
        f"DOCUMENTS:\n{combined}"
    )
    basic, _ = chat_json(
        base_url=base_url,
        model=model,
        messages=[
            {"role": "system", "content": "Output valid JSON only with the exact requested keys."},
            {"role": "user", "content": p1_prompt},
        ],
        api_key=api_key,
        temperature=0.1,
        json_schema=BASIC_PROFILE_SCHEMA,
        max_tokens=500,
        num_ctx=4096,
    )

    p2_prompt = (
        "Extract top 4-5 real projects or experience items from these documents (<=2 short bullets each, never invent anything).\n"
        'Return JSON matching: {"projects_and_experience":[{"id":"short_id","title":"Title (Dates)","stack":"Tech stack","bullets":["fact 1","fact 2"]}]}\n\n'
        f"DOCUMENTS:\n{combined}"
    )
    proj, _ = chat_json(
        base_url=base_url,
        model=model,
        messages=[
            {"role": "system", "content": "Output valid JSON only with the exact requested keys."},
            {"role": "user", "content": p2_prompt},
        ],
        api_key=api_key,
        temperature=0.1,
        json_schema=PROJECTS_SCHEMA,
        max_tokens=600,
        num_ctx=4096,
    )

    merged_skills = (basic.get("skills") or existing.get("skills") or [])[:16]
    crit = dict(existing.get("criteria") or default_criteria())
    if not existing.get("full_name") and merged_skills:
        crit["must_match_any"] = sorted({s.lower() for s in merged_skills} | {"software engineer", "full-stack", "backend"})
    loc_val = str(basic.get("location") or existing.get("location") or "").strip()
    if loc_val:
        country_tok = loc_val.split(",")[-1].strip().lower()
        locs = list(crit.get("allowed_locations") or [])
        if country_tok and country_tok not in [x.lower() for x in locs]:
            locs.append(country_tok)
        crit["allowed_locations"] = locs

    merged = {
        **existing,
        "full_name": basic.get("full_name") or existing.get("full_name", ""),
        "email": basic.get("email") or existing.get("email", ""),
        "phone": basic.get("phone") or existing.get("phone", ""),
        "location": basic.get("location") or existing.get("location", ""),
        "timezone": basic.get("timezone") or existing.get("timezone", "UTC"),
        "years_of_experience": basic.get("years_of_experience") or existing.get("years_of_experience", 2),
        "work_authorization": basic.get("work_authorization") or existing.get("work_authorization", ""),
        "availability": basic.get("availability") or existing.get("availability", "Immediately / flexible"),
        "headline": basic.get("headline") or existing.get("headline", "Software Engineer"),
        "summary": basic.get("summary") or existing.get("summary", ""),
        "links": {
            "github": basic.get("github") or (existing.get("links") or {}).get("github", ""),
            "linkedin": basic.get("linkedin") or (existing.get("links") or {}).get("linkedin", ""),
            "portfolio": basic.get("portfolio") or (existing.get("links") or {}).get("portfolio", ""),
        },
        "skills": merged_skills,
        "education": (basic.get("education") or existing.get("education") or [])[:5],
        "languages": (basic.get("languages") or existing.get("languages") or [])[:5],
        "document_guidance": basic.get("document_guidance") or existing.get("document_guidance", ""),
        "projects_and_experience": (proj.get("projects_and_experience") or existing.get("projects_and_experience") or [])[:8],
        "criteria": crit,
    }
    # Preserve 100% of parsed original CV sections, bullets, experience, skill groups & achievements
    if lossless_cv:
        for k, v in lossless_cv.items():
            if v:
                if k == "links" and isinstance(v, dict):
                    merged["links"] = {**merged["links"], **v}
                else:
                    merged[k] = v
    gh_projs = list(existing.get("github_projects") or [])
    if gh_projs:
        merged["github_projects"] = gh_projs
        cur_pe = list(merged.get("projects_and_experience") or [])
        seen_ids = {str(p.get("id") or "") for p in cur_pe}
        merged["projects_and_experience"] = (cur_pe + [g for g in gh_projs if str(g.get("id") or "") not in seen_ids])[:14]
    return save_profile(merged)


def compact_profile_brief(profile: dict[str, Any]) -> str:
    links = profile.get("links") or {}
    projs = [f"{p.get('title','')[:45]} ({p.get('stack','')[:35]})" for p in (profile.get("projects_and_experience") or [])[:4]]
    return (
        f"Name: {profile.get('full_name','')} | Email: {profile.get('email','')} | Phone: {profile.get('phone','')}\n"
        f"Location: {profile.get('location','')} ({profile.get('timezone','UTC')}) | Auth: {profile.get('work_authorization','')}\n"
        f"Links: GitHub={links.get('github','')} | LinkedIn={links.get('linkedin','')} | Web={links.get('portfolio','')}\n"
        f"Skills: {', '.join((profile.get('skills') or [])[:15])}\n"
        f"Top Projects: {' ; '.join(projs)}\n"
        f"Summary: {(profile.get('summary') or '')[:260]}"
    )


def format_profile_for_prompt(profile: dict[str, Any], manifest: list[dict[str, Any]]) -> str:
    links = profile.get("links") or {}
    lines = [
        f"- Full Name: {profile.get('full_name') or '(not set)'}",
        f"- Email: {profile.get('email') or '(not set)'}",
        f"- Phone: {profile.get('phone') or '(not set)'}",
        f"- Location: {profile.get('location') or '(not set)'} (Timezone: {profile.get('timezone') or 'UTC'})",
        f"- Work Auth: {profile.get('work_authorization') or 'Authorized where based; seeking remote'}",
        f"- Availability: {profile.get('availability') or 'Immediately / flexible'}",
        f"- Links: GitHub={links.get('github', '')} | LinkedIn={links.get('linkedin', '')} | Portfolio={links.get('portfolio', '')}",
        f"- Skills: {', '.join(profile.get('skills') or [])}",
        f"- Education: {'; '.join(profile.get('education') or [])}",
        f"- Languages: {', '.join(profile.get('languages') or [])}",
        f"- Summary: {profile.get('summary') or ''}",
        "- Verified Projects/Experience:",
    ]
    for item in (profile.get("projects_and_experience") or [])[:6]:
        lines.append(f"  * [{item.get('id', 'proj')}] {item.get('title', '')} ({item.get('stack', '')})")
        for b in (item.get("bullets") or [])[:3]:
            lines.append(f"      - {b}")
    gh_items = [g for g in (profile.get("github_projects") or []) if g.get("id") not in {p.get("id") for p in (profile.get("projects_and_experience") or [])[:6]}]
    if gh_items:
        lines.append("- Connected GitHub Portfolio Repos:")
        for g in gh_items[:4]:
            lines.append(f"  * {g.get('title', '')} ({g.get('stack', '')}): {' '.join((g.get('bullets') or [])[:2])}")
    lines.append("- Uploaded Files:")
    for m in manifest:
        lines.append(f"  * role={m['role']} | file={m['filename']} ({m.get('description', '')})")
    return "\n".join(lines)


def load_leads() -> list[dict[str, Any]]:
    lp = _leads_path()
    if lp.is_file():
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def save_leads(leads: list[dict[str, Any]]) -> None:
    _leads_path().write_text(json.dumps(leads[:120], indent=2, ensure_ascii=False), encoding="utf-8")


def upsert_lead(lead: dict[str, Any]) -> dict[str, Any]:
    leads = load_leads()
    key = (lead.get("url") or lead.get("email") or lead.get("company", "")).strip().lower()
    entry = {
        "id": lead.get("id") or uuid.uuid4().hex[:8],
        "company": lead.get("company", "").strip(),
        "role": lead.get("role", "").strip(),
        "source": lead.get("source", "").strip(),
        "url": lead.get("url", "").strip(),
        "apply_url": lead.get("apply_url", "").strip(),
        "email": lead.get("email", "").strip().lower(),
        "fit_score": int(lead.get("fit_score", 0)),
        "reason": lead.get("reason", "").strip(),
        "status": lead.get("status", "found"),  # found | drafted | ready_to_submit | submitted | skipped
        "found_at": lead.get("found_at") or datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    leads = [x for x in leads if ((x.get("url") or x.get("email") or x.get("company", "")).strip().lower() != key)]
    leads.insert(0, entry)
    save_leads(leads)
    return entry
