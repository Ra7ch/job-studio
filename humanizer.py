"""Always-on Humanizer Linter & Targeted Rewrite Engine.

Built directly from the humanize skill (Wikipedia:Signs of AI writing):
- Deterministic AI-tell linter checks every email, cover letter, CV summary/bullet, and form essay.
- Zero extra LLM calls when a draft already reads cleanly.
- If AI tells or factual contradictions appear, triggers a compact targeted rewrite pass showing
  only the exact flagged phrases so even 3B-4B local models output direct, authentic prose.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

RULES_PATH = Path(__file__).resolve().parent / "humanize_rules.md"

BANNED_AI_PHRASES: list[tuple[str, str]] = [
    (r"\bdelve(?:s|d|ing)?\b", "AI buzzword: delve"),
    (r"\btapestry\b", "AI buzzword: tapestry"),
    (r"\bvibrant\b", "AI buzzword: vibrant"),
    (r"\bpivotal\b", "AI buzzword: pivotal"),
    (r"\bcrucial\b", "AI buzzword: crucial"),
    (r"\bunderscore(?:s|d|ing)?\b", "AI buzzword: underscore"),
    (r"\bshowcase(?:s|d|ing)?\b", "AI buzzword: showcase"),
    (r"\bfoster(?:s|ed|ing)?\b", "AI buzzword: foster"),
    (r"\btestament\b", "AI buzzword: testament"),
    (r"\bmultifaceted\b", "AI buzzword: multifaceted"),
    (r"\bleverage(?:s|d|ing)?\b", "AI buzzword: leverage"),
    (r"\bspearhead(?:s|ed|ing)?\b", "AI buzzword: spearhead"),
    (r"\brobust\b", "AI buzzword: robust"),
    (r"\bseamless(?:ly)?\b", "AI buzzword: seamless"),
    (r"\bcutting[\s-]edge\b", "AI buzzword: cutting-edge"),
    (r"\bgame[\s-]changer\b", "AI buzzword: game-changer"),
    (r"\bsynergy\b", "AI buzzword: synergy"),
    (r"\baligns?\s+(?:perfectly|closely|strongly|well|with\s+your\s+(?:goals|mission|needs|vision))\b", "Cliché: aligns with/perfectly"),
    (r"\bextensive\s+experience\b", "Inflated phrasing: extensive experience"),
    (r"\bdeeply\s+passionate\b|\bpassionate\s+about\b", "Cliché: passionate about"),
    (r"\bthrilled\s+to\b|\bexcited\s+to\s+apply\b", "Cliché opener: thrilled/excited to apply"),
    (r"\bhit\s+the\s+ground\s+running\b", "Cliché: hit the ground running"),
    (r"\bdynamic\s+environment\b|\bfast[\s-]paced\s+environment\b", "Cliché: dynamic/fast-paced environment"),
    (r"\bproven\s+track\s+record\b", "Cliché: proven track record"),
    (r"\bkeen\s+interest\b", "Cliché: keen interest"),
    (r"\bunique\s+blend\b", "Cliché: unique blend"),
    (r"\butiliz(?:e|es|ed|ing)\b", "Inflated verb: utilize (use 'use')"),
    (r"\b(?:although|while|even\s+though)\s+i\s+(?:haven't|have\s+not|don't|do\s+not|lack)\b", "Self-sabotaging apology for missing skill"),
]

FILLER_PATTERNS: list[tuple[str, str]] = [
    (r"\bi\s+hope\s+this\s+(?:email|message|note)\s+finds\s+you\s+well\b", "Filler opener: hope this finds you well"),
    (r"\bi(?:'m|’m|\s+am)\s+writing\s+to\s+express\b", "Filler opener: writing to express"),
    (r"\bdear\s+[^\s,\n]+@[^\s,\n]+", "Robotic greeting: Dear <email address>"),
    (r"\bplease\s+find\s+attached\b", "Boilerplate: please find attached"),
    (r"\bthank\s+you\s+for\s+your\s+(?:time\s+and\s+)?consideration\b", "Boilerplate closing"),
    (r"\bserves\s+as\s+(?:a|an)\b|\bstands\s+as\s+(?:a|an)\b", "Roundabout copula: serves/stands as"),
    (r"\bboasts\s+(?:a|an)\b", "Promotional verb: boasts"),
    (r"(?:^|\n)\s*additionally,", "AI transition: Additionally,"),
    (r"(?:^|\n)\s*furthermore,", "AI transition: Furthermore,"),
    (r"(?:^|\n)\s*in\s+conclusion,", "Essay transition: In conclusion,"),
]

STRUCTURAL_PATTERNS: list[tuple[str, str]] = [
    (r"\bnot\s+just\b[^.\n]{1,70}\bbut\s+(?:also\s+)?\b", "Negative parallelism: not just X, but Y"),
    (r"\bnot\s+only\b[^.\n]{1,70}\bbut\s+also\b", "Negative parallelism: not only... but also"),
    (r"\bisn'?t\s+just\b[^.\n]{1,60}\bit'?s\b", "Negative parallelism: isn't just... it's"),
    (
        r",\s+(?:consistently\s+)?(?:ensuring|highlighting|showcasing|demonstrating|fostering|underscoring|reflecting|empowering|streamlining|achieving|delivering|driving)\b",
        "Trailing -ing impact clause",
    ),
]

CHATBOT_ARTIFACTS: list[tuple[str, str]] = [
    (r"^\s*(?:sure|certainly|absolutely|of course)[,!.]?\s+here\s+(?:is|are)\b", "Chatbot meta-text"),
    (r"\blet\s+me\s+know\s+if\s+you(?:'d| would)\s+like\s+me\s+to\b", "Chatbot meta-text"),
    (r"\[(?:company|company name|role|role title|name|your name|hiring manager|date|link)\]", "Unfilled bracket placeholder"),
    (r"<(?:company|role|name|link)>", "Unfilled angle placeholder"),
]

REWRITE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rewritten_text": {"type": "string"},
    },
    "required": ["rewritten_text"],
}


def load_humanize_rules() -> str:
    if RULES_PATH.is_file():
        return RULES_PATH.read_text(encoding="utf-8").strip()
    return (
        "Write directly like a real engineer: concrete facts, simple verbs, short varied sentences. "
        "Avoid AI buzzwords (delve, leverage, showcase, robust, aligns perfectly), negative parallelisms, "
        "trailing -ing clauses, em-dash spam, and generic openers."
    )


def lint_human_text(
    text: str,
    kind: str = "email",
    profile: dict[str, Any] | None = None,
    qa_bank: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically audit prose for AI tells, placeholders, and factual contradictions."""
    raw = (text or "").strip()
    if not raw:
        return {"score": 0, "ok": False, "issues": [{"rule": "Empty text", "match": "", "severity": "high"}], "summary": "Empty text"}

    issues: list[dict[str, str]] = []
    penalty = 0

    for pattern, label in CHATBOT_ARTIFACTS:
        for m in re.finditer(pattern, raw, flags=re.I | re.M):
            issues.append({"rule": label, "match": m.group(0), "severity": "high"})
            penalty += 25

    for pattern, label in BANNED_AI_PHRASES:
        for m in re.finditer(pattern, raw, flags=re.I):
            issues.append({"rule": label, "match": m.group(0), "severity": "high"})
            penalty += 12

    for pattern, label in FILLER_PATTERNS:
        for m in re.finditer(pattern, raw, flags=re.I | re.M):
            issues.append({"rule": label, "match": m.group(0), "severity": "medium"})
            penalty += 10

    for pattern, label in STRUCTURAL_PATTERNS:
        for m in re.finditer(pattern, raw, flags=re.I):
            issues.append({"rule": label, "match": m.group(0)[:70], "severity": "medium"})
            penalty += 10

    # Em-dash and exclamation overuse
    em_count = raw.count("—") + raw.count(" -- ")
    em_limit = 1 if kind in ("email", "answer", "followup", "bullet") else 2
    if em_count > em_limit:
        issues.append({"rule": f"Em-dash overuse ({em_count})", "match": "—", "severity": "medium"})
        penalty += 6 * (em_count - em_limit)

    excl_count = raw.count("!")
    if excl_count > 1:
        issues.append({"rule": f"Exclamation spam ({excl_count})", "match": "!", "severity": "medium"})
        penalty += 5 * (excl_count - 1)

    # Factual grounding guards (timezone & inflated years of experience)
    expected_tz = ""
    if qa_bank and qa_bank.get("timezone"):
        expected_tz = str(qa_bank["timezone"]).strip().upper()
    elif profile and profile.get("timezone"):
        expected_tz = str(profile["timezone"]).strip().upper()

    if expected_tz == "UTC":
        bad_tz = re.search(r"\b(?:UTC|GMT)\s*[+\-]\s*[1-9]\d*\b", raw, flags=re.I)
        if bad_tz:
            issues.append(
                {
                    "rule": f"Timezone mismatch (expected UTC, found {bad_tz.group(0)})",
                    "match": bad_tz.group(0),
                    "severity": "high",
                }
            )
            penalty += 25

    yoe_num = None
    if qa_bank and qa_bank.get("years_of_experience_num") is not None:
        try:
            yoe_num = int(qa_bank["years_of_experience_num"])
        except Exception:
            yoe_num = None
    if yoe_num is not None:
        for m in re.finditer(r"\b(\d{1,2})\+?\s+years?\s+(?:of\s+)?(?:professional\s+|industry\s+)?experience\b", raw, flags=re.I):
            claimed = int(m.group(1))
            if claimed > yoe_num + 2:
                issues.append(
                    {
                        "rule": f"Inflated YoE claim ({claimed} yrs vs profile {yoe_num} yrs)",
                        "match": m.group(0),
                        "severity": "high",
                    }
                )
                penalty += 25

    score = max(0, min(100, 100 - penalty))
    has_high = any(it["severity"] == "high" for it in issues)
    ok = (score >= 85) and (not has_high)
    summary = "Clean human prose" if ok else f"{len(issues)} AI/fact issue(s) (score {score}/100)"
    return {"score": score, "ok": ok, "issues": issues, "summary": summary}


