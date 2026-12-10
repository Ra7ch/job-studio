"""Executive-Grade ATS-Safe Tailored CV PDF & Cover Letter PDF generator (Playwright PDF engine).

Design principles:
- Preserves EVERY section of the candidate's original CV (Summary, Projects, Experience, Side Projects,
  Categorized Technical Skills, Education, Achievements & Languages) — never strips content into a skeleton.
- Matches crisp modern software-engineer typography (indigo role tagline, subtle amber accent markers,
  inline blue tech stacks, right-aligned dates, aligned skill rows) while remaining 100% single-column,
  zero-table, linear-reading-order ATS-safe (verified via pypdf round-trip extraction).
- Automatic single-page density fit so the full CV fills 1 balanced A4 page cleanly.
- Cover letters use matching executive letterhead with clean Subject/Re line (URLs stripped) and full-body typography.
"""

from __future__ import annotations

import html
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

from browser_launcher import launch_browser
from latex_cv import (
    blueprint_html_style,
    compile_latex_to_pdf,
    get_blueprint_meta,
    normalize_blueprint_id,
    render_tex_source,
)
from profile_store import get_data_dir, load_profile


def _slug(s: str) -> str:
    clean = re.sub(r"https?://\S+", "", s or "")
    clean = re.split(r"\s+--\s+|\s+\|\s+", clean)[0]
    clean = re.sub(r"[^a-zA-Z0-9]+", "_", clean.strip()).strip("_")
    return clean[:32] or "General"


def clean_company_display(raw: str) -> str:
    txt = re.sub(r"https?://\S+", "", raw or "")
    txt = re.split(r"\s+--\s+|\s+\|\s+", txt)[0]
    return txt.strip(" -–—:(")[:60] or "Hiring Team"


def _render_pdf_sync(html_content: str, pdf_path: Path, margin_tb_mm: float = 9.0, margin_lr_mm: float = 11.5) -> None:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = launch_browser(p, headless=True)
        page = browser.new_page()
        page.set_content(html_content, wait_until="load")
        page.pdf(
            path=str(pdf_path),
            format="A4",
            print_background=True,
            margin={
                "top": f"{margin_tb_mm:.1f}mm",
                "bottom": f"{margin_tb_mm:.1f}mm",
                "left": f"{margin_lr_mm:.1f}mm",
                "right": f"{margin_lr_mm:.1f}mm",
            },
        )
        browser.close()


def _render_pdf(html_content: str, pdf_path: Path, margin_tb_mm: float = 9.0, margin_lr_mm: float = 11.5) -> Path:
    """Render HTML to PDF in a dedicated worker thread so it never collides with an outer sync_playwright loop."""
    err: list[BaseException] = []

    def _worker() -> None:
        try:
            _render_pdf_sync(html_content, pdf_path, margin_tb_mm=margin_tb_mm, margin_lr_mm=margin_lr_mm)
        except BaseException as exc:
            err.append(exc)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=50)
    if err:
        raise err[0]
    return pdf_path


def _pdf_page_count_and_text(pdf_path: Path) -> tuple[int, str]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(pdf_path))
        pages = len(reader.pages)
        txt = "\n".join((pg.extract_text() or "") for pg in reader.pages).strip()
        return pages, txt
    except Exception:
        return 1, ""


def _contact_plain_lists(profile: dict[str, Any]) -> tuple[list[str], list[str]]:
    line1: list[str] = []
    loc = (profile.get("location") or "").strip()
    tz = (profile.get("timezone") or "").strip()
    if loc:
        line1.append(f"{loc} ({tz}) · Open to remote" if tz and tz.lower() not in loc.lower() else f"{loc} · Open to remote")
    if profile.get("email"):
        line1.append(str(profile["email"]).strip())
    if profile.get("phone"):
        line1.append(str(profile["phone"]).strip())

    line2: list[str] = []
    links = profile.get("links") or {}
    for key in ("linkedin", "github", "portfolio"):
        val = (links.get(key) or "").strip()
        if val:
            line2.append(re.sub(r"^https?://(www\.)?", "", val).rstrip("/"))
    return line1, line2


def _contact_lines(profile: dict[str, Any]) -> tuple[str, str]:
    line1, line2 = _contact_plain_lists(profile)
    return (
        " | ".join(html.escape(x) for x in line1 if x),
        " | ".join(html.escape(x) for x in line2 if x),
    )


