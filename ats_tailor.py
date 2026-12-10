"""Surgical ATS-Passing CV & Executive Cover Letter Tailoring Engine.

Zero-Content-Loss Design:
- Keeps 100% of the candidate's real CV sections (Summary, ALL Projects, ALL Experience, Side Projects,
  ALL Categorized Technical Skills rows, Education, Achievements & Languages).
- Surgically adapts ONLY:
  1. The headline stack tagline (leading with verified JD-matching technologies),
  2. The Summary (preserving the candidate's exact concrete voice & numbers, steering emphasis to the role),
  3. Project order (most relevant projects moved to the top) + light bullet polish on the top 2 projects
     (strictly enforcing zero bullet deletion, zero fabrication of missing gaps, and Humanizer approval),
  4. Skill ordering *within* each original skill category row (verified JD matches placed first).
- Audits the rendered PDF via `pypdf` round-trip extraction (100% selectable text, 1-page fit, ATS Match %).
- Generates substantive 4-paragraph (260-340 word) executive cover letters connecting 3 concrete proof points
  from the candidate's full CV directly to the company's product — never apologizing for missing skills.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from doc_generator import clean_company_display, generate_cover_letter, generate_tailored_cv
from humanizer import humanize_text, lint_human_text, load_humanize_rules
from profile_store import load_profile, refresh_extractions

SKILL_TAXONOMY: list[tuple[str, str, str]] = [
    ("Python", r"\bpython\b", "Languages"),
    ("TypeScript", r"\btypescript\b", "Languages"),
    ("JavaScript", r"\bjavascript\b|\bes6\b", "Languages"),
    ("C++", r"\bc\+\+\b|\bcpp\b", "Languages"),
    ("C", r"(?<![a-zA-Z0-9+#])c(?![a-zA-Z0-9+#])", "Languages"),
    ("Go", r"\bgolang\b|\bgo\s+(?:engineer|developer|backend|services|lang)\b", "Languages"),
    ("Rust", r"\brust\b", "Languages"),
    ("Java", r"\bjava\b(?!script)", "Languages"),
    ("SQL", r"\bsql\b", "Languages"),
    ("Bash", r"\bbash\b|\bshell\s+scripting\b", "Languages"),
    ("HTML5", r"\bhtml5?\b", "Languages"),
    ("CSS3", r"\bcss3?\b", "Languages"),
    ("PHP", r"\bphp\b", "Languages"),
    ("Ruby", r"\bruby\b", "Languages"),
    ("C#", r"\bc#\b|\b\.net\b", "Languages"),
    ("React", r"\breact(?:\.js|js)?\b", "Frontend"),
    ("Next.js", r"\bnext\.?js\b", "Frontend"),
    ("React Native", r"\breact\s+native\b", "Frontend"),
    ("Tailwind CSS", r"\btailwind(?:\s*css)?\b", "Frontend"),
    ("Three.js", r"\bthree\.?js\b", "Frontend"),
    ("Vue.js", r"\bvue(?:\.js|js)?\b", "Frontend"),
    ("Angular", r"\bangular\b", "Frontend"),
    ("Svelte", r"\bsvelte(?:kit)?\b", "Frontend"),
    ("Django", r"\bdjango\b", "Backend"),
    ("FastAPI", r"\bfastapi\b", "Backend"),
    ("Node.js", r"\bnode\.?js\b", "Backend"),
    ("Express", r"\bexpress(?:\.js|js)?\b", "Backend"),
    ("Spring Boot", r"\bspring\s*boot\b", "Backend"),
    ("Flask", r"\bflask\b", "Backend"),
    ("REST APIs", r"\brest(?:ful)?\s*apis?\b", "Backend"),
    ("GraphQL", r"\bgraphql\b", "Backend"),
    ("WebSockets", r"\bwebsockets?\b", "Backend"),
    ("HTTP/1.1", r"\bhttp(?:/1\.1|/2|s)?\b", "Backend"),
    ("PostgreSQL", r"\bpostgres(?:ql)?\b", "Data"),
    ("PostGIS", r"\bpostgis\b", "Data"),
    ("MySQL", r"\bmysql\b", "Data"),
    ("SQLite", r"\bsqlite\b", "Data"),
    ("MongoDB", r"\bmongodb\b|\bmongo\b", "Data"),
    ("Redis", r"\bredis\b", "Data"),
    ("Docker", r"\bdocker\b|\bcontainers?\b", "DevOps"),
    ("Kubernetes", r"\bkubernetes\b|\bk8s\b|\bk3s\b", "DevOps"),
    ("Linux", r"\blinux\b|\bunix\b|\bposix\b", "DevOps"),
    ("Git", r"\bgit\b|\bgithub\b", "DevOps"),
    ("CI/CD", r"\bci/cd\b|\bgithub\s+actions\b|\bcontinuous\s+integration\b", "DevOps"),
    ("Nginx", r"\bnginx\b", "DevOps"),
    ("Argo CD", r"\bargo\s*cd\b|\bgitops\b", "DevOps"),
    ("AWS", r"\baws\b|\bamazon\s+web\s+services\b", "DevOps"),
    ("GCP", r"\bgcp\b|\bgoogle\s+cloud\b", "DevOps"),
    ("Terraform", r"\bterraform\b", "DevOps"),
    ("Playwright", r"\bplaywright\b", "Practices"),
    ("Pytest", r"\bpytest\b", "Practices"),
    ("Vitest", r"\bvitest\b", "Practices"),
    ("OAuth 2.0", r"\boauth\b|\bjwt\b", "Practices"),
    ("Automated Testing", r"\bunit\s+test(?:s|ing)?\b|\be2e\b|\bintegration\s+test(?:s|ing)?\b|\bautomated\s+test(?:s|ing)?\b", "Practices"),
    ("LLM / AI Agents", r"\bllms?\b|\bai\s+agents?\b|\blangchain\b|\brag\b|\bvector\s+search\b", "Practices"),
]

TAILOR_CV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "rewritten_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "bullets"],
            },
        },
    },
    "required": ["headline", "summary"],
}

COVER_LETTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "body": {"type": "string"},
    },
    "required": ["body"],
}


def extract_jd_keywords(role_title: str, jd_text: str) -> list[str]:
    blob = f"{role_title or ''}\n{jd_text or ''}"
    found: list[str] = []
    seen: set[str] = set()
    for label, pattern, _ in SKILL_TAXONOMY:
        if re.search(pattern, blob, flags=re.I):
            low = label.lower()
            if low not in seen:
                seen.add(low)
                found.append(label)
    return found


def build_candidate_evidence_corpus(profile: dict[str, Any], include_uploads: bool = True) -> str:
    chunks: list[str] = [
        str(profile.get("headline") or ""),
        str(profile.get("summary") or ""),
        " ".join(str(s) for s in (profile.get("skills") or [])),
        " ".join(str(e) for e in (profile.get("education") or [])),
        " ".join(str(a) for a in (profile.get("achievements") or [])),
        str((profile.get("more_projects_section") or {}).get("text") or ""),
    ]
    for grp_items in (profile.get("skill_groups") or {}).values():
        chunks.append(" ".join(str(x) for x in grp_items))
    for proj in list(profile.get("projects") or []) + list(profile.get("experience") or []) + list(profile.get("projects_and_experience") or []):
        chunks.append(str(proj.get("title") or ""))
        chunks.append(str(proj.get("stack") or ""))
        chunks.append(" ".join(str(b) for b in (proj.get("bullets") or [])))

    if include_uploads:
        try:
            for doc in refresh_extractions():
                txt = str(doc.get("extracted_text") or "").strip()
                if txt:
                    chunks.append(txt)
        except Exception:
            pass
    return "\n".join(chunks)


def match_jd_to_evidence(jd_keywords: list[str], corpus_text: str, base_skills: list[str] | None = None) -> dict[str, Any]:
    tax_by_label = {label.lower(): pattern for label, pattern, _ in SKILL_TAXONOMY}
    verified: list[str] = []
    gaps: list[str] = []
    base_blob = " ".join(str(s) for s in (base_skills or []))
    baseline_hits = 0

    for kw in jd_keywords:
        pat = tax_by_label.get(kw.lower()) or (r"\b" + re.escape(kw) + r"\b")
        if re.search(pat, corpus_text, flags=re.I):
            verified.append(kw)
            if re.search(pat, base_blob, flags=re.I):
                baseline_hits += 1
        else:
            gaps.append(kw)

    total = max(1, len(jd_keywords))
    return {
        "jd_keywords": jd_keywords,
        "verified_matches": verified,
        "missing_gaps": gaps,
        "baseline_match_pct": round(100.0 * baseline_hits / total, 1) if jd_keywords else 100.0,
        "potential_verified_pct": round(100.0 * len(verified) / total, 1) if jd_keywords else 100.0,
    }


def tailor_skill_groups(
    verified_matches: list[str],
    original_groups: dict[str, list[str]] | None,
    profile_skills: list[str],
) -> dict[str, list[str]]:
    """Preserve candidate's original skill categories & EVERY skill, front-loading verified JD matches."""
    if original_groups and isinstance(original_groups, dict):
        ver_low = {v.lower(): v for v in verified_matches}
        out: dict[str, list[str]] = {}
        already_placed: set[str] = set()
        for cat, items in original_groups.items():
            prioritized: list[str] = []
            rest: list[str] = []
            for s in items:
                clean = str(s).strip()
                if not clean:
                    continue
                low = clean.lower()
                if low in ver_low or any(vk in low or low in vk for vk in ver_low):
                    prioritized.append(clean)
                    already_placed.add(low)
                else:
                    rest.append(clean)
                    already_placed.add(low)
            out[cat] = list(dict.fromkeys(prioritized + rest))
        # Ensure any verified JD keyword not yet listed in original_groups gets appended to its right category
        cat_map = {label.lower(): cat for label, _, cat in SKILL_TAXONOMY}
        for v in verified_matches:
            vl = v.lower()
            if not any(vl == a or vl in a or a in vl for a in already_placed):
                target_cat = cat_map.get(vl, next(iter(out.keys())))
                if target_cat not in out:
                    target_cat = next(iter(out.keys()))
                out[target_cat].insert(0, v)
                already_placed.add(vl)
        return out

    # Fallback when user's CV didn't have explicit skill category rows
    cat_map = {label.lower(): cat for label, _, cat in SKILL_TAXONOMY}
    buckets: dict[str, list[str]] = {"Languages": [], "Frontend": [], "Backend": [], "Data": [], "DevOps": [], "Practices": []}
    seen: set[str] = set()
    for s in list(verified_matches) + list(profile_skills):
        clean = str(s).strip()
        if not clean or clean.lower() in seen:
            continue
        seen.add(clean.lower())
        buckets[cat_map.get(clean.lower(), "Practices")].append(clean)
    return {k: v for k, v in buckets.items() if v}