def deterministic_cleanup(text: str, kind: str = "email") -> str:
    """Zero-risk mechanical cleanups that never alter facts."""
    out = (text or "").strip()
    out = re.sub(r"^\s*(?:sure|certainly|absolutely)[,!.]?\s+here\s+(?:is|are)[^:\n]*:\s*", "", out, flags=re.I)
    # Strip Markdown links [text](url) in plain-text emails/answers/CVs
    def _unmd(m: re.Match) -> str:
        lbl, url = m.group(1).strip(), m.group(2).strip()
        return url if (lbl.lower() == url.lower() or lbl.startswith("http")) else f"{lbl} ({url})"
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", _unmd, out)
    if out.count("—") > 1:
        out = out.replace(" — ", ", ").replace("—", ", ")
    out = re.sub(r"\n{3,}", "\n\n", out)
    # Deterministic safe swaps for stubborn 3B-4B AI tells
    out = re.sub(r"\butilizing\b", "using", out, flags=re.I)
    out = re.sub(r"\butilize\b", "use", out, flags=re.I)
    out = re.sub(r"\bleveraging\b", "using", out, flags=re.I)
    out = re.sub(r"\bleverage\b", "use", out, flags=re.I)
    out = re.sub(r"\brobust\b", "reliable", out, flags=re.I)
    out = re.sub(r"\bempowering\b", "helping", out, flags=re.I)
    if kind in ("email", "followup", "cover_letter", "answer"):
        out = re.sub(r"\bI hope this (?:email|message|note) finds you well[.!]\s*", "", out, flags=re.I)
        out = re.sub(r"^\s*Dear\s+[^\s,\n]+@[^\s,\n]+,?", "Hi team,", out, flags=re.I)
        out = re.sub(r"\bI(?:'m|’m|\s+am)\s+writing\s+to\s+express\s+(?:my\s+)?(?:keen\s+)?interest\s+in\s+the\b", "I'm applying for the", out, flags=re.I)
        out = re.sub(r"\baligns\s+(?:well\s+|closely\s+|perfectly\s+)?with\s+your\s+stack\b", "matches your stack", out, flags=re.I)
        out = re.sub(r"\bAdditionally,\s+", "", out)
    return out.strip()


