"""LaTeX CV Blueprint Engine & Compiler Wrapper.

Provides 5 ready-to-use classic LaTeX CV blueprints stored under `templates/latex_cv/`:
- `jakes_resume`: Jake's Resume (Minimal Tech 1-Page ATS)
- `sb2nov`: SB2Nov Clean Engineering (Shaded Section Headers)
- `moderncv_banking`: ModernCV Banking (Navy Accent Header)
- `engineering_ats`: Engineering Clean (Dense Sans-Serif ATS)
- `academic_clean`: Academic & Research Serif (Education-Forward)

Every CV run outputs BOTH an Overleaf-ready `.tex` source file and a 1-page `.pdf`.
If `tectonic`, `xelatex`, `pdflatex`, or `lualatex` is installed, `.tex` is compiled natively to PDF.
Otherwise, a faithful LaTeX-typographic Playwright PDF renderer builds the matching blueprint cleanly.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
TEMPLATES_DIR = ROOT / "templates" / "latex_cv"
DEFAULT_BLUEPRINT = "jakes_resume"

BLUEPRINTS: list[dict[str, Any]] = [
    {
        "id": "jakes_resume",
        "name": "Jake's Resume",
        "tag": "Minimal Tech · 1-Page ATS",
        "best_for": "Software & full-stack roles (classic single-column small-caps TeX)",
        "accent": "#111827",
        "header_align": "center",
        "font_style": "serif",
        "edu_first": False,
    },
    {
        "id": "sb2nov",
        "name": "SB2Nov Engineering",
        "tag": "Shaded Section Bars",
        "best_for": "Backend, systems, and startup roles (split header + bar headings)",
        "accent": "#334155",
        "header_align": "split",
        "font_style": "serif",
        "edu_first": False,
    },
    {
        "id": "moderncv_banking",
        "name": "ModernCV Banking",
        "tag": "Navy Accent Header",
        "best_for": "Senior, product, and European corporate roles (clean navy accents)",
        "accent": "#1e3a8a",
        "header_align": "center",
        "font_style": "serif",
        "edu_first": False,
    },
    {
        "id": "engineering_ats",
        "name": "Engineering Clean",
        "tag": "Dense Sans-Serif",
        "best_for": "High-skill keyword density with crisp indigo markers",
        "accent": "#3730a3",
        "header_align": "left",
        "font_style": "sans",
        "edu_first": False,
    },
    {
        "id": "academic_clean",
        "name": "Academic & Research",
        "tag": "Education-Forward Serif",
        "best_for": "New grads, internships, ML research, and university fellowships",
        "accent": "#1f2937",
        "header_align": "left",
        "font_style": "serif",
        "edu_first": True,
    },
]

_BY_ID = {b["id"]: b for b in BLUEPRINTS}


def normalize_blueprint_id(blueprint: str | None) -> str:
    bid = str(blueprint or "").strip().lower()
    return bid if bid in _BY_ID else DEFAULT_BLUEPRINT


def get_blueprint_meta(blueprint: str | None) -> dict[str, Any]:
    return dict(_BY_ID[normalize_blueprint_id(blueprint)])


def list_blueprints() -> list[dict[str, Any]]:
    return [dict(b) for b in BLUEPRINTS]


def find_latex_compiler() -> dict[str, Any]:
    """Locate an installed LaTeX compiler (`tectonic`, `xelatex`, `pdflatex`, `lualatex`)."""
    explicit = os.getenv("LATEX_COMPILER", "").strip()
    candidates = ([explicit] if explicit else []) + [
        "tectonic",
        "xelatex",
        "pdflatex",
        "lualatex",
        r"D:\tools\tectonic\tectonic.exe",
    ]
    home = Path.home()
    candidates.extend(
        [
            str(home / "scoop" / "shims" / "tectonic.exe"),
            str(home / ".local" / "bin" / "tectonic"),
            "/usr/local/bin/tectonic",
            "/usr/bin/pdflatex",
        ]
    )
    for cand in candidates:
        if not cand:
            continue
        p = Path(cand)
        resolved = str(p) if p.is_file() else shutil.which(cand)
        if resolved:
            name = Path(resolved).stem.lower()
            return {"installed": True, "name": name, "path": resolved}
    return {"installed": False, "name": "", "path": ""}


def tex_escape(text: Any) -> str:
    """Safely escape arbitrary resume/JD text for LaTeX without dropping readable characters."""
    s = str(text or "")
    s = (
        s.replace("\u2014", "---")
        .replace("\u2013", "--")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", "``")
        .replace("\u201d", "''")
        .replace("\u2022", "-")
        .replace("\u00b7", " | ")
        .replace("\u2026", "...")
        .replace("\xa0", " ")
    )
    # Remove control characters that break TeX
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", s)

    replacements = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    out: list[str] = []
    for ch in s:
        out.append(replacements.get(ch, ch))
    return "".join(out)


def _split_entry_title_dates(item: dict[str, Any]) -> tuple[str, str, str, list[str]]:
    title = str(item.get("title") or "").strip()
    stack = str(item.get("stack") or "").strip()
    dates = str(item.get("dates") or "").strip()
    if not dates:
        m = re.search(r"\s*\(((?:19|20)\d{2}(?:\s*[–\-—]\s*(?:Present|Current|(?:19|20)\d{2}))?)\)\s*$", title)
        if m:
            dates = m.group(1)
            title = title[: m.start()].strip()
    bullets = [str(b).strip() for b in (item.get("bullets") or []) if str(b).strip()]
    return title, stack, dates, bullets


def _render_entries_tex(entries: list[dict[str, Any]], density: str = "normal") -> str:
    if not entries:
        return ""
    item_sep = "-2pt" if density == "tight" else ("-1pt" if density == "compact" else "0pt")
    block_sep = "2pt" if density == "tight" else ("3pt" if density == "compact" else "4pt")
    parts: list[str] = []
    for it in entries:
        title, stack, dates, bullets = _split_entry_title_dates(it)
        if not title and not bullets:
            continue
        left = f"\\textbf{{{tex_escape(title)}}}"
        if stack:
            left += f" $|$ \\emph{{\\small {tex_escape(stack)}}}"
        right = f"\\small {tex_escape(dates)}" if dates else ""
        parts.append(
            "\\noindent\n"
            "\\begin{tabular*}{\\textwidth}{@{\\extracolsep{\\fill}} p{0.78\\textwidth} r}\n"
            f"  {left} & {right} \\\\\n"
            "\\end{tabular*}\n"
        )
        if bullets:
            b_lines = "\n".join(f"  \\item {tex_escape(b)}" for b in bullets)
            parts.append(
                f"\\begin{{itemize}}[leftmargin=0.18in, topsep=1pt, itemsep={item_sep}, parsep=0pt]\n"
                f"  \\small\n{b_lines}\n"
                "\\end{itemize}\n"
            )
        parts.append(f"\\vspace{{{block_sep}}}\n")
    return "".join(parts)


def render_tex_source(
    blueprint: str,
    full_name: str,
    headline: str,
    contact_items: list[str],
    link_items: list[str],
    summary: str,
    projects: list[dict[str, Any]],
    experience: list[dict[str, Any]],
    more_projects: dict[str, str] | None,
    skill_categories: dict[str, list[str]] | None,
    flat_skills: list[str],
    education_items: list[dict[str, str]],
    achievements: list[str],
    languages: list[str],
    density: str = "normal",
) -> str:
    """Populate one of the `.tex` templates under `templates/latex_cv/` with escaped CV sections."""
    bid = normalize_blueprint_id(blueprint)
    meta = _BY_ID[bid]
    tpl_path = TEMPLATES_DIR / f"{bid}.tex"
    tpl = tpl_path.read_text(encoding="utf-8")

    if density == "tight":
        margin_in, linespread = "0.42", "0.95"
    elif density == "compact":
        margin_in, linespread = "0.48", "0.99"
    else:
        margin_in, linespread = "0.55", "1.04"

    all_contact = [tex_escape(c) for c in (contact_items + link_items) if str(c).strip()]
    contact_line = " \\textbullet\\ ".join(all_contact)
    contact_right = " $|$ ".join(tex_escape(c) for c in contact_items if str(c).strip())
    links_right = " $|$ ".join(tex_escape(l) for l in link_items if str(l).strip())

    # Build individual LaTeX sections
    sec_summary = f"\\section{{Summary}}\n{{\\small {tex_escape(summary)}}}\n\\vspace{{2pt}}\n\n" if summary else ""

    sec_exp = ""
    if experience:
        sec_exp = "\\section{Experience}\n" + _render_entries_tex(experience, density=density) + "\n"

    sec_proj = ""
    if projects:
        sec_proj = "\\section{Projects}\n" + _render_entries_tex(projects, density=density) + "\n"

    sec_more = ""
    if more_projects and more_projects.get("text"):
        mh = tex_escape(more_projects.get("heading") or "More Projects")
        sec_more = f"\\section{{{mh}}}\n{{\\small {tex_escape(more_projects['text'])}}}\n\\vspace{{2pt}}\n\n"

    sec_skills = ""
    if skill_categories:
        rows = []
        for cat, items in skill_categories.items():
            clean = [tex_escape(x) for x in items if str(x).strip()]
            if clean:
                rows.append(f"  \\textbf{{{tex_escape(cat)}:}} {', '.join(clean)} \\\\")
        if rows:
            sec_skills = "\\section{Technical Skills}\n{\\small\n\\noindent\n" + "\n".join(rows) + "\n}\n\\vspace{2pt}\n\n"
    elif flat_skills:
        clean = [tex_escape(s) for s in flat_skills if str(s).strip()]
        if clean:
            sec_skills = f"\\section{{Technical Skills}}\n{{\\small {', '.join(clean)}}}\n\\vspace{{2pt}}\n\n"

    sec_edu = ""
    if education_items:
        edu_rows = []
        for e in education_items:
            txt = str(e.get("text") or "").strip()
            dt = str(e.get("dates") or "").strip()
            if not txt:
                continue
            edu_rows.append(
                "\\noindent\n"
                "\\begin{tabular*}{\\textwidth}{@{\\extracolsep{\\fill}} l r}\n"
                f"  \\small \\textbf{{{tex_escape(txt)}}} & \\small {tex_escape(dt)} \\\\\n"
                "\\end{tabular*}\n"
            )
        if edu_rows:
            sec_edu = "\\section{Education}\n" + "".join(edu_rows) + "\\vspace{2pt}\n\n"

    sec_ach = ""
    ach_lines = [tex_escape(a) for a in achievements if str(a).strip()]
    if languages:
        ach_lines.append("\\textbf{Languages:} " + " $|$ ".join(tex_escape(l) for l in languages if str(l).strip()))
    if ach_lines:
        items_tex = "\n".join(f"  \\item {line}" for line in ach_lines)
        sec_ach = (
            "\\section{Achievements \\& Languages}\n"
            "\\begin{itemize}[leftmargin=0.18in, topsep=1pt, itemsep=0pt, parsep=0pt]\n"
            f"  \\small\n{items_tex}\n"
            "\\end{itemize}\n"
        )

    if meta.get("edu_first"):
        sections = sec_summary + sec_edu + sec_exp + sec_proj + sec_more + sec_skills + sec_ach
    else:
        sections = sec_summary + sec_exp + sec_proj + sec_more + sec_skills + sec_edu + sec_ach

    return (
        tpl.replace("__MARGIN_IN__", margin_in)
        .replace("__LINESPREAD__", linespread)
        .replace("__NAME__", tex_escape(full_name))
        .replace("__HEADLINE__", tex_escape(headline))
        .replace("__CONTACT_LINE__", contact_line)
        .replace("__CONTACT_RIGHT__", contact_right)
        .replace("__LINKS_RIGHT__", links_right)
        .replace("__SECTIONS__", sections.strip())
    )


def compile_latex_to_pdf(tex_path: Path, pdf_path: Path, timeout: int = 45) -> tuple[bool, str]:
    """Compile a `.tex` file to PDF using an installed TeX compiler. Returns (ok, engine_or_reason)."""
    comp = find_latex_compiler()
    if not comp["installed"]:
        return False, "No LaTeX compiler on PATH"

    exe = comp["path"]
    name = comp["name"]
    env = dict(os.environ)
    if Path("D:/").exists() and not env.get("XDG_CACHE_HOME"):
        cache_dir = Path("D:/hf-cache/xdg")
        cache_dir.mkdir(parents=True, exist_ok=True)
        env["XDG_CACHE_HOME"] = str(cache_dir)

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        tmp_tex = td_path / tex_path.name
        shutil.copy2(tex_path, tmp_tex)
        if "tectonic" in name:
            cmd = [exe, "-X", "compile", str(tmp_tex), "--outdir", str(td_path)]
        else:
            cmd = [exe, "-interaction=nonstopmode", "-halt-on-error", f"-output-directory={td_path}", str(tmp_tex)]
        try:
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
            out_pdf = td_path / (tmp_tex.stem + ".pdf")
            if proc.returncode == 0 and out_pdf.is_file() and out_pdf.stat().st_size > 500:
                shutil.copy2(out_pdf, pdf_path)
                return True, f"latex ({name})"
            err_tail = (proc.stderr or proc.stdout or "").strip()[-240:]
            return False, f"{name} exited {proc.returncode}: {err_tail}"
        except Exception as exc:
            return False, f"{name} error: {exc}"


def blueprint_html_style(blueprint: str, fs: str, lh: str, h2_m: str, ent_m: str, li_m: str) -> str:
    """Return blueprint-specific CSS matching the chosen LaTeX blueprint when Playwright renders HTML->PDF."""
    bid = normalize_blueprint_id(blueprint)
    if bid == "jakes_resume":
        return f"""
  body {{ font-family: 'Georgia', 'Times New Roman', serif; color: #111111; font-size: {fs}; line-height: {lh}; margin: 0; }}
  .header {{ text-align: center; margin-bottom: 7px; padding-bottom: 4px; }}
  .name {{ font-size: 21pt; font-weight: 700; font-variant: small-caps; letter-spacing: 0.6px; color: #000; line-height: 1.08; }}
  .headline {{ font-size: 9.2pt; color: #27272a; font-weight: 600; margin-top: 2px; }}
  .contact {{ font-size: 8.2pt; color: #27272a; margin-top: 3px; line-height: 1.3; }}
  h2 {{
    font-size: 9.4pt; font-weight: 700; font-variant: small-caps; letter-spacing: 0.7px;
    color: #000; margin: {h2_m}; padding-bottom: 1.5px; border-bottom: 1px solid #111;
  }}
  .sq {{ display: none; }}
  .summary {{ margin: 0 0 3px; color: #111; }}
  .entry {{ margin-bottom: {ent_m}; }}
  .entry-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }}
  .entry-left {{ flex: 1; }}
  .entry-title {{ font-weight: 700; color: #000; }}
  .entry-stack {{ color: #27272a; font-size: 8.2pt; font-style: italic; margin-left: 6px; }}
  .entry-date {{ color: #111; font-size: 8.2pt; font-style: italic; white-space: nowrap; flex-shrink: 0; }}
  ul {{ margin: 1.5px 0 0 16px; padding: 0; }}
  li {{ margin-bottom: {li_m}; color: #111; }}
  .more-line {{ color: #111; font-size: 8.4pt; }}
  .skill-row {{ display: flex; gap: 10px; margin-bottom: 1.5px; }}
  .skill-cat {{ width: 84px; flex-shrink: 0; font-weight: 700; color: #000; }}
  .skill-vals {{ flex: 1; color: #111; }}
  .edu-line {{ margin-bottom: 1.8px; color: #111; }}
"""
    if bid == "sb2nov":
        return f"""
  body {{ font-family: 'Georgia', 'Liberation Serif', serif; color: #0f172a; font-size: {fs}; line-height: {lh}; margin: 0; }}
  .header {{ display: flex; flex-direction: column; margin-bottom: 7px; padding-bottom: 6px; border-bottom: 1.5px solid #334155; }}
  .name {{ font-size: 19pt; font-weight: 800; color: #0f172a; line-height: 1.08; }}
  .headline {{ font-size: 9.4pt; color: #334155; font-weight: 700; margin-top: 2px; }}
  .contact {{ font-size: 8.1pt; color: #475569; margin-top: 2.5px; line-height: 1.3; }}
  h2 {{
    font-size: 8.8pt; font-weight: 800; text-transform: uppercase; letter-spacing: 0.65px;
    color: #0f172a; background: #f1f5f9; padding: 2.5px 7px; border-left: 3px solid #334155;
    margin: {h2_m};
  }}
  .sq {{ display: none; }}
  .summary {{ margin: 0 0 3px; color: #1e293b; }}
  .entry {{ margin-bottom: {ent_m}; }}
  .entry-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }}
  .entry-left {{ flex: 1; }}
  .entry-title {{ font-weight: 700; color: #0f172a; }}
  .entry-stack {{ color: #334155; font-size: 8.1pt; font-style: italic; margin-left: 5px; }}
  .entry-date {{ color: #475569; font-size: 8pt; white-space: nowrap; flex-shrink: 0; }}
  ul {{ margin: 1.5px 0 0 15px; padding: 0; }}
  li {{ margin-bottom: {li_m}; color: #1e293b; }}
  .more-line {{ color: #1e293b; font-size: 8.4pt; }}
  .skill-row {{ display: flex; gap: 10px; margin-bottom: 1.5px; }}
  .skill-cat {{ width: 84px; flex-shrink: 0; font-weight: 700; color: #0f172a; }}
  .skill-vals {{ flex: 1; color: #1e293b; }}
  .edu-line {{ margin-bottom: 1.8px; color: #1e293b; }}
"""
    if bid == "moderncv_banking":
        return f"""
  body {{ font-family: 'Georgia', 'Times New Roman', serif; color: #18181b; font-size: {fs}; line-height: {lh}; margin: 0; }}
  .header {{ text-align: center; margin-bottom: 7px; padding-bottom: 6px; border-bottom: 1.8px solid #1e3a8a; }}
  .name {{ font-size: 20pt; font-weight: 700; color: #1e3a8a; letter-spacing: 0.2px; line-height: 1.08; }}
  .headline {{ font-size: 9.6pt; color: #111827; font-weight: 600; margin-top: 2px; }}
  .contact {{ font-size: 8.1pt; color: #4b5563; margin-top: 2.5px; line-height: 1.3; }}
  h2 {{
    font-size: 9.2pt; font-weight: 700; letter-spacing: 0.4px;
    color: #1e3a8a; margin: {h2_m}; padding-bottom: 2px; border-bottom: 1.2px solid #1e3a8a;
  }}
  .sq {{ display: none; }}
  .summary {{ margin: 0 0 3px; color: #1f2937; }}
  .entry {{ margin-bottom: {ent_m}; }}
  .entry-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }}
  .entry-left {{ flex: 1; }}
  .entry-title {{ font-weight: 700; color: #111827; }}
  .entry-stack {{ color: #1e40af; font-size: 8.1pt; font-weight: 500; margin-left: 5px; }}
  .entry-date {{ color: #1e3a8a; font-size: 8pt; font-weight: 600; white-space: nowrap; flex-shrink: 0; }}
  ul {{ margin: 1.5px 0 0 15px; padding: 0; }}
  li {{ margin-bottom: {li_m}; color: #1f2937; }}
  .more-line {{ color: #1f2937; font-size: 8.4pt; }}
  .skill-row {{ display: flex; gap: 10px; margin-bottom: 1.5px; }}
  .skill-cat {{ width: 84px; flex-shrink: 0; font-weight: 700; color: #1e3a8a; }}
  .skill-vals {{ flex: 1; color: #1f2937; }}
  .edu-line {{ margin-bottom: 1.8px; color: #1f2937; }}
"""
    if bid == "academic_clean":
        return f"""
  body {{ font-family: 'Georgia', 'Times New Roman', serif; color: #1f2937; font-size: {fs}; line-height: {lh}; margin: 0; }}
  .header {{ margin-bottom: 7px; padding-bottom: 5px; border-bottom: 1px solid #374151; }}
  .name {{ font-size: 20pt; font-weight: 700; color: #111827; line-height: 1.1; }}
  .headline {{ font-size: 9.6pt; color: #374151; font-style: italic; margin-top: 2px; }}
  .contact {{ font-size: 8.1pt; color: #4b5563; margin-top: 2.5px; line-height: 1.3; }}
  h2 {{
    font-size: 9pt; font-weight: 700; font-variant: small-caps; letter-spacing: 0.6px;
    color: #111827; margin: {h2_m}; padding-bottom: 1.5px; border-bottom: 0.75px solid #4b5563;
  }}
  .sq {{ display: none; }}
  .summary {{ margin: 0 0 3px; color: #1f2937; }}
  .entry {{ margin-bottom: {ent_m}; }}
  .entry-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }}
  .entry-left {{ flex: 1; }}
  .entry-title {{ font-weight: 700; color: #111827; }}
  .entry-stack {{ color: #4b5563; font-size: 8.1pt; font-style: italic; margin-left: 5px; }}
  .entry-date {{ color: #4b5563; font-size: 8pt; white-space: nowrap; flex-shrink: 0; }}
  ul {{ margin: 1.5px 0 0 15px; padding: 0; }}
  li {{ margin-bottom: {li_m}; color: #1f2937; }}
  .more-line {{ color: #1f2937; font-size: 8.4pt; }}
  .skill-row {{ display: flex; gap: 10px; margin-bottom: 1.5px; }}
  .skill-cat {{ width: 84px; flex-shrink: 0; font-weight: 700; color: #111827; }}
  .skill-vals {{ flex: 1; color: #1f2937; }}
  .edu-line {{ margin-bottom: 1.8px; color: #1f2937; }}
"""
    # engineering_ats (classic sans-serif executive ATS look)
    return f"""
  body {{ font-family: 'Segoe UI', Arial, Helvetica, sans-serif; color: #18181b; font-size: {fs}; line-height: {lh}; margin: 0; }}
  .header {{ margin-bottom: 6px; padding-bottom: 6px; border-bottom: 1.5px solid #e4e4e7; }}
  .name {{ font-size: 18pt; font-weight: 800; letter-spacing: -0.2px; color: #111827; line-height: 1.1; }}
  .headline {{ font-size: 9.8pt; color: #3730a3; font-weight: 700; margin-top: 2px; }}
  .contact {{ font-size: 8.1pt; color: #4b5563; margin-top: 2.5px; line-height: 1.3; }}
  h2 {{
    display: flex; align-items: center; gap: 6px;
    font-size: 8.8pt; font-weight: 800; text-transform: uppercase; letter-spacing: 0.55px;
    color: #111827; margin: {h2_m}; padding-bottom: 1.5px; border-bottom: 1px solid #e5e7eb;
  }}
  .sq {{ display: inline-block; width: 7px; height: 7px; background: #fbbf24; border: 1.2px solid #92400e; border-radius: 1px; flex-shrink: 0; }}
  .summary {{ margin: 0 0 3px; color: #1f2937; }}
  .entry {{ margin-bottom: {ent_m}; }}
  .entry-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }}
  .entry-left {{ flex: 1; }}
  .entry-title {{ font-weight: 700; color: #111827; }}
  .entry-stack {{ color: #4338ca; font-size: 8.1pt; font-weight: 500; margin-left: 5px; }}
  .entry-date {{ color: #6b7280; font-size: 8pt; white-space: nowrap; flex-shrink: 0; }}
  ul {{ margin: 1.5px 0 0 15px; padding: 0; }}
  li {{ margin-bottom: {li_m}; color: #1f2937; }}
  .more-line {{ color: #1f2937; font-size: 8.4pt; }}
  .skill-row {{ display: flex; gap: 10px; margin-bottom: 1.5px; }}
  .skill-cat {{ width: 82px; flex-shrink: 0; font-weight: 700; color: #111827; }}
  .skill-vals {{ flex: 1; color: #1f2937; }}
  .edu-line {{ margin-bottom: 1.8px; color: #1f2937; }}
"""