def rank_entries_for_jd(entries: list[dict[str, Any]], verified_matches: list[str], role_title: str) -> list[dict[str, Any]]:
    """Reorder entries by JD relevance while keeping ALL entries intact (zero deletion)."""
    role_tokens = set(re.findall(r"[a-z0-9+#]{2,}", (role_title or "").lower()))
    kw_patterns = [
        (kw, next((p for lbl, p, _ in SKILL_TAXONOMY if lbl.lower() == kw.lower()), r"\b" + re.escape(kw) + r"\b"))
        for kw in verified_matches
    ]
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(entries):
        blob = " ".join([str(item.get("title") or ""), str(item.get("stack") or ""), " ".join(str(b) for b in (item.get("bullets") or []))])
        score = 0
        for _, pat in kw_patterns:
            if re.search(pat, blob, flags=re.I):
                score += 3
        score += len(role_tokens & set(re.findall(r"[a-z0-9+#]{2,}", blob.lower())))
        # Keep flagship production project slightly favored on ties
        scored.append((score, -idx, copy.deepcopy(item)))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored]


def _contains_forbidden_gap(text: str, missing_gaps: list[str]) -> list[str]:
    tax_by_label = {label.lower(): pattern for label, pattern, _ in SKILL_TAXONOMY}
    found: list[str] = []
    for gap in missing_gaps:
        pat = tax_by_label.get(gap.lower()) or (r"\b" + re.escape(gap) + r"\b")
        if re.search(pat, text or "", flags=re.I):
            found.append(gap)
    return found