def humanize_text(
    text: str,
    kind: str = "email",
    llm: Any | None = None,
    profile: dict[str, Any] | None = None,
    qa_bank: dict[str, Any] | None = None,
    max_rewrites: int = 2,
    extra_constraints: str = "",
) -> dict[str, Any]:
    """Audit text and run targeted rewrite pass(es) ONLY when AI tells or fact errors are found."""
    best_text = deterministic_cleanup(text, kind=kind)
    best_audit = lint_human_text(best_text, kind=kind, profile=profile, qa_bank=qa_bank)
    rewrites_used = 0

    if best_audit["ok"] or llm is None:
        return {
            "text": best_text,
            "score": best_audit["score"],
            "ok": best_audit["ok"],
            "issues": best_audit["issues"],
            "rewrites": 0,
        }

    for _ in range(max(1, max_rewrites)):
        flagged = [f"- {it['rule']} (found: {it['match']!r})" for it in best_audit["issues"][:8]]
        sys_prompt = (
            "You are a concise human editor. Rewrite the text so it reads like a real software engineer wrote it directly. "
            "Fix every flagged phrase below. Keep every real project name, metric, link, and technical fact unchanged. "
            "Never invent experience, never add generic praise, never use em-dash spam or trailing '-ing' clauses. "
            "Return JSON: {\"rewritten_text\": \"...\"}."
        )
        user_prompt = (
            f"Text type: {kind}\n"
            f"Flagged issues to fix:\n" + "\n".join(flagged) + "\n"
            + (f"Extra rules: {extra_constraints}\n" if extra_constraints else "")
            + f"\nOriginal text:\n{best_text}"
        )
        try:
            res = llm.ask(sys_prompt, user_prompt, REWRITE_SCHEMA, max_tokens=min(700, max(220, len(best_text) // 2 + 180)), temperature=0.3)
            cand = deterministic_cleanup(str(res.get("rewritten_text") or ""), kind=kind)
            if not cand or len(cand) < max(15, int(len(best_text) * 0.35)):
                break
            rewrites_used += 1
            cand_audit = lint_human_text(cand, kind=kind, profile=profile, qa_bank=qa_bank)
            if cand_audit["score"] > best_audit["score"] or (cand_audit["ok"] and not best_audit["ok"]):
                best_text = cand
                best_audit = cand_audit
            if best_audit["ok"]:
                break
        except Exception:
            break

    return {
        "text": best_text,
        "score": best_audit["score"],
        "ok": best_audit["ok"],
        "issues": best_audit["issues"],
        "rewrites": rewrites_used,
    }
