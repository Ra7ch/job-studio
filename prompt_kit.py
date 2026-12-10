"""Compact Local-LLM Micro-Prompts & Slot-Filling Engine (1.5B-14B Tuned).

Solves why small local models lag behind frontier cloud models:
1. `build_candidate_fact_card`: compresses candidate facts into <320 tokens so 2048-4096 ctx
   windows never overflow or lose grounding.
2. Few-shot compact scoring prompts: 2 crisp examples stop 3B models from false-rejecting valid
   remote/local roles or drifting on JSON schema keys.
3. Slot-filling email generation (`EMAIL_SLOTS_SCHEMA`): asks Tier 0/1 local models for ONLY 3
   short grounded slots (~80-120 tokens total, ~6-10s on 4GB VRAM) and assembles the full natural
   email deterministically with founder greeting, real project proof, timezone, and links.
"""

from __future__ import annotations

import re
from typing import Any

EMAIL_SLOTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "subject_role": {"type": "string"},
        "company_hook": {"type": "string"},
        "project_tie": {"type": "string"},
    },
    "required": ["subject_role", "company_hook", "project_tie"],
}

SCORE_FEWSHOT_BLOCK = (
    "EXAMPLES:\n"
    '1) Role="Backend Engineer (Python/Postgres)" Loc="Remote - Worldwide" Skills=["Python","PostgreSQL"] -> '
    '{"is_compatible": true, "fit_score": 9, "reason": "Core Python and PostgreSQL match with worldwide remote."}\n'
    '2) Role="Staff Embedded C Firmware Engineer" Loc="US Only" Skills=["Firmware"] -> '
    '{"is_compatible": false, "fit_score": 2, "reason": "US-only geolocation and senior firmware mismatch."}\n'
)


def build_candidate_fact_card(profile: dict[str, Any], qa_bank: dict[str, Any] | None = None) -> str:
    """Distill candidate profile + QA facts into a strict <320-token grounded fact card."""
    qb = qa_bank or {}
    name = str(profile.get("full_name") or "Candidate").strip()
    loc = str(profile.get("location") or "").strip()
    tz = str(qb.get("timezone") or profile.get("timezone") or "UTC").strip()
    yoe = qb.get("years_of_experience_num") or profile.get("years_of_experience") or 2
    headline = str(profile.get("headline") or "Software Engineer").strip()
    skills = [str(s).strip() for s in (profile.get("skills") or []) if str(s).strip()][:18]
    projects = list(profile.get("projects") or profile.get("projects_and_experience") or [])
    proofs: list[str] = []
    for p in projects[:3]:
        t = str(p.get("title") or "").strip()
        st = str(p.get("stack") or "").strip()
        b0 = str((p.get("bullets") or [""])[0]).strip()
        if t:
            proofs.append(f"{t} ({st}): {b0[:130]}".strip(": "))
    exp = list(profile.get("experience") or [])
    if exp and len(proofs) < 3:
        e0 = exp[0]
        eb = str((e0.get("bullets") or [""])[0]).strip()
        proofs.append(f"{e0.get('title', '')}: {eb[:120]}")

    lines = [
        f"NAME: {name} | ROLE: {headline}",
        f"LOCATION: {loc or 'Flexible'} ({tz}) | EXP: {yoe} yrs | AUTH: {qb.get('work_authorization', 'Remote contractor/employee')}",
        f"VERIFIED SKILLS: {', '.join(skills)}" if skills else "VERIFIED SKILLS: Software Engineering",
        "REAL PROOF POINTS:",
    ]
    for pr in proofs[:3]:
        lines.append(f"- {pr}")
    return "\n".join(lines)[:1350]


def assemble_email_from_slots(
    slots: dict[str, Any],
    *,
    company: str,
    role: str,
    greeting: str,
    outreach_type: str,
    matched_stack_str: str,
    profile: dict[str, Any],
    qa_bank: dict[str, Any],
    include_cv_note: bool = True,
) -> tuple[str, str]:
    """Combine tiny local-LLM JSON slots with verified candidate facts & clean sign-off."""
    cand_name = str(profile.get("full_name") or "").strip()
    loc = str(profile.get("location") or "").strip()
    tz = str(qa_bank.get("timezone") or profile.get("timezone") or "UTC").strip()
    links = profile.get("links") or {}
    projects = list(profile.get("projects") or profile.get("projects_and_experience") or [])
    p0 = projects[0] if projects else {}
    p0_title = str(p0.get("title") or "a production software project").strip()
    p0_bul = ". ".join(str(b).strip().rstrip(".") for b in (p0.get("bullets") or [])[:2] if str(b).strip())

    raw_role = str(slots.get("subject_role") or role).replace("—", "-").replace("–", "-").strip()
    if len(raw_role) > 55 or not raw_role:
        raw_role = role[:55]
    subject = f"{raw_role} - {company}" + (f" - {cand_name}" if cand_name else "")

    hook = re.sub(r"\s+", " ", str(slots.get("company_hook") or "").strip())
    tie = re.sub(r"\s+", " ", str(slots.get("project_tie") or "").strip())
    if len(hook) < 25:
        hook = f"I saw {company}'s opening for {role} working with {matched_stack_str} and wanted to reach out directly."
    if len(tie) < 35:
        tie = (
            f"Recently I built {p0_title} ({p0_bul})."
            if p0_bul
            else f"My day-to-day work focuses on shipping backend services, APIs, and web interfaces in {matched_stack_str}."
        )

    loc_clause = f"I am based in {loc} ({tz})" if loc else f"I work in {tz}"
    cv_note = " My tailored CV is attached." if include_cv_note else ""
    ask = (
        f"{loc_clause} with solid overlap for async or live collaboration.{cv_note} "
        f"Happy to share a short code walkthrough or chat if {company} has room on the team."
    )
    link_tail = " | ".join(x for x in (links.get("github", ""), links.get("portfolio", "")) if x)
    signoff = f"Best,\n{cand_name}" if cand_name else "Best regards,"
    if link_tail:
        signoff += f"\n{link_tail}"

    if outreach_type == "cold_founder":
        body = f"{greeting}\n\n{hook}\n\n{tie}\n\n{ask}\n\n{signoff}"
    else:
        body = f"{greeting}\n\n{hook}\n\n{tie}\n\n{ask}\n\n{signoff}"
    return subject, body