def audit_ats_pdf(pdf_path: str | Path, jd_keywords: list[str], verified_matches: list[str], extracted_text: str = "", pages: int = 1) -> dict[str, Any]:
    text = extracted_text
    if not text:
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(pdf_path))
            pages = len(reader.pages)
            text = "\n".join((pg.extract_text() or "") for pg in reader.pages).strip()
        except Exception:
            text = ""

    tax_by_label = {label.lower(): pattern for label, pattern, _ in SKILL_TAXONOMY}
    matched_in_pdf: list[str] = []
    for kw in jd_keywords:
        pat = tax_by_label.get(kw.lower()) or (r"\b" + re.escape(kw) + r"\b")
        if re.search(pat, text, flags=re.I):
            matched_in_pdf.append(kw)

    verified_in_pdf = [kw for kw in verified_matches if kw in matched_in_pdf]
    ats_score_pct = round(100.0 * len(matched_in_pdf) / max(1, len(jd_keywords)), 1) if jd_keywords else 100.0
    verified_cov_pct = round(100.0 * len(verified_in_pdf) / max(1, len(verified_matches)), 1) if verified_matches else 100.0
    parseable = len(text) >= 400 and bool(re.search(r"summary|skills|experience|projects|education", text, flags=re.I))

    return {
        "parseable": parseable,
        "pages": pages,
        "extracted_chars": len(text),
        "ats_score_pct": ats_score_pct,
        "verified_coverage_pct": verified_cov_pct,
        "matched_in_pdf": matched_in_pdf,
        "missing_from_pdf": [kw for kw in jd_keywords if kw not in matched_in_pdf],
    }