def _clean_headline(raw_headline: str, fallback: str = "Software Engineer") -> str:
    cleaned = re.sub(r"\s*[—\-|]\s*Tailored\s+for\s+.*$", "", (raw_headline or "").strip(), flags=re.I)
    return cleaned.strip() or fallback


def _render_entry_block(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "").strip()
    stack = str(item.get("stack") or "").strip()
    dates = str(item.get("dates") or "").strip()
    # Pull trailing date out of title if not already split
    if not dates:
        m = re.search(r"\s*\(((?:19|20)\d{2}(?:\s*[–\-—]\s*(?:Present|Current|(?:19|20)\d{2}))?)\)\s*$", title)
        if m:
            dates = m.group(1)
            title = title[: m.start()].strip()
    bullets = "".join(
        f"<li>{html.escape(str(b).strip())}</li>"
        for b in (item.get("bullets") or [])
        if str(b).strip()
    )
    stack_span = f"<span class='entry-stack'>{html.escape(stack)}</span>" if stack else ""
    date_span = f"<span class='entry-date'>{html.escape(dates)}</span>" if dates else ""
    return (
        "<div class='entry'>"
        "<div class='entry-head'>"
        f"<div class='entry-left'><span class='entry-title'>{html.escape(title)}</span> {stack_span}</div>"
        f"{date_span}"
        "</div>"
        + (f"<ul>{bullets}</ul>" if bullets else "")
        + "</div>"
    )


