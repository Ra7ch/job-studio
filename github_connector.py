"""GitHub Portfolio Connector: fetch public repositories, read selected READMEs & stacks,
and merge them into the candidate profile so local LLMs deeply understand real repos
before scoring jobs, tailoring CVs, or answering application questions.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from llm_client import LLM
from profile_store import default_criteria, load_profile, parse_env_file, save_profile

GITHUB_API = "https://api.github.com"


def _github_api_base() -> str:
    return (os.getenv("GITHUB_API_URL") or GITHUB_API).rstrip("/")


def _resolve_github_token(token: str = "") -> str:
    t = (token or os.getenv("GITHUB_TOKEN", "")).strip()
    if t:
        return t
    return str(parse_env_file().get("GITHUB_TOKEN") or "").strip()

REPO_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "highlights": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "highlights"],
}


def parse_github_username(raw_input: str) -> str:
    """Extract a valid GitHub username from a handle, URL, or owner/repo string."""
    s = (raw_input or "").strip()
    if not s:
        return ""
    s = s.lstrip("@")
    if "github.com" in s.lower():
        if not s.lower().startswith(("http://", "https://")):
            s = "https://" + s
        parsed = urllib.parse.urlparse(s)
        parts = [p for p in parsed.path.split("/") if p]
        cand = parts[0] if parts else ""
    else:
        cand = s.split("/")[0].strip()
    cand = re.sub(r"[^a-zA-Z0-9-]", "", cand)
    if not cand or len(cand) > 39 or cand.lower() in ("features", "explore", "topics", "orgs", "settings", "login"):
        return ""
    return cand


def _github_get_json(url: str, token: str = "", timeout: int = 12) -> Any:
    tok = _resolve_github_token(token)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "local-browser-agent-github-connector/1.0",
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        if exc.code == 404:
            raise ValueError("GitHub user or repository not found (check the username and make sure repos are public).") from exc
        if exc.code == 403 and "rate limit" in body.lower():
            raise ValueError("GitHub API rate limit reached. Set GITHUB_TOKEN in .env or try again shortly.") from exc
        raise ValueError(f"GitHub API HTTP {exc.code}: {body or exc.reason}") from exc
    except Exception as exc:
        raise ValueError(f"GitHub network error: {exc}") from exc


def _github_get_text(url: str, token: str = "", accept: str = "application/vnd.github.raw+json", timeout: int = 10) -> str:
    tok = _resolve_github_token(token)
    headers = {
        "Accept": accept,
        "User-Agent": "local-browser-agent-github-connector/1.0",
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_github_repos(
    username_or_url: str,
    token: str = "",
    include_forks: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """Fetch GitHub profile metadata and repositories (including private repos when authenticated)."""
    username = parse_github_username(username_or_url)
    if not username:
        raise ValueError("Please enter a valid GitHub username or profile URL (e.g. https://github.com/username).")

    api = _github_api_base()
    tok = _resolve_github_token(token)
    per_page = min(100, max(30, limit))
    include_private = False
    private_error = ""
    user_raw: dict[str, Any] = {}
    repos_raw: Any = None

    if tok:
        me_login = ""
        try:
            me = _github_get_json(f"{api}/user", token=tok, timeout=8)
            if isinstance(me, dict):
                me_login = str(me.get("login") or "").strip()
                if me_login.lower() == username.lower():
                    user_raw = me
        except Exception as exc:
            private_error = str(exc)

        if not me_login or me_login.lower() == username.lower():
            try:
                auth_repos = _github_get_json(
                    f"{api}/user/repos?affiliation=owner,collaborator,organization_member&visibility=all&sort=pushed&direction=desc&per_page={per_page}",
                    token=tok,
                )
                if isinstance(auth_repos, list):
                    # Filter by matching owner only if /user couldn't identify login cleanly
                    if not me_login:
                        repos_raw = [
                            r for r in auth_repos
                            if isinstance(r, dict) and str((r.get("owner") or {}).get("login") or "").lower() == username.lower()
                        ] or auth_repos
                    else:
                        repos_raw = auth_repos
                    include_private = True
                    private_error = ""
            except Exception as exc:
                private_error = str(exc)
        else:
            private_error = f"GITHUB_TOKEN belongs to @{me_login}, not @{username}"

    if not user_raw:
        user_raw = _github_get_json(f"{api}/users/{urllib.parse.quote(username)}", token=tok)

    if repos_raw is None:
        repos_raw = _github_get_json(
            f"{api}/users/{urllib.parse.quote(username)}/repos?sort=pushed&direction=desc&per_page={per_page}",
            token=tok,
        )

    repos: list[dict[str, Any]] = []
    for r in repos_raw if isinstance(repos_raw, list) else []:
        if not isinstance(r, dict) or r.get("archived"):
            continue
        is_fork = bool(r.get("fork"))
        if is_fork and not include_forks:
            continue
        repos.append(
            {
                "name": str(r.get("name") or ""),
                "full_name": str(r.get("full_name") or ""),
                "html_url": str(r.get("html_url") or ""),
                "description": str(r.get("description") or "").strip(),
                "language": str(r.get("language") or "").strip(),
                "topics": [str(t) for t in (r.get("topics") or [])[:8] if str(t).strip()],
                "stargazers_count": int(r.get("stargazers_count") or 0),
                "forks_count": int(r.get("forks_count") or 0),
                "fork": is_fork,
                "private": bool(r.get("private")),
                "pushed_at": str(r.get("pushed_at") or "")[:10],
                "default_branch": str(r.get("default_branch") or "main"),
            }
        )

    # Sort primarily by non-empty description + stars + recent push so real portfolio repos rise to top
    repos.sort(
        key=lambda x: (
            1 if x["description"] else 0,
            x["stargazers_count"],
            x["pushed_at"],
        ),
        reverse=True,
    )

    prof = load_profile()
    return {
        "ok": True,
        "username": username,
        "token_present": bool(tok),
        "private_repos_loaded": include_private,
        "private_error": private_error,
        "user": {
            "login": str(user_raw.get("login") or username),
            "name": str(user_raw.get("name") or "").strip(),
            "bio": str(user_raw.get("bio") or "").strip(),
            "blog": str(user_raw.get("blog") or "").strip(),
            "location": str(user_raw.get("location") or "").strip(),
            "html_url": str(user_raw.get("html_url") or f"https://github.com/{username}"),
            "public_repos": int(user_raw.get("public_repos") or len(repos)),
        },
        "repos": repos[:limit],
        "selected": list(prof.get("github_repos_selected") or []),
    }


def _clean_readme_markdown(raw_md: str, max_chars: int = 2400) -> str:
    """Strip badges, HTML tags, code blocks, and noisy markdown formatting while preserving real project prose."""
    txt = (raw_md or "")
    # Remove fenced code blocks (often huge setup scripts or ASCII trees)
    txt = re.sub(r"```[\s\S]*?```", " ", txt)
    # Remove HTML tags & comments
    txt = re.sub(r"<!--[\s\S]*?-->", " ", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    # Remove image badges [![...](...) ](...) and ![...](...)
    txt = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", txt)
    # Convert markdown links [label](url) -> label
    txt = re.sub(r"\[([^\]]+)\]\((?:https?://|#)[^)]*\)", r"\1", txt)
    cleaned_lines: list[str] = []
    for ln in txt.splitlines():
        s = ln.strip().lstrip("#>*•- ").strip()
        s = re.sub(r"[`*]+", "", s)
        if not s or len(s) < 6:
            continue
        if re.match(r"^(table of contents|license|contributing|acknowledg|badges?)\b", s, re.I):
            continue
        cleaned_lines.append(s)
    return "\n".join(cleaned_lines)[:max_chars]


def fetch_repo_readme_summary(full_name: str, default_branch: str = "main", token: str = "") -> str:
    """Fetch and sanitize a GitHub repository README."""
    if not full_name or "/" not in full_name:
        return ""
    api = _github_api_base()
    try:
        raw = _github_get_text(f"{api}/repos/{full_name}/readme", token=token)
        return _clean_readme_markdown(raw)
    except Exception:
        for branch in dict.fromkeys([default_branch or "main", "main", "master"]):
            for fname in ("README.md", "readme.md", "README.rst"):
                try:
                    raw = _github_get_text(
                        f"{api}/repos/{full_name}/contents/{urllib.parse.quote(fname)}?ref={urllib.parse.quote(branch)}",
                        token=token,
                    )
                    if raw.strip():
                        return _clean_readme_markdown(raw)
                except Exception:
                    try:
                        raw = _github_get_text(
                            f"https://raw.githubusercontent.com/{full_name}/{branch}/{fname}",
                            token=token,
                            accept="text/plain",
                        )
                        if raw.strip():
                            return _clean_readme_markdown(raw)
                    except Exception:
                        continue
    return ""


def _deterministic_repo_bullets(repo: dict[str, Any], readme_text: str) -> list[str]:
    bullets: list[str] = []
    desc = str(repo.get("description") or "").strip()
    if desc:
        bullets.append(desc[:200])
    for ln in (readme_text or "").splitlines():
        clean = ln.strip()
        if len(clean) < 22:
            continue
        if desc and clean.lower() in desc.lower():
            continue
        if re.match(r"^(npm|pip|git clone|docker compose|cd |python |make )", clean, re.I):
            continue
        bullets.append(clean[:200])
        if len(bullets) >= 3:
            break
    if not bullets and repo.get("language"):
        bullets.append(f"Built with {repo['language']} ({repo.get('html_url', '')}).")
    return bullets[:3]


_KNOWN_MANIFESTS = {
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "go.mod",
    "cargo.toml",
    "pom.xml",
    "dockerfile",
    "docker-compose.yml",
    "compose.yml",
}


def fetch_repo_manifest_insights(full_name: str, default_branch: str = "main", token: str = "") -> dict[str, Any]:
    """Inspect repo root manifests (package.json, pyproject.toml, requirements.txt, Dockerfile, go.mod, Cargo.toml)
    without cloning, returning discovered frameworks/libs and clean architectural hints.
    """
    libs: list[str] = []
    notes: list[str] = []
    if not full_name or "/" not in full_name:
        return {"libs": [], "notes": []}
    api = _github_api_base()
    try:
        entries = _github_get_json(f"{api}/repos/{full_name}/contents", token=token, timeout=8)
    except Exception:
        return {"libs": [], "notes": []}
    if not isinstance(entries, list):
        return {"libs": [], "notes": []}

    root_files = {str(e.get("name") or "").lower(): str(e.get("name") or "") for e in entries if isinstance(e, dict) and e.get("type") == "file"}
    chosen = [orig for low, orig in root_files.items() if low in _KNOWN_MANIFESTS][:3]
    for fname in chosen:
        try:
            raw = _github_get_text(
                f"{api}/repos/{full_name}/contents/{urllib.parse.quote(fname)}?ref={urllib.parse.quote(default_branch or 'main')}",
                token=token,
                timeout=8,
            )[:6000]
        except Exception:
            try:
                raw = _github_get_text(
                    f"https://raw.githubusercontent.com/{full_name}/{default_branch or 'main'}/{urllib.parse.quote(fname)}",
                    token=token,
                    accept="text/plain",
                    timeout=8,
                )[:6000]
            except Exception:
                continue
        low = fname.lower()
        if low == "package.json":
            try:
                pkg = json.loads(raw)
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                top_deps = [d for d in deps.keys() if not d.startswith("@types/")][:6]
                libs.extend(top_deps)
                if top_deps:
                    notes.append(f"Node/JS stack ({fname}): {', '.join(top_deps)}")
            except Exception:
                pass
        elif low in ("requirements.txt", "pyproject.toml"):
            if low == "pyproject.toml":
                m_deps = re.search(r"dependencies\s*=\s*\[([\s\S]*?)\]", raw)
                dep_blob = m_deps.group(1) if m_deps else ""
                pkgs = re.findall(r'["\']([a-zA-Z0-9][a-zA-Z0-9._-]{1,35})(?:\[[^\]]*\])?(?:[=<>!~;,\s\'"]|$)', dep_blob)
            else:
                pkgs = re.findall(r"^([a-zA-Z0-9][a-zA-Z0-9._-]{1,35})(?:[=<>!~\[]|\s*$)", raw, re.M)
            clean_pkgs = [p for p in dict.fromkeys(pkgs) if p.lower() not in ("python", "pip", "setuptools", "wheel")][:6]
            libs.extend(clean_pkgs)
            if clean_pkgs:
                notes.append(f"Python dependencies ({fname}): {', '.join(clean_pkgs)}")
        elif low == "go.mod":
            mods = [m.split("/")[-1] for m in re.findall(r"^\s*([^\s]+)\s+v\d", raw, re.M)][:5]
            libs.extend(mods)
            if mods:
                notes.append(f"Go modules: {', '.join(mods)}")
        elif low == "cargo.toml":
            crates = re.findall(r"^([a-zA-Z0-9_-]{2,30})\s*=", raw, re.M)
            clean_crates = [c for c in crates if c not in ("name", "version", "edition", "authors", "description", "license")][:5]
            libs.extend(clean_crates)
            if clean_crates:
                notes.append(f"Rust crates: {', '.join(clean_crates)}")
        elif "docker" in low or "compose" in low:
            libs.append("Docker")
            imgs = re.findall(r"^\s*(?:FROM|image:)\s+([^\s#]+)", raw, re.M | re.I)[:4]
            if imgs:
                notes.append(f"Container setup ({fname}): {', '.join(imgs)}")

    dedup_libs = [x for x in dict.fromkeys(libs) if x][:10]
    return {"libs": dedup_libs, "notes": notes[:3]}


def import_selected_github_repos(
    username_or_url: str,
    selected_repos: list[str],
    token: str = "",
    llm: LLM | None = None,
    include_forks: bool = False,
) -> dict[str, Any]:
    """Read selected GitHub repositories (languages + READMEs) and merge them into profile.json."""
    wanted = [str(r).strip() for r in (selected_repos or []) if str(r).strip()]
    if not wanted:
        raise ValueError("Select at least one GitHub repository to import.")

    fetched = fetch_github_repos(username_or_url, token=token, include_forks=include_forks, limit=60)
    username = fetched["username"]
    user_info = fetched["user"]
    by_name = {r["name"].lower(): r for r in fetched["repos"]}
    by_full = {r["full_name"].lower(): r for r in fetched["repos"]}

    chosen_metas: list[dict[str, Any]] = []
    for item in wanted[:12]:
        low = item.lower()
        meta = by_full.get(low) or by_name.get(low)
        if meta:
            chosen_metas.append(meta)
        else:
            full = item if "/" in item else f"{username}/{item}"
            try:
                raw_r = _github_get_json(f"{_github_api_base()}/repos/{full}", token=token)
                chosen_metas.append(
                    {
                        "name": str(raw_r.get("name") or item.split("/")[-1]),
                        "full_name": str(raw_r.get("full_name") or full),
                        "html_url": str(raw_r.get("html_url") or f"https://github.com/{full}"),
                        "description": str(raw_r.get("description") or "").strip(),
                        "language": str(raw_r.get("language") or "").strip(),
                        "topics": [str(t) for t in (raw_r.get("topics") or [])[:8]],
                        "stargazers_count": int(raw_r.get("stargazers_count") or 0),
                        "default_branch": str(raw_r.get("default_branch") or "main"),
                    }
                )
            except Exception:
                continue

    if not chosen_metas:
        raise ValueError("None of the selected repositories could be resolved from GitHub.")

    imported_projects: list[dict[str, Any]] = []
    discovered_skills: list[str] = []

    for meta in chosen_metas:
        full_name = meta["full_name"]
        langs: list[str] = []
        try:
            lang_map = _github_get_json(f"{_github_api_base()}/repos/{full_name}/languages", token=token)
            if isinstance(lang_map, dict):
                langs = [str(k) for k in list(lang_map.keys())[:4] if str(k).strip()]
        except Exception:
            pass
        if not langs and meta.get("language"):
            langs = [meta["language"]]

        topics = [t for t in (meta.get("topics") or []) if t.lower() not in {x.lower() for x in langs}][:4]
        readme = fetch_repo_readme_summary(full_name, default_branch=meta.get("default_branch", "main"), token=token)
        # Fallback / supplement with root manifest inspection when README is brief or misses framework deps
        manifest_info = {"libs": [], "notes": []}
        if len(readme) < 350 or not topics:
            manifest_info = fetch_repo_manifest_insights(full_name, default_branch=meta.get("default_branch", "main"), token=token)

        stack_items = langs + topics + [lb for lb in manifest_info["libs"] if lb.lower() not in {x.lower() for x in (langs + topics)}][:4]
        for sk in stack_items:
            if sk and sk.lower() not in {x.lower() for x in discovered_skills}:
                discovered_skills.append(sk)

        bullets = _deterministic_repo_bullets(meta, readme)
        if manifest_info["notes"] and len(bullets) < 3:
            for nt in manifest_info["notes"]:
                if nt not in bullets and len(bullets) < 3:
                    bullets.append(nt[:200])

        extra_manifest_ctx = ("\n" + "\n".join(manifest_info["notes"])) if manifest_info["notes"] else ""
        if llm is not None and (readme or meta.get("description") or manifest_info["notes"]):
            try:
                res = llm.ask(
                    system="Summarize this real GitHub repository truthfully as JSON: {\"summary\":\"...\",\"highlights\":[\"...\",\"...\"]}.",
                    user=(
                        f"REPO: {meta['name']} ({full_name})\n"
                        f"DESCRIPTION: {meta.get('description', '')}\n"
                        f"STACK: {', '.join(stack_items)}\n"
                        f"README EXCERPT:\n{readme[:1400]}{extra_manifest_ctx}\n\n"
                        "Rules: State ONLY real features, architecture, and stack from the text above. Write 2 concise engineering bullets (<140 chars each)."
                    ),
                    schema=REPO_SUMMARY_SCHEMA,
                    max_tokens=240,
                    temperature=0.1,
                )
                llm_bullets = [str(b).strip() for b in (res.get("highlights") or []) if len(str(b).strip()) >= 12][:3]
                if llm_bullets:
                    bullets = llm_bullets
            except Exception:
                pass

        slug = re.sub(r"[^a-z0-9]+", "_", meta["name"].lower()).strip("_") or "repo"
        dates_str = meta.get("pushed_at", "")[:4]
        imported_projects.append(
            {
                "id": f"gh_{slug}",
                "title": f"{meta['name']} (GitHub)",
                "stack": " · ".join(stack_items[:5]),
                "dates": dates_str,
                "url": meta["html_url"],
                "source": "github",
                "bullets": bullets,
            }
        )

    existing = load_profile()
    merged = dict(existing)

    # Preserve non-GitHub projects first, replace older imported gh_* entries cleanly
    base_entries = [
        p for p in (existing.get("projects_and_experience") or [])
        if isinstance(p, dict) and not str(p.get("id") or "").startswith("gh_") and p.get("source") != "github"
    ]
    seen_titles = {str(p.get("title") or "").strip().lower() for p in base_entries}
    new_gh_for_combined = [p for p in imported_projects if p["title"].strip().lower() not in seen_titles]
    merged["projects_and_experience"] = (base_entries + new_gh_for_combined)[:14]
    merged["github_projects"] = imported_projects
    merged["github_repos_selected"] = [m["name"] for m in chosen_metas]

    # Fill missing identity/links cleanly without overwriting user-edited values
    links = dict(existing.get("links") or {})
    if not links.get("github"):
        links["github"] = user_info.get("html_url") or f"https://github.com/{username}"
    if not links.get("portfolio") and user_info.get("blog"):
        blog = user_info["blog"]
        links["portfolio"] = blog if blog.startswith(("http://", "https://")) else f"https://{blog}"
    merged["links"] = links

    if not merged.get("full_name") and user_info.get("name"):
        merged["full_name"] = user_info["name"]
    if not merged.get("location") and user_info.get("location"):
        merged["location"] = user_info["location"]
    if not merged.get("summary") and user_info.get("bio"):
        merged["summary"] = user_info["bio"]

    cur_skills = list(existing.get("skills") or [])
    cur_low = {str(s).lower() for s in cur_skills}
    for sk in discovered_skills:
        if sk.lower() not in cur_low and len(cur_skills) < 55:
            cur_skills.append(sk)
            cur_low.add(sk.lower())
    merged["skills"] = cur_skills

    crit = dict(existing.get("criteria") or default_criteria())
    must_any = list(crit.get("must_match_any") or [])
    must_low = {str(s).lower() for s in must_any}
    for sk in discovered_skills:
        if len(sk) >= 2 and sk.lower() not in must_low and len(must_any) < 35:
            must_any.append(sk.lower())
            must_low.add(sk.lower())
    crit["must_match_any"] = must_any
    merged["criteria"] = crit

    saved = save_profile(merged)
    return {
        "ok": True,
        "username": username,
        "imported_count": len(imported_projects),
        "imported_projects": imported_projects,
        "skills_added": discovered_skills,
        "profile": saved,
    }