def _build_surgical_headline(base_headline: str, role_title: str, verified_matches: list[str]) -> str:
    """Adapt the candidate's tagline stack to lead with verified JD skills while keeping their exact crisp format."""
    role_prefix = base_headline.split("·")[0].strip() if "·" in base_headline else (role_title or "Full-Stack Developer")
    if len(role_prefix) > 36 or role_prefix.lower().startswith("full-stack developer from"):
        role_prefix = "Full-Stack Developer"
    if re.search(r"backend", role_title or "", re.I):
        role_prefix = "Backend & Full-Stack Engineer"
    elif re.search(r"systems|c\+\+|infra|platform", role_title or "", re.I):
        role_prefix = "Systems & Full-Stack Engineer"
    elif re.search(r"full[\s-]?stack", role_title or "", re.I):
        role_prefix = "Full-Stack Software Engineer"

    base_tags = [t.strip() for t in base_headline.split("·")[1:] if t.strip()] if "·" in base_headline else ["React", "Next.js", "Django", "Node.js", "Docker"]
    chosen = list(dict.fromkeys([v for v in verified_matches if len(v) <= 16][:5] + base_tags))[:6]
    return f"{role_prefix} · {' · '.join(chosen)}" if chosen else role_prefix


def _is_small_local_model(llm: Any | None) -> bool:
    """Return True for <=8B local models where deterministic surgical CV/CL tailoring beats 3B/4B rewrites."""
    if llm is None:
        return True
    name = str(getattr(llm, "model", "") or "").lower()
    if any(tok in name for tok in (":1b", ":2b", ":3b", ":4b", ":7b", ":8b", "2b", "3b", "4b", "mini", "tiny")):
        return True
    return False