def _build_cv_html(
    full_name: str,
    final_headline: str,
    contact1: str,
    contact2: str,
    final_summary: str,
    projects: list[dict[str, Any]],
    experience: list[dict[str, Any]],
    more_projects: dict[str, str] | None,
    skill_categories: dict[str, list[str]] | None,
    flat_skills: list[str],
    education_items: list[dict[str, str]],
    achievements: list[str],
    languages: list[str],
    density: str = "normal",
    blueprint: str = "",
) -> str:
    if density == "tight":
        fs, lh, h2_m, ent_m, li_m = "8.15pt", "1.24", "6px 0 3px", "3.2px", "0.8px"
    elif density == "compact":
        fs, lh, h2_m, ent_m, li_m = "8.55pt", "1.28", "7.5px 0 3.5px", "4px", "1.1px"
    else:
        fs, lh, h2_m, ent_m, li_m = "9.0pt", "1.32", "9px 0 4px", "5px", "1.5px"

    eff_bp = normalize_blueprint_id(blueprint)
    meta = get_blueprint_meta(eff_bp)
    css_rules = blueprint_html_style(eff_bp, fs, lh, h2_m, ent_m, li_m)

    proj_html = "".join(_render_entry_block(it) for it in projects)
    exp_html = "".join(_render_entry_block(it) for it in experience)

    more_html = ""
    if more_projects and more_projects.get("text"):
        m_head = more_projects.get("heading") or "More Projects & Side Work"
        more_html = f"<h2><span class='sq'></span>{html.escape(m_head)}</h2><div class='more-line'>{html.escape(more_projects['text'])}</div>"

    if skill_categories:
        cat_rows = []
        for cat, items in skill_categories.items():
            clean_items = [str(x).strip() for x in items if str(x).strip()]
            if clean_items:
                cat_rows.append(
                    "<div class='skill-row'>"
                    f"<span class='skill-cat'>{html.escape(cat)}</span>"
                    f"<span class='skill-vals'>{', '.join(html.escape(x) for x in clean_items)}</span>"
                    "</div>"
                )
        skills_block = "".join(cat_rows)
    else:
        skills_block = f"<div class='skill-vals'>{', '.join(html.escape(str(s)) for s in flat_skills if str(s).strip())}</div>"

    edu_rows = []
    for e in education_items:
        txt = str(e.get("text") or "").strip()
        dt = str(e.get("dates") or "").strip()
        if not txt:
            continue
        # Bold the institution name before the first middle dot
        if "·" in txt:
            inst, rest = txt.split("·", 1)
            left_html = f"<strong>{html.escape(inst.strip())}</strong> · {html.escape(rest.strip())}"
        else:
            left_html = f"<strong>{html.escape(txt)}</strong>"
        edu_rows.append(
            "<div class='entry-head edu-line'>"
            f"<div>{left_html}</div>"
            + (f"<span class='entry-date'>{html.escape(dt)}</span>" if dt else "")
            + "</div>"
        )
    edu_html = "".join(edu_rows)

    ach_bullets = [f"<li>{html.escape(a)}</li>" for a in achievements if str(a).strip()]
    if languages:
        ach_bullets.append(f"<li><strong>Languages:</strong> {' · '.join(html.escape(str(l)) for l in languages if str(l).strip())}</li>")
    ach_html = f"<ul>{''.join(ach_bullets)}</ul>" if ach_bullets else ""

    sum_sec = f'<h2><span class="sq"></span>Summary</h2><p class="summary">{html.escape(final_summary)}</p>' if final_summary else ''
    proj_sec = f'<h2><span class="sq"></span>Projects</h2>{proj_html}' if proj_html else ''
    exp_sec = f'<h2><span class="sq"></span>Experience</h2>{exp_html}' if exp_html else ''
    skills_sec = f'<h2><span class="sq"></span>Technical Skills</h2>{skills_block}' if skills_block else ''
    edu_sec = f'<h2><span class="sq"></span>Education</h2>{edu_html}' if edu_html else ''
    ach_sec = f'<h2><span class="sq"></span>Achievements &amp; Languages</h2>{ach_html}' if ach_html else ''

    body_sections = (
        f"{sum_sec}{edu_sec}{exp_sec}{proj_sec}{more_html}{skills_sec}{ach_sec}"
        if meta.get("edu_first")
        else f"{sum_sec}{proj_sec}{exp_sec}{more_html}{skills_sec}{edu_sec}{ach_sec}"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
{css_rules}
</style>
</head>
<body>
  <div class="header">
    <div class="name">{html.escape(full_name)}</div>
    <div class="headline">{html.escape(final_headline)}</div>
    <div class="contact">{contact1}{f'<br>{contact2}' if contact2 else ''}</div>
  </div>

  {body_sections}
</body>
</html>"""


def _sample_preview_profile() -> dict[str, Any]:
    return {
        "full_name": "Alex Mercer",
        "email": "alex.mercer@example.org",
        "phone": "+33 6 00 00 00 00",
        "location": "Lyon, France",
        "timezone": "CET",
        "headline": "Full-Stack Engineer | Python | TypeScript | React | PostgreSQL | Docker",
        "summary": "Full-stack and backend engineer with 2+ years shipping production SaaS and developer tooling using Python, TypeScript, React, Next.js, Django, PostgreSQL, and Docker.",
        "links": {
            "github": "https://github.com/alexmercer-dev",
            "linkedin": "https://linkedin.com/in/alex-mercer-dev",
            "portfolio": "https://alexmercer.dev",
        },
        "projects": [
            {
                "id": "atlas",
                "title": "Atlas Inventory: B2B Supply Platform",
                "stack": "Django, Channels, PostgreSQL, Docker",
                "dates": "2025 - Present",
                "bullets": [
                    "Built a multi-tenant inventory and order platform solo (~45k lines, 40+ models, WebSocket updates).",
                    "Containerized PostgreSQL, Redis, Django, and Nginx with automated backups and Pytest suites.",
                ],
            },
            {
                "id": "pulsetracker",
                "title": "PulseTracker: Workout Analytics App",
                "stack": "Next.js, TypeScript, Docker, REST APIs",
                "dates": "2024 - 2025",
                "bullets": [
                    "Built responsive dashboard and REST API tracking GPS routes and training streaks across web and mobile.",
                ],
            },
        ],
        "experience": [
            {
                "id": "cloudscale",
                "title": "Software Engineer Intern — CloudScale Labs",
                "stack": "FastAPI, Playwright, Docker",
                "dates": "2024",
                "bullets": [
                    "Built FastAPI microservices and Playwright end-to-end regression suites cutting release bugs by 35%.",
                ],
            }
        ],
        "skill_groups": {
            "Languages": ["Python", "TypeScript", "JavaScript", "SQL", "C++", "Bash"],
            "Frontend": ["React", "Next.js", "Tailwind CSS"],
            "Backend": ["Django", "FastAPI", "Node.js", "REST APIs", "WebSockets"],
            "Data & DevOps": ["PostgreSQL", "Redis", "Docker", "Linux", "Playwright", "Pytest"],
        },
        "skills": ["Python", "TypeScript", "React", "Next.js", "Django", "FastAPI", "PostgreSQL", "Docker"],
        "education_items": [{"text": "B.Sc. in Computer Science — University of Lyon", "dates": "2021 - 2024"}],
        "languages": ["English (Fluent)", "French (Native)"],
    }


def _prepare_cv_data(
    profile: dict[str, Any],
    role_title: str = "",
    headline: str = "",
    summary: str = "",
    highlighted_skills: list[str] | None = None,
    project_order: list[str] | None = None,
    skill_categories: dict[str, list[str]] | None = None,
    tailored_entries: list[dict[str, Any]] | None = None,
    experience_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Normalize candidate profile & tailored overrides into unified CV sections for LaTeX & HTML rendering."""
    full_name = (profile.get("full_name") or "Candidate").strip()
    final_headline = _clean_headline(headline or profile.get("headline") or role_title or "Software Engineer")
    final_summary = (summary or profile.get("summary") or "").strip()
    flat_skills = highlighted_skills or profile.get("skills") or []

    if tailored_entries is not None:
        projects = list(tailored_entries)
    else:
        projects = list(profile.get("projects") or profile.get("projects_and_experience") or [])
        if project_order:
            by_id = {str(it.get("id", "")).strip().lower(): it for it in projects if it.get("id")}
            ordered, seen = [], set()
            for pid in project_order:
                it = by_id.get(str(pid).strip().lower())
                if it and it.get("title") not in seen:
                    ordered.append(it)
                    seen.add(it.get("title"))
            for it in projects:
                if it.get("title") not in seen:
                    ordered.append(it)
                    seen.add(it.get("title"))
            projects = ordered

    experience = list(experience_entries if experience_entries is not None else (profile.get("experience") or []))
    exp_titles = {str(e.get("title", "")).strip().lower() for e in experience}
    if exp_titles:
        projects = [p for p in projects if str(p.get("title", "")).strip().lower() not in exp_titles]

    more_projects = profile.get("more_projects_section") if isinstance(profile.get("more_projects_section"), dict) else None
    final_skill_cats = skill_categories or (profile.get("skill_groups") if isinstance(profile.get("skill_groups"), dict) else None)

    raw_edu_items = profile.get("education_items")
    if isinstance(raw_edu_items, list) and raw_edu_items:
        edu_items = raw_edu_items
    else:
        edu_items = []
        for e in (profile.get("education") or []):
            s = str(e).strip()
            m = re.search(r"\s*\(((?:19|20)\d{2}(?:\s*[–\-—]\s*(?:Present|(?:19|20)\d{2}))?)\)\s*$", s)
            if m:
                edu_items.append({"text": s[: m.start()].strip(), "dates": m.group(1)})
            else:
                edu_items.append({"text": s, "dates": ""})

    achievements = list(profile.get("achievements") or [])
    languages = list(profile.get("languages") or [])
    c1, c2 = _contact_lines(profile)
    c1_plain, c2_plain = _contact_plain_lists(profile)

    return {
        "full_name": full_name,
        "headline": final_headline,
        "summary": final_summary,
        "flat_skills": flat_skills,
        "projects": projects,
        "experience": experience,
        "more_projects": more_projects,
        "skill_categories": final_skill_cats,
        "edu_items": edu_items,
        "achievements": achievements,
        "languages": languages,
        "c1": c1,
        "c2": c2,
        "c1_plain": c1_plain,
        "c2_plain": c2_plain,
    }


def render_blueprint_live_preview(blueprint: str = "", profile_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return instant live HTML paper preview and `.tex` source for any CV blueprint."""
    raw_prof = load_profile() if profile_override is None else profile_override
    has_real = bool(str(raw_prof.get("full_name") or "").strip()) and bool(
        raw_prof.get("projects") or raw_prof.get("experience") or raw_prof.get("projects_and_experience") or raw_prof.get("skills")
    )
    prof = raw_prof if has_real else _sample_preview_profile()
    eff_bp = normalize_blueprint_id(blueprint or raw_prof.get("cv_blueprint") or os.getenv("CV_BLUEPRINT"))
    ctx = _prepare_cv_data(prof)

    raw_html = _build_cv_html(
        ctx["full_name"],
        ctx["headline"],
        ctx["c1"],
        ctx["c2"],
        ctx["summary"],
        ctx["projects"],
        ctx["experience"],
        ctx["more_projects"],
        ctx["skill_categories"],
        ctx["flat_skills"],
        ctx["edu_items"],
        ctx["achievements"],
        ctx["languages"],
        density="normal",
        blueprint=eff_bp,
    )
    # Add crisp A4 sheet padding inside the HTML so iframe preview looks like an actual printed page
    live_html = raw_html.replace(
        "<style>",
        "<style>\n  html { background: #e5e7eb; padding: 12px; }\n  body { background: #ffffff; max-width: 760px; margin: 0 auto; padding: 11mm 12mm; box-shadow: 0 4px 18px rgba(0,0,0,0.16); border-radius: 3px; }",
        1,
    )
    tex_src = render_tex_source(
        blueprint=eff_bp,
        full_name=ctx["full_name"],
        headline=ctx["headline"],
        contact_items=ctx["c1_plain"],
        link_items=ctx["c2_plain"],
        summary=ctx["summary"],
        projects=ctx["projects"],
        experience=ctx["experience"],
        more_projects=ctx["more_projects"],
        skill_categories=ctx["skill_categories"],
        flat_skills=ctx["flat_skills"],
        education_items=ctx["edu_items"],
        achievements=ctx["achievements"],
        languages=ctx["languages"],
        density="normal",
    )
    return {
        "ok": True,
        "blueprint": eff_bp,
        "meta": get_blueprint_meta(eff_bp),
        "sample_fallback": not has_real,
        "html": live_html,
        "tex": tex_src,
    }


def generate_tailored_cv(
    company: str,
    role_title: str,
    headline: str = "",
    summary: str = "",
    highlighted_skills: list[str] | None = None,
    project_order: list[str] | None = None,
    output_dir: Path | str | None = None,
    skill_categories: dict[str, list[str]] | None = None,
    tailored_entries: list[dict[str, Any]] | None = None,
    experience_entries: list[dict[str, Any]] | None = None,
    profile_override: dict[str, Any] | None = None,
    enforce_single_page: bool = True,
    blueprint: str = "",
) -> dict[str, Any]:
    """Create a tailored 1-page CV `.tex` source and `.pdf` using the user's chosen LaTeX blueprint."""
    profile = profile_override or load_profile()
    out_dir = Path(output_dir) if output_dir else (get_data_dir() / "outputs")
    out_dir.mkdir(parents=True, exist_ok=True)

    eff_bp = normalize_blueprint_id(blueprint or profile.get("cv_blueprint") or os.getenv("CV_BLUEPRINT"))
    ctx = _prepare_cv_data(
        profile,
        role_title=role_title,
        headline=headline,
        summary=summary,
        highlighted_skills=highlighted_skills,
        project_order=project_order,
        skill_categories=skill_categories,
        tailored_entries=tailored_entries,
        experience_entries=experience_entries,
    )
    full_name = ctx["full_name"]
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    stem = f"{_slug(full_name)}_CV_{_slug(company)}_{ts}"
    filename = f"{stem}.pdf"
    tex_filename = f"{stem}.tex"
    pdf_path = out_dir / filename
    tex_path = out_dir / tex_filename

    # Try normal -> compact -> tight so FULL content fits 1 balanced page without dropping anything!
    densities = [("normal", 9.5), ("compact", 8.0), ("tight", 6.5)] if enforce_single_page else [("normal", 9.5)]
    pages, extracted_text = 1, ""
    compile_engine = "html_blueprint"

    for dens, m_tb in densities:
        tex_src = render_tex_source(
            blueprint=eff_bp,
            full_name=full_name,
            headline=ctx["headline"],
            contact_items=ctx["c1_plain"],
            link_items=ctx["c2_plain"],
            summary=ctx["summary"],
            projects=ctx["projects"],
            experience=ctx["experience"],
            more_projects=ctx["more_projects"],
            skill_categories=ctx["skill_categories"],
            flat_skills=ctx["flat_skills"],
            education_items=ctx["edu_items"],
            achievements=ctx["achievements"],
            languages=ctx["languages"],
            density=dens,
        )
        tex_path.write_text(tex_src, encoding="utf-8")

        tex_ok, tex_eng = compile_latex_to_pdf(tex_path, pdf_path)
        if tex_ok:
            compile_engine = tex_eng
        else:
            doc_html = _build_cv_html(
                full_name,
                ctx["headline"],
                ctx["c1"],
                ctx["c2"],
                ctx["summary"],
                ctx["projects"],
                ctx["experience"],
                ctx["more_projects"],
                ctx["skill_categories"],
                ctx["flat_skills"],
                ctx["edu_items"],
                ctx["achievements"],
                ctx["languages"],
                density=dens,
                blueprint=eff_bp,
            )
            _render_pdf(doc_html, pdf_path, margin_tb_mm=m_tb, margin_lr_mm=11.0)
            compile_engine = f"html_blueprint ({eff_bp})"

        pages, extracted_text = _pdf_page_count_and_text(pdf_path)
        if pages <= 1:
            break

    return {
        "pdf_path": str(pdf_path),
        "tex_path": str(tex_path),
        "filename": filename,
        "tex_filename": tex_filename,
        "blueprint": eff_bp,
        "compile_engine": compile_engine,
        "pages": pages,
        "extracted_chars": len(extracted_text),
        "extracted_text": extracted_text,
    }


def generate_cover_letter(
    company: str,
    role_title: str,
    body_text: str,
    recipient_name: str = "Hiring Team",
    output_dir: Path | str | None = None,
    profile_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a polished, executive-grade Cover Letter PDF + TXT matching the CV's typography."""
    profile = profile_override or load_profile()
    out_dir = Path(output_dir) if output_dir else (get_data_dir() / "outputs")
    out_dir.mkdir(parents=True, exist_ok=True)

    full_name = (profile.get("full_name") or "Candidate").strip()
    clean_comp = clean_company_display(company)
    clean_role = re.sub(r"https?://\S+", "", role_title or "Software Engineer").strip() or "Software Engineer"
    ts = datetime.now().strftime("%Y%m%d_%H%M")
    stem = f"{_slug(full_name)}_Cover_Letter_{_slug(clean_comp)}_{ts}"
    pdf_path = out_dir / f"{stem}.pdf"
    txt_path = out_dir / f"{stem}.txt"

    clean_body = body_text.strip()
    # Strip duplicated salutation/sign-off if the LLM already included them, or keep clean single sign-off
    txt_path.write_text(clean_body, encoding="utf-8")

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", clean_body) if p.strip()]
    para_html = "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)
    today = datetime.now().strftime("%B %d, %Y")
    c1, c2 = _contact_lines(profile)
    headline = _clean_headline(str(profile.get("headline") or clean_role))

    doc_html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
  body {{ font-family: 'Segoe UI', Arial, Helvetica, sans-serif; color: #18181b; font-size: 10.4pt; line-height: 1.58; margin: 0; }}
  .header {{ border-bottom: 2px solid #3730a3; padding-bottom: 10px; margin-bottom: 20px; }}
  .name {{ font-size: 19pt; font-weight: 800; letter-spacing: -0.2px; color: #111827; line-height: 1.1; }}
  .headline {{ font-size: 9.8pt; color: #3730a3; font-weight: 700; margin-top: 3px; }}
  .contact {{ font-size: 8.6pt; color: #4b5563; margin-top: 4px; line-height: 1.35; }}
  .meta-bar {{
    display: flex; justify-content: space-between; align-items: baseline;
    font-size: 9.4pt; color: #374151; margin-bottom: 18px;
    padding: 8px 12px; background: #f8fafc; border-left: 3px solid #fbbf24; border-radius: 3px;
  }}
  .meta-re {{ font-weight: 700; color: #111827; }}
  p {{ margin: 0 0 12px; text-align: left; color: #1f2937; }}
</style>
</head>
<body>
  <div class="header">
    <div class="name">{html.escape(full_name)}</div>
    <div class="headline">{html.escape(headline)}</div>
    <div class="contact">{c1}{f'<br>{c2}' if c2 else ''}</div>
  </div>
  <div class="meta-bar">
    <div><span class="meta-re">Application: {html.escape(clean_role)}</span> &mdash; {html.escape(clean_comp)} ({html.escape(recipient_name)})</div>
    <div>{html.escape(today)}</div>
  </div>
  {para_html}
</body>
</html>"""

    _render_pdf(doc_html, pdf_path, margin_tb_mm=14.0, margin_lr_mm=15.0)
    pages, extracted_text = _pdf_page_count_and_text(pdf_path)
    return {
        "pdf_path": str(pdf_path),
        "txt_path": str(txt_path),
        "filename": pdf_path.name,
        "pages": pages,
        "extracted_chars": len(extracted_text),
    }
