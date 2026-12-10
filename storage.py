"""Zero-dependency SQLite job pipeline store (<DATA_DIR>/jobs.db).

Replaces ad-hoc flat lists with:
- Cross-source deduplication (normalized company + title + URL).
- Complete eligibility audit trail (why every job was kept or rejected).
- Application lifecycle tracking: new -> queued -> drafted / ready_to_submit -> submitted -> followup_due -> replied.
- Outreach log + daily pacing counters + ATS/Humanize audit scores.
- Seamless one-time migration from legacy leads.json.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from profile_store import get_data_dir

_DB_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_utc_prefix() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def normalize_token(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def extract_domain(url_or_email: str) -> str:
    raw = (url_or_email or "").strip().lower()
    if not raw:
        return ""
    if "@" in raw and "://" not in raw:
        return raw.split("@", 1)[-1].strip()
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = urllib.parse.urlparse(raw).netloc.lower()
    except Exception:
        host = ""
    host = re.sub(r"^www\.", "", host)
    return host.split(":")[0]


def make_dedupe_key(company: str, title: str, url: str = "") -> str:
    c = normalize_token(company)[:40]
    t = normalize_token(title)[:60]
    if c and t:
        return f"{c}::{t}"
    if url:
        clean = re.sub(r"[?#].*$", "", url.strip().lower()).rstrip("/")
        return f"url::{clean[:140]}"
    return f"id::{uuid.uuid4().hex[:12]}"


def get_db_path(data_dir: Path | str | None = None) -> Path:
    base = Path(data_dir) if data_dir else get_data_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base / "jobs.db"


class JobStore:
    """Thread-safe SQLite store for jobs, outreach logs, and hunt runs."""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._migrate_legacy_leads()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=20, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with _DB_LOCK:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        dedupe_key TEXT UNIQUE NOT NULL,
                        company TEXT NOT NULL DEFAULT '',
                        domain TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        url TEXT NOT NULL DEFAULT '',
                        apply_url TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT '',
                        location_raw TEXT NOT NULL DEFAULT '',
                        salary_raw TEXT NOT NULL DEFAULT '',
                        seniority TEXT NOT NULL DEFAULT '',
                        description TEXT NOT NULL DEFAULT '',
                        fit_score INTEGER NOT NULL DEFAULT 0,
                        fit_reason TEXT NOT NULL DEFAULT '',
                        eligibility_status TEXT NOT NULL DEFAULT 'pending',
                        rejection_reason TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'new',
                        emails_json TEXT NOT NULL DEFAULT '[]',
                        tailored_cv_path TEXT NOT NULL DEFAULT '',
                        cover_letter_path TEXT NOT NULL DEFAULT '',
                        ats_score_pct REAL NOT NULL DEFAULT 0.0,
                        humanize_score INTEGER NOT NULL DEFAULT 0,
                        notes TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        submitted_at TEXT NOT NULL DEFAULT '',
                        followup_count INTEGER NOT NULL DEFAULT 0,
                        last_followup_at TEXT NOT NULL DEFAULT ''
                    );

                    CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
                    CREATE INDEX IF NOT EXISTS idx_jobs_domain ON jobs(domain);
                    CREATE INDEX IF NOT EXISTS idx_jobs_url ON jobs(url);

                    CREATE TABLE IF NOT EXISTS outreach_log (
                        id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL DEFAULT '',
                        company TEXT NOT NULL DEFAULT '',
                        to_email TEXT NOT NULL,
                        domain TEXT NOT NULL,
                        subject TEXT NOT NULL DEFAULT '',
                        outreach_type TEXT NOT NULL DEFAULT 'direct_apply',
                        mx_verified INTEGER NOT NULL DEFAULT 0,
                        humanize_score INTEGER NOT NULL DEFAULT 0,
                        attachments_json TEXT NOT NULL DEFAULT '[]',
                        result_text TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_outreach_domain ON outreach_log(domain);
                    CREATE INDEX IF NOT EXISTS idx_outreach_created ON outreach_log(created_at);

                    CREATE TABLE IF NOT EXISTS runs (
                        id TEXT PRIMARY KEY,
                        started_at TEXT NOT NULL,
                        finished_at TEXT NOT NULL DEFAULT '',
                        model_mode TEXT NOT NULL DEFAULT '',
                        struct_model TEXT NOT NULL DEFAULT '',
                        writer_model TEXT NOT NULL DEFAULT '',
                        sources_json TEXT NOT NULL DEFAULT '[]',
                        collected_count INTEGER NOT NULL DEFAULT 0,
                        eligible_count INTEGER NOT NULL DEFAULT 0,
                        matched_count INTEGER NOT NULL DEFAULT 0,
                        forms_filled INTEGER NOT NULL DEFAULT 0,
                        drafts_created INTEGER NOT NULL DEFAULT 0,
                        summary TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def _migrate_legacy_leads(self) -> None:
        legacy = self.db_path.parent / "leads.json"
        if not legacy.is_file():
            return
        with _DB_LOCK:
            conn = self._connect()
            try:
                cnt = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                if cnt > 0:
                    return
            finally:
                conn.close()
        try:
            items = json.loads(legacy.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return
            for it in items:
                if not isinstance(it, dict):
                    continue
                self.upsert_job(
                    {
                        "company": it.get("company") or "",
                        "title": it.get("role") or it.get("title") or "",
                        "url": it.get("url") or "",
                        "apply_url": it.get("apply_url") or it.get("url") or "",
                        "source": it.get("source") or "legacy",
                        "location_raw": it.get("location") or "",
                        "fit_score": int(it.get("score") or it.get("fit_score") or 0),
                        "fit_reason": it.get("reason") or it.get("fit_reason") or "",
                        "status": it.get("status") or "queued",
                        "eligibility_status": "eligible",
                        "emails": it.get("emails") or [],
                        "notes": it.get("notes") or "",
                    }
                )
        except Exception:
            pass

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["emails"] = json.loads(d.get("emails_json") or "[]")
        except Exception:
            d["emails"] = []
        d["role"] = d.get("title", "")
        d["score"] = d.get("fit_score", 0)
        return d

    def upsert_job(self, job: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert or merge a job posting. Returns (job_dict, is_new)."""
        company = str(job.get("company") or "").strip()
        title = str(job.get("title") or job.get("role") or "").strip()
        url = str(job.get("url") or "").strip()
        apply_url = str(job.get("apply_url") or url).strip()
        dkey = make_dedupe_key(company, title, url)
        domain = str(job.get("domain") or extract_domain(apply_url) or extract_domain(url)).strip().lower()
        now = _utc_now_iso()

        emails = job.get("emails")
        if isinstance(emails, str):
            emails = [e.strip() for e in emails.split(",") if e.strip()]
        emails_list = sorted({str(e).strip().lower() for e in (emails or []) if "@" in str(e)})

        with _DB_LOCK:
            conn = self._connect()
            try:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE dedupe_key = ? OR (url != '' AND url = ?) LIMIT 1",
                    (dkey, url),
                ).fetchone()
                if existing:
                    ex = self._row_to_dict(existing)
                    merged_emails = sorted(set(ex["emails"]) | set(emails_list))
                    # Preserve richer existing fields while updating new metadata
                    new_desc = str(job.get("description") or "")
                    desc = new_desc if len(new_desc) > len(ex.get("description") or "") else ex.get("description", "")
                    new_score = int(job.get("fit_score") or job.get("score") or ex.get("fit_score") or 0)
                    new_reason = str(job.get("fit_reason") or job.get("reason") or ex.get("fit_reason") or "")
                    new_elig = str(job.get("eligibility_status") or ex.get("eligibility_status") or "pending")
                    new_rej = str(job.get("rejection_reason") or ex.get("rejection_reason") or "")
                    # Never downgrade an already-processed job back to 'new' or 'filtered_out'
                    rank = {
                        "new": 0,
                        "filtered_out": 1,
                        "queued": 2,
                        "drafted": 3,
                        "ready_to_submit": 4,
                        "submitted": 5,
                        "followup_due": 6,
                        "replied": 7,
                        "archived": 8,
                    }
                    ex_status = ex.get("status", "new")
                    cand_status = str(job.get("status") or ex_status)
                    final_status = cand_status if rank.get(cand_status, 0) >= rank.get(ex_status, 0) else ex_status

                    conn.execute(
                        """
                        UPDATE jobs SET
                            domain = CASE WHEN ? != '' THEN ? ELSE domain END,
                            apply_url = CASE WHEN ? != '' THEN ? ELSE apply_url END,
                            location_raw = CASE WHEN ? != '' THEN ? ELSE location_raw END,
                            salary_raw = CASE WHEN ? != '' THEN ? ELSE salary_raw END,
                            seniority = CASE WHEN ? != '' THEN ? ELSE seniority END,
                            description = ?,
                            fit_score = ?,
                            fit_reason = ?,
                            eligibility_status = ?,
                            rejection_reason = ?,
                            status = ?,
                            emails_json = ?,
                            tailored_cv_path = CASE WHEN ? != '' THEN ? ELSE tailored_cv_path END,
                            cover_letter_path = CASE WHEN ? != '' THEN ? ELSE cover_letter_path END,
                            ats_score_pct = CASE WHEN ? > 0 THEN ? ELSE ats_score_pct END,
                            humanize_score = CASE WHEN ? > 0 THEN ? ELSE humanize_score END,
                            notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            domain, domain,
                            apply_url, apply_url,
                            str(job.get("location_raw") or ""), str(job.get("location_raw") or ""),
                            str(job.get("salary_raw") or ""), str(job.get("salary_raw") or ""),
                            str(job.get("seniority") or ""), str(job.get("seniority") or ""),
                            desc,
                            new_score,
                            new_reason,
                            new_elig,
                            new_rej,
                            final_status,
                            json.dumps(merged_emails),
                            str(job.get("tailored_cv_path") or ""), str(job.get("tailored_cv_path") or ""),
                            str(job.get("cover_letter_path") or ""), str(job.get("cover_letter_path") or ""),
                            float(job.get("ats_score_pct") or 0.0), float(job.get("ats_score_pct") or 0.0),
                            int(job.get("humanize_score") or 0), int(job.get("humanize_score") or 0),
                            str(job.get("notes") or ""), str(job.get("notes") or ""),
                            now,
                            ex["id"],
                        ),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (ex["id"],)).fetchone()
                    return self._row_to_dict(row), False

                jid = str(job.get("id") or uuid.uuid4().hex[:12])
                conn.execute(
                    """
                    INSERT INTO jobs (
                        id, dedupe_key, company, domain, title, url, apply_url, source,
                        location_raw, salary_raw, seniority, description,
                        fit_score, fit_reason, eligibility_status, rejection_reason,
                        status, emails_json, tailored_cv_path, cover_letter_path,
                        ats_score_pct, humanize_score, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        jid,
                        dkey,
                        company,
                        domain,
                        title,
                        url,
                        apply_url,
                        str(job.get("source") or ""),
                        str(job.get("location_raw") or ""),
                        str(job.get("salary_raw") or ""),
                        str(job.get("seniority") or ""),
                        str(job.get("description") or ""),
                        int(job.get("fit_score") or job.get("score") or 0),
                        str(job.get("fit_reason") or job.get("reason") or ""),
                        str(job.get("eligibility_status") or "pending"),
                        str(job.get("rejection_reason") or ""),
                        str(job.get("status") or "new"),
                        json.dumps(emails_list),
                        str(job.get("tailored_cv_path") or ""),
                        str(job.get("cover_letter_path") or ""),
                        float(job.get("ats_score_pct") or 0.0),
                        int(job.get("humanize_score") or 0),
                        str(job.get("notes") or ""),
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
                return self._row_to_dict(row), True
            finally:
                conn.close()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with _DB_LOCK:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return self._row_to_dict(row) if row else None
            finally:
                conn.close()

    def list_jobs(
        self,
        status: str = "",
        include_rejected: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with _DB_LOCK:
            conn = self._connect()
            try:
                clauses: list[str] = []
                params: list[Any] = []
                if status:
                    clauses.append("status = ?")
                    params.append(status)
                elif not include_rejected:
                    clauses.append("status != 'filtered_out'")
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                sql = f"SELECT * FROM jobs {where} ORDER BY fit_score DESC, updated_at DESC LIMIT ?"
                params.append(int(limit))
                rows = conn.execute(sql, params).fetchall()
                return [self._row_to_dict(r) for r in rows]
            finally:
                conn.close()

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "apply_url",
            "domain",
            "fit_score",
            "fit_reason",
            "eligibility_status",
            "rejection_reason",
            "status",
            "emails_json",
            "tailored_cv_path",
            "cover_letter_path",
            "ats_score_pct",
            "humanize_score",
            "notes",
            "submitted_at",
            "followup_count",
            "last_followup_at",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k == "emails" and isinstance(v, list):
                updates["emails_json"] = json.dumps(sorted({str(e).strip().lower() for e in v if "@" in str(e)}))
            elif k in allowed:
                updates[k] = v
        if not updates:
            return self.get_job(job_id)
        if updates.get("status") == "submitted" and "submitted_at" not in updates:
            updates["submitted_at"] = _utc_now_iso()
        updates["updated_at"] = _utc_now_iso()

        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [job_id]
        with _DB_LOCK:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", params)
                conn.commit()
                row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                return self._row_to_dict(row) if row else None
            finally:
                conn.close()

    def record_outreach(
        self,
        to_email: str,
        subject: str,
        company: str = "",
        job_id: str = "",
        outreach_type: str = "direct_apply",
        mx_verified: bool = True,
        humanize_score: int = 100,
        attachments: list[str] | None = None,
        result_text: str = "",
    ) -> str:
        oid = uuid.uuid4().hex[:12]
        dom = extract_domain(to_email)
        with _DB_LOCK:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO outreach_log (
                        id, job_id, company, to_email, domain, subject, outreach_type,
                        mx_verified, humanize_score, attachments_json, result_text, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        oid,
                        job_id,
                        company,
                        to_email.strip().lower(),
                        dom,
                        subject,
                        outreach_type,
                        1 if mx_verified else 0,
                        int(humanize_score),
                        json.dumps(attachments or []),
                        result_text[:400],
                        _utc_now_iso(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return oid

    def count_outreach_today(self) -> int:
        prefix = _today_utc_prefix() + "%"
        with _DB_LOCK:
            conn = self._connect()
            try:
                return int(conn.execute("SELECT COUNT(*) FROM outreach_log WHERE created_at LIKE ?", (prefix,)).fetchone()[0])
            finally:
                conn.close()

    def has_contacted_domain(self, email_or_domain: str) -> bool:
        dom = extract_domain(email_or_domain)
        if not dom:
            return False
        public_webmail = {"gmail.com", "pm.me", "proton.me", "protonmail.com", "outlook.com", "hotmail.com", "yahoo.com"}
        with _DB_LOCK:
            conn = self._connect()
            try:
                if dom in public_webmail:
                    row = conn.execute("SELECT 1 FROM outreach_log WHERE to_email = ? LIMIT 1", (email_or_domain.strip().lower(),)).fetchone()
                else:
                    row = conn.execute("SELECT 1 FROM outreach_log WHERE domain = ? LIMIT 1", (dom,)).fetchone()
                return row is not None
            finally:
                conn.close()

    def list_outreach(self, limit: int = 50) -> list[dict[str, Any]]:
        with _DB_LOCK:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM outreach_log ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def get_followups_due(self, min_days: int = 5, max_followups: int = 2) -> list[dict[str, Any]]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=min_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with _DB_LOCK:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status IN ('submitted', 'drafted', 'followup_due')
                      AND followup_count < ?
                      AND emails_json != '[]'
                      AND (
                        (submitted_at != '' AND submitted_at <= ?)
                        OR (submitted_at = '' AND updated_at <= ?)
                      )
                      AND (last_followup_at = '' OR last_followup_at <= ?)
                    ORDER BY updated_at ASC
                    LIMIT 30
                    """,
                    (int(max_followups), cutoff, cutoff, cutoff),
                ).fetchall()
                return [self._row_to_dict(r) for r in rows]
            finally:
                conn.close()

    def start_run(self, model_mode: str, struct_model: str, writer_model: str, sources: list[str]) -> str:
        rid = uuid.uuid4().hex[:12]
        with _DB_LOCK:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO runs (id, started_at, model_mode, struct_model, writer_model, sources_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (rid, _utc_now_iso(), model_mode, struct_model, writer_model, json.dumps(sources)),
                )
                conn.commit()
            finally:
                conn.close()
        return rid

    def finish_run(self, run_id: str, **metrics: Any) -> None:
        allowed = {"collected_count", "eligible_count", "matched_count", "forms_filled", "drafts_created", "summary"}
        upd = {k: v for k, v in metrics.items() if k in allowed}
        upd["finished_at"] = _utc_now_iso()
        cols = ", ".join(f"{k} = ?" for k in upd)
        with _DB_LOCK:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE runs SET {cols} WHERE id = ?", list(upd.values()) + [run_id])
                conn.commit()
            finally:
                conn.close()

    def get_stats(self) -> dict[str, Any]:
        with _DB_LOCK:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT status, COUNT(*) as c FROM jobs GROUP BY status").fetchall()
                by_status = {r["status"]: int(r["c"]) for r in rows}
                total = sum(by_status.values())
                today_outreach = int(
                    conn.execute("SELECT COUNT(*) FROM outreach_log WHERE created_at LIKE ?", (_today_utc_prefix() + "%",)).fetchone()[0]
                )
                total_outreach = int(conn.execute("SELECT COUNT(*) FROM outreach_log").fetchone()[0])
                last_run = conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
                return {
                    "total_jobs": total,
                    "by_status": by_status,
                    "outreach_today": today_outreach,
                    "outreach_total": total_outreach,
                    "last_run": dict(last_run) if last_run else None,
                }
            finally:
                conn.close()


_DEFAULT_STORE: JobStore | None = None


def get_store() -> JobStore:
    global _DEFAULT_STORE
    expected = get_db_path()
    if _DEFAULT_STORE is None or _DEFAULT_STORE.db_path != expected:
        _DEFAULT_STORE = JobStore(expected)
    return _DEFAULT_STORE