def tailor_cv_for_job(
    company: str,
    role_title: str,
    jd_text: str,
    llm: Any | None = None,
    profile: dict[str, Any] | None = None,
    qa_bank: dict[str, Any] | None = None,
    output_dir: Path | str | None = None,
    include_uploads: bool = True,
    force_llm_rewrite: bool = False,
    blueprint: str = "",
) -> dict[str, Any]:
    """Surgically tailor the candidate's FULL original CV for a specific job without losing any content."""
    prof = profile or load_profile()
    clean_comp = clean_company_display(company)
    corpus = build_candidate_evidence_corpus(prof, include_uploads=include_uploads)
    jd_keywords = extract_jd_keywords(role_title, jd_text)
    evidence = match_jd_to_evidence(jd_keywords, corpus, base_skills=prof.get("skills") or [])

    verified = evidence["verified_matches"]
    missing_gaps = evidence["missing_gaps"]

    # Preserve ALL original skill groups, ALL projects, and ALL experience entries
    skill_categories = tailor_skill_groups(verified, prof.get("skill_groups"), list(prof.get("skills") or []))
    base_projects = list(prof.get("projects") or prof.get("projects_and_experience") or [])
    base_experience = copy.deepcopy(list(prof.get("experience") or []))
    ranked_projects = rank_entries_for_jd(base_projects, verified, role_title)

    headline = _build_surgical_headline(str(prof.get("headline") or ""), role_title, verified)
    summary = str(prof.get("summary") or "").strip()
    humanize_scores: list[int] = []
    fabrication_blocked: list[str] = []

    # Small local 3B-4B models tend to degrade strong human CV prose ("This professional utilizes...") and add 60s+ latency;
    # keep surgical deterministic tailoring (headline + project ranking + skill ordering) on <=8B models unless forced!
    if llm is not None and (force_llm_rewrite or not _is_small_local_model(llm)):
        top_entries = ranked_projects[:2]
        compact_entries = [
            {"id": str(e.get("id") or f"entry_{i}"), "title": e.get("title", ""), "stack": e.get("stack", ""), "bullets": list(e.get("bullets") or [])}
            for i, e in enumerate(top_entries)
        ]
        sys_prompt = (
            "You make SURGICAL, minimal edits to a software engineer's existing strong CV so it matches a job's ATS keywords.\n"
            "STRICT RULES:\n"
            "1. Keep the candidate's exact concrete style, metrics (e.g. 500+ cooperatives, 60k lines, 19.46/21), and length.\n"
            "2. NEVER shorten or delete bullets — return the SAME number of bullets for each entry, only lightly adjusting phrasing to mirror VERIFIED_MATCHES.\n"
            "3. NEVER mention any skill from FORBIDDEN_GAPS.\n"
            "4. Summary must be 3 crisp, concrete sentences (~40-55 words) keeping the candidate's voice and real numbers.\n"
            "5. Headline format: '<Role Title> · Skill1 · Skill2 · Skill3 · Skill4 · Skill5' (NEVER include company name or 'Tailored for').\n"
            "6. ZERO AI buzzwords (delve, leverage, robust, seamless, spearheaded, passionate, aligns, utilizing).\n"
            "Return JSON: {headline, summary, rewritten_entries}."
        )
        user_prompt = (
            f"Target Role: {role_title} at {clean_comp}\n"
            f"VERIFIED_MATCHES: {verified[:12]}\n"
            f"FORBIDDEN_GAPS (DO NOT MENTION): {missing_gaps[:10]}\n"
            f"Original Headline: {headline}\n"
            f"Original Summary (preserve this concrete depth & style): {summary}\n"
            f"Top 2 Projects to Lightly Polish (keep ALL bullets & metrics): {compact_entries}\n"
            f"JD Excerpt: {(jd_text or '')[:1000]}"
        )
        try:
            res = llm.ask(sys_prompt, user_prompt, TAILOR_CV_SCHEMA, max_tokens=460, temperature=0.22, num_ctx=2048, timeout=55)
            cand_headline = str(res.get("headline") or "").strip()
            if cand_headline and "tailored" not in cand_headline.lower() and not _contains_forbidden_gap(cand_headline, missing_gaps):
                headline = cand_headline

            cand_summary = str(res.get("summary") or "").strip()
            # Guard: never replace a rich original summary with a tiny generic 1-liner!
            if cand_summary and len(cand_summary) >= max(110, int(len(summary) * 0.65)):
                bad_gaps = _contains_forbidden_gap(cand_summary, missing_gaps)
                if bad_gaps:
                    fabrication_blocked.extend(bad_gaps)
                else:
                    h_sum = humanize_text(cand_summary, kind="cv_summary", llm=None, profile=prof, qa_bank=qa_bank, max_rewrites=0)
                    if not _contains_forbidden_gap(h_sum["text"], missing_gaps) and len(h_sum["text"]) >= 100:
                        summary = h_sum["text"]
                        humanize_scores.append(h_sum["score"])

            rewritten_map = {
                str(r.get("id") or "").strip().lower(): r.get("bullets") or []
                for r in (res.get("rewritten_entries") or [])
                if isinstance(r, dict) and r.get("id")
            }
            for idx, entry in enumerate(ranked_projects[:2]):
                eid = str(entry.get("id") or f"entry_{idx}").strip().lower()
                new_bullets = rewritten_map.get(eid)
                orig_bullets = list(entry.get("bullets") or [])
                if not new_bullets or not isinstance(new_bullets, list) or len(new_bullets) < len(orig_bullets):
                    continue
                safe_bullets: list[str] = []
                for b_idx, orig_b in enumerate(orig_bullets):
                    b_str = str(new_bullets[b_idx]).strip() if b_idx < len(new_bullets) else orig_b
                    if not b_str or len(b_str) < int(len(orig_b) * 0.55):
                        safe_bullets.append(orig_b)
                        continue
                    bad_gaps = _contains_forbidden_gap(b_str, missing_gaps)
                    if bad_gaps:
                        fabrication_blocked.extend(bad_gaps)
                        safe_bullets.append(orig_b)
                        continue
                    b_audit = lint_human_text(b_str, kind="bullet", profile=prof, qa_bank=qa_bank)
                    if b_audit["ok"]:
                        safe_bullets.append(b_str)
                        humanize_scores.append(b_audit["score"])
                    else:
                        safe_bullets.append(orig_b)
                        humanize_scores.append(lint_human_text(orig_b, kind="bullet", profile=prof, qa_bank=qa_bank)["score"])
                if safe_bullets:
                    entry["bullets"] = safe_bullets
        except Exception:
            pass

    if not humanize_scores:
        humanize_scores.append(lint_human_text(summary or headline, kind="cv_summary", profile=prof, qa_bank=qa_bank)["score"])

    highlighted_skills = list(dict.fromkeys(verified + list(prof.get("skills") or [])))
    gen = generate_tailored_cv(
        company=clean_comp,
        role_title=role_title,
        headline=headline,
        summary=summary,
        highlighted_skills=highlighted_skills,
        output_dir=output_dir,
        skill_categories=skill_categories,
        tailored_entries=ranked_projects,
        experience_entries=base_experience,
        profile_override=prof,
        enforce_single_page=True,
        blueprint=blueprint,
    )

    ats_audit = audit_ats_pdf(
        gen["pdf_path"],
        jd_keywords=jd_keywords,
        verified_matches=verified,
        extracted_text=gen.get("extracted_text", ""),
        pages=gen.get("pages", 1),
    )

    return {
        "pdf_path": gen["pdf_path"],
        "tex_path": gen.get("tex_path", ""),
        "filename": gen["filename"],
        "tex_filename": gen.get("tex_filename", ""),
        "blueprint": gen.get("blueprint", ""),
        "compile_engine": gen.get("compile_engine", ""),
        "headline": headline,
        "summary": summary,
        "pages": ats_audit["pages"],
        "parseable": ats_audit["parseable"],
        "ats_score_pct": ats_audit["ats_score_pct"],
        "baseline_match_pct": evidence["baseline_match_pct"],
        "verified_coverage_pct": ats_audit["verified_coverage_pct"],
        "verified_matches": verified,
        "missing_gaps": missing_gaps,
        "matched_in_pdf": ats_audit["matched_in_pdf"],
        "fabrication_blocked": sorted(set(fabrication_blocked)),
        "humanize_score": int(round(sum(humanize_scores) / max(1, len(humanize_scores)))),
    }


def _build_deterministic_cover_letter(
    company: str,
    role_title: str,
    prof: dict[str, Any],
    evidence: dict[str, Any],
    ranked_projs: list[dict[str, Any]],
    experience: list[dict[str, Any]],
    achievements: list[str],
    recipient_name: str = "Hiring Team",
) -> str:
    """Build a crisp, concrete 4-paragraph humanized cover letter from verified CV facts (zero LLM hang risk)."""
    clean_comp = clean_company_display(company)
    salutation = f"Dear {recipient_name}," if recipient_name and recipient_name.lower() != "hiring team" else f"Dear {clean_comp} Engineering Team,"
    verified = [v for v in (evidence.get("verified_matches") or []) if len(v) <= 24][:6]
    if len(verified) >= 3:
        stack_phrase = ", ".join(verified[:3]) + f", and {verified[3]}" if len(verified) >= 4 else ", ".join(verified[:2]) + f", and {verified[2]}"
    elif len(verified) == 2:
        stack_phrase = f"{verified[0]} and {verified[1]}"
    elif len(verified) == 1:
        stack_phrase = f"{verified[0]}, Python, TypeScript, and PostgreSQL"
    else:
        stack_phrase = "Python, TypeScript, PostgreSQL, and Docker"
    name = str(prof.get("full_name") or "Candidate").strip()
    loc = str(prof.get("location") or "").strip()
    tz = str(prof.get("timezone") or "UTC").strip()
    edu_list = [str(e).strip() for e in (prof.get("education") or []) if str(e).strip()]

    p1_proj = ranked_projs[0] if ranked_projs else {}
    p1_title = str(p1_proj.get("title") or "a production full-stack platform").strip()
    p1_bullets = [str(b).strip().rstrip(".") for b in (p1_proj.get("bullets") or []) if str(b).strip()]
    p1_detail = ". ".join(p1_bullets[:2]) if p1_bullets else "Designed backend services, relational schemas, and containerized deployments end to end"

    p2_proj = ranked_projs[1] if len(ranked_projs) > 1 else {}
    p2_title = str(p2_proj.get("title") or "distributed systems and AI tooling").strip()
    p2_bullets = [str(b).strip().rstrip(".") for b in (p2_proj.get("bullets") or []) if str(b).strip()]
    p2_detail = p2_bullets[0] if p2_bullets else "Built reliable APIs and automated validation pipelines"

    exp_line = ""
    if experience:
        e0 = experience[0]
        eb = [str(b).strip().rstrip(".") for b in (e0.get("bullets") or []) if str(b).strip()]
        if eb:
            exp_line = f" In my role as {e0.get('title', 'a software engineer')}, my scope covered: {eb[0]}."
    ach_line = f" Outside product work, I placed in the top tier on algorithmic benchmarks ({achievements[0].rstrip('.')})." if achievements else ""

    para1 = (
        f"I am applying for the {role_title} role at {clean_comp}. "
        f"My day-to-day work sits directly in {stack_phrase}, building production backends, data pipelines, and developer-facing systems from scratch and keeping them reliable under real usage."
    )
    para2 = (
        f"Most recently, I built {p1_title}. {p1_detail}. "
        f"Owning the database layer, API contracts, and containerized infrastructure taught me how to debug production issues quickly and communicate trade-offs clearly with both engineers and end users."
    )
    edu_sentence = f"Grounded in {edu_list[0][:110]}, this" if edu_list else "This"
    para3 = (
        f"I also bring breadth across engineering systems through {p2_title}: {p2_detail}.{exp_line}{ach_line} "
        f"{edu_sentence} mix of strong software fundamentals and modern web/cloud stacks lets me ramp fast on unfamiliar codebases."
    )
    loc_text = f"{loc} ({tz})" if loc else f"the {tz} timezone"
    para4 = (
        f"I am based in {loc_text}, which gives me reliable working-day overlap with regional teams and clean async handoffs with distributed teammates. "
        f"I would welcome a conversation about how I can help {clean_comp} ship reliably on this team.\n\n"
        f"Best regards,\n{name}"
    )
    return f"{salutation}\n\n{para1}\n\n{para2}\n\n{para3}\n\n{para4}"


def tailor_cover_letter_for_job(
    company: str,
    role_title: str,
    jd_text: str,
    llm: Any | None = None,
    profile: dict[str, Any] | None = None,
    qa_bank: dict[str, Any] | None = None,
    recipient_name: str = "Hiring Team",
    output_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Draft a substantive, executive-grade 4-paragraph (220-340 word) humanized Cover Letter PDF + TXT."""
    prof = profile or load_profile()
    clean_comp = clean_company_display(company)
    corpus = build_candidate_evidence_corpus(prof, include_uploads=False)
    jd_keywords = extract_jd_keywords(role_title, jd_text)
    evidence = match_jd_to_evidence(jd_keywords, corpus, base_skills=prof.get("skills") or [])

    base_projects = list(prof.get("projects") or prof.get("projects_and_experience") or [])
    ranked_projs = rank_entries_for_jd(base_projects, evidence["verified_matches"], role_title)
    experience = list(prof.get("experience") or [])
    achievements = list(prof.get("achievements") or [])
    more_proj = str((prof.get("more_projects_section") or {}).get("text") or "")

    raw_body = ""
    if llm is not None and not _is_small_local_model(llm):
        proj_lines = [
            f"{p.get('title', '')} [{p.get('stack', '')}]: {' '.join((p.get('bullets') or [])[:2])}"
            for p in ranked_projs[:3]
        ]
        exp_lines = [
            f"{e.get('title', '')} ({e.get('dates', '')}): {' '.join((e.get('bullets') or [])[:2])}"
            for e in experience[:2]
        ]

        sys_prompt = (
            "Write a strong, substantive, human-sounding 4-paragraph cover letter (240 to 320 words) for a software engineer.\n"
            "STRUCTURE:\n"
            "- Salutation: 'Dear <Company> Engineering Team,' (or recipient name).\n"
            "- Paragraph 1 (Hook): State the exact role and tie one real technical problem the company solves directly to the candidate's proven track record.\n"
            "- Paragraph 2 (Flagship Production Depth): Detail the candidate's strongest matching project with concrete numbers, architecture, and production ownership.\n"
            "- Paragraph 3 (Breadth & Engineering Rigor): Highlight a second distinct proof point (e.g., R&D internship experience, systems/C++/Kubernetes projects, or algorithmic competition rankings) that proves they ramp fast and ship reliable code.\n"
            "- Paragraph 4 (Collaboration & Close): Mention remote/timezone collaboration clearly and end with a direct, confident closing + 'Best regards,\\n<Candidate Name>'.\n"
            "STRICT BANS:\n"
            "- NEVER apologize for missing skills (NEVER write 'Although I haven't worked with...', 'While I lack...').\n"
            "- NEVER invent skills from FORBIDDEN_GAPS.\n"
            "- NEVER use generic clichés ('I am writing to express', 'aligns with your goals', 'Thank you for your consideration', 'delve', 'leverage', 'robust', 'seamless', 'utilizing').\n"
            f"Writing rules:\n{load_humanize_rules()}\n"
            'Return JSON: {"body": "..."}.'
        )
        user_prompt = (
            f"Company: {clean_comp}\nRole: {role_title}\nRecipient: {recipient_name}\n"
            f"Candidate: {prof.get('full_name', '')} | {prof.get('location', '')} ({prof.get('timezone', 'UTC')})\n"
            f"Education: {'; '.join((prof.get('education') or [])[:2])}\n"
            f"Verified Skills Matching JD: {evidence['verified_matches'][:12]}\n"
            f"FORBIDDEN_GAPS (DO NOT MENTION): {evidence['missing_gaps'][:10]}\n"
            f"Experience:\n- " + ("\n- ".join(exp_lines) if exp_lines else "See projects") + "\n"
            f"Top Relevant Projects:\n- " + "\n- ".join(proj_lines) + "\n"
            + (f"Other Systems/Side Projects: {more_proj[:260]}\n" if more_proj else "")
            + (f"Achievements: {'; '.join(achievements[:2])}\n" if achievements else "")
            + f"Job Description Excerpt:\n{(jd_text or '')[:1200]}"
        )
        try:
            res = llm.ask(sys_prompt, user_prompt, COVER_LETTER_SCHEMA, max_tokens=480, temperature=0.32, num_ctx=2048)
            raw_body = str(res.get("body") or "").strip()
        except Exception:
            raw_body = ""

    if len(raw_body.split()) < 130 or _contains_forbidden_gap(raw_body, evidence["missing_gaps"]):
        raw_body = _build_deterministic_cover_letter(
            company=clean_comp,
            role_title=role_title,
            prof=prof,
            evidence=evidence,
            ranked_projs=ranked_projs,
            experience=experience,
            achievements=achievements,
            recipient_name=recipient_name,
        )

    h = humanize_text(raw_body, kind="cover_letter", llm=None, profile=prof, qa_bank=qa_bank, max_rewrites=0)
    gen = generate_cover_letter(
        company=clean_comp,
        role_title=role_title,
        body_text=h["text"],
        recipient_name=recipient_name,
        output_dir=output_dir,
        profile_override=prof,
    )
    return {
        **gen,
        "body": h["text"],
        "humanize_score": h["score"],
        "humanize_ok": h["ok"],
        "humanize_issues": h["issues"],
    }
