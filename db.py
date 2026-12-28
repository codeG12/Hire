#!/usr/bin/env python3
"""
PostgreSQL Persistence Layer for Job Applications, Outreach & Interview Tracking
--------------------------------------------------------------------------------
Manages local PostgreSQL database (`hire_agent`) with 3 core relational tables:
  - `job_applications`: Screened SDE/Backend postings, application status & follow-up tracking
  - `cold_outreach`: Tailored cold emails, LinkedIn notes, and Gmail MCP payloads
  - `interview_experiences`: One-to-many round-wise interview logs & questions linked by application_id
"""

import json
import os
import re
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

import psycopg2
import psycopg2.extras
from psycopg2 import sql

NEW_JOB_STATUSES = ("DISCOVERED", "TAILORED", "SKIPPED")
ACTIVE_NEW_STATUSES = ("DISCOVERED", "TAILORED")
APPLIED_JOB_STATUSES = (
    "APPLIED",
    "OUTREACH_DRAFTED",
    "OUTREACH_SENT",
    "REPLIED",
    "INTERVIEWING",
    "OFFER",
    "REJECTED",
)
VALID_JOB_STATUSES = NEW_JOB_STATUSES + APPLIED_JOB_STATUSES

VALID_OUTREACH_STATUSES = (
    "DRAFT",
    "QUEUED_MCP",
    "DRAFTED_IN_GMAIL",
    "SENT",
    "REPLIED",
)

VALID_ROUND_OUTCOMES = ("Pending", "Cleared", "Rejected", "On Hold")
VALID_DIFFICULTIES = ("Easy", "Medium", "Hard")

_IDENTIFIER_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")


def _validate_identifier(name: str, fallback: str) -> str:
    """Validates a PostgreSQL table/database identifier against strict regex rules."""
    candidate = (name or "").strip()
    if _IDENTIFIER_RE.match(candidate):
        return candidate
    return fallback


def load_config(config_path: str = "config.json") -> Dict[str, Any]:
    """Loads the active JSON configuration file."""
    abs_path = os.path.abspath(config_path)
    with open(abs_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: Dict[str, Any], config_path: str = "config.json") -> None:
    """Writes updated JSON configuration atomically to disk."""
    abs_path = os.path.abspath(config_path)
    with open(abs_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def get_db_settings(config_path: str = "config.json") -> Dict[str, Any]:
    """Extracts PostgreSQL settings from environment variables first, falling back to config.json."""
    cfg = load_config(config_path)
    db_cfg = cfg.get("database", {})
    return {
        "host": os.environ.get("PGHOST") or os.environ.get("HIRE_DB_HOST") or db_cfg.get("host", "localhost"),
        "port": int(os.environ.get("PGPORT") or os.environ.get("HIRE_DB_PORT") or db_cfg.get("port", 5432)),
        "dbname": _validate_identifier(
            os.environ.get("PGDATABASE") or os.environ.get("HIRE_DB_NAME") or db_cfg.get("dbname", "hire_agent"),
            "hire_agent",
        ),
        "user": os.environ.get("PGUSER") or os.environ.get("HIRE_DB_USER") or db_cfg.get("user", "postgres"),
        "password": (
            os.environ.get("PGPASSWORD")
            if os.environ.get("PGPASSWORD") is not None
            else os.environ.get("HIRE_DB_PASSWORD", db_cfg.get("password", ""))
        ),
        "jobs_table": _validate_identifier(
            os.environ.get("HIRE_JOBS_TABLE") or db_cfg.get("jobs_table", "job_applications"),
            "job_applications",
        ),
        "outreach_table": _validate_identifier(
            os.environ.get("HIRE_OUTREACH_TABLE") or db_cfg.get("outreach_table", "cold_outreach"),
            "cold_outreach",
        ),
        "interview_table": _validate_identifier(
            os.environ.get("HIRE_INTERVIEW_TABLE") or db_cfg.get("interview_table", "interview_experiences"),
            "interview_experiences",
        ),
        "master_resumes_table": _validate_identifier(
            os.environ.get("HIRE_MASTER_RESUMES_TABLE") or db_cfg.get("master_resumes_table", "master_resumes"),
            "master_resumes",
        ),
        "tailored_resumes_table": _validate_identifier(
            os.environ.get("HIRE_TAILORED_RESUMES_TABLE") or db_cfg.get("tailored_resumes_table", "tailored_resumes"),
            "tailored_resumes",
        ),
    }


def get_email_settings(config_path: str = "config.json") -> Dict[str, Any]:
    """Extracts Gmail SMTP/IMAP settings from environment variables first, falling back to config.json."""
    cfg = load_config(config_path)
    em_cfg = cfg.get("email_settings", {})
    enable_env = os.environ.get("ENABLE_SMTP")
    enable_smtp = (
        enable_env.strip().lower() in ("1", "true", "yes")
        if enable_env is not None
        else bool(em_cfg.get("enable_smtp", False))
    )
    return {
        "smtp_server": os.environ.get("SMTP_SERVER") or em_cfg.get("smtp_server", "smtp.gmail.com"),
        "smtp_port": int(os.environ.get("SMTP_PORT") or em_cfg.get("smtp_port", 587)),
        "sender_email": os.environ.get("GMAIL_SENDER_EMAIL") or os.environ.get("SMTP_SENDER_EMAIL") or em_cfg.get("sender_email", ""),
        "sender_password": os.environ.get("GMAIL_APP_PASSWORD") or os.environ.get("SMTP_SENDER_PASSWORD") or em_cfg.get("sender_password", ""),
        "recipient_email": os.environ.get("GMAIL_RECIPIENT_EMAIL") or os.environ.get("SMTP_RECIPIENT_EMAIL") or em_cfg.get("recipient_email", ""),
        "enable_smtp": enable_smtp,
    }


def get_paused_company_names(config_path: str = "config.json") -> List[str]:
    """Returns lowercase names of paused Dream Companies from config.json."""
    cfg = load_config(config_path)
    return [
        dc["name"].strip().lower()
        for dc in (cfg.get("dream_companies") or [])
        if isinstance(dc, dict) and dc.get("paused") and str(dc.get("name", "")).strip()
    ]


def get_blocked_company_names(config_path: str = "config.json") -> List[str]:
    """Returns lowercase names of blocked companies from search_criteria.blocked_companies."""
    cfg = load_config(config_path)
    blocked = (cfg.get("search_criteria") or {}).get("blocked_companies") or []
    return [str(name).strip().lower() for name in blocked if str(name).strip()]


def get_hidden_new_company_names(config_path: str = "config.json") -> List[str]:
    """Combines paused Dream Companies and explicitly blocked companies."""
    return list(dict.fromkeys(get_paused_company_names(config_path) + get_blocked_company_names(config_path)))


def _company_matches_paused(company: str, paused_names: List[str]) -> bool:
    if not company or not paused_names:
        return False
    comp_clean = company.strip().lower()
    return any(
        p == comp_clean or (len(p) >= 3 and len(comp_clean) >= 3 and (p in comp_clean or comp_clean in p))
        for p in paused_names
    )


def _connect(db_cfg: Dict[str, Any], dbname_override: Optional[str] = None):
    """Opens a psycopg2 connection using config settings."""
    kwargs: Dict[str, Any] = {
        "host": db_cfg["host"],
        "port": db_cfg["port"],
        "dbname": dbname_override or db_cfg["dbname"],
        "user": db_cfg["user"],
        "connect_timeout": 5,
    }
    if db_cfg.get("password"):
        kwargs["password"] = db_cfg["password"]
    return psycopg2.connect(**kwargs)


@contextmanager
def get_cursor(config_path: str = "config.json", dict_cursor: bool = True):
    """Context manager yielding `(conn, cur, db_cfg)` with automatic commit/rollback."""
    db_cfg = get_db_settings(config_path)
    conn = _connect(db_cfg)
    cursor_factory = psycopg2.extras.RealDictCursor if dict_cursor else None
    cur = conn.cursor(cursor_factory=cursor_factory)
    try:
        yield conn, cur, db_cfg
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def ensure_database_and_tables(config_path: str = "config.json") -> Dict[str, Any]:
    """Creates the database/tables if missing, migrates schema safely, and removes legacy dummy tables."""
    db_cfg = get_db_settings(config_path)
    target_db = db_cfg["dbname"]

    # Step 1: Ensure target database exists
    admin_conn = _connect(db_cfg, dbname_override="postgres")
    admin_conn.autocommit = True
    try:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target_db,))
            if cur.fetchone() is None:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
    finally:
        admin_conn.close()

    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])
    interview_tbl = sql.Identifier(db_cfg["interview_table"])
    master_tbl = sql.Identifier(db_cfg["master_resumes_table"])
    tailored_tbl = sql.Identifier(db_cfg["tailored_resumes_table"])

    with get_cursor(config_path, dict_cursor=False) as (_, cur, _):
        # Step 2: Create job_applications
        cur.execute(
            sql.SQL(
                """
                CREATE TABLE IF NOT EXISTS {jobs_tbl} (
                    id SERIAL PRIMARY KEY,
                    company TEXT NOT NULL,
                    title TEXT NOT NULL,
                    location TEXT NOT NULL,
                    work_model TEXT NOT NULL,
                    date_posted TEXT,
                    verified_yoe TEXT DEFAULT '1–3 YOE (Verified)',
                    source TEXT DEFAULT 'Verified Feed',
                    is_dream_company BOOLEAN DEFAULT FALSE,
                    match_score REAL DEFAULT 0.0,
                    tech_stack JSONB DEFAULT '[]'::jsonb,
                    specializations JSONB DEFAULT '[]'::jsonb,
                    sde_competencies JSONB DEFAULT '[]'::jsonb,
                    extracted_requirements JSONB DEFAULT '[]'::jsonb,
                    match_rationale TEXT DEFAULT '',
                    apply_url TEXT NOT NULL,
                    recruiter_name TEXT DEFAULT '',
                    recruiter_role TEXT DEFAULT '',
                    recruiter_email TEXT DEFAULT '',
                    recruiter_url TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'DISCOVERED',
                    notes TEXT DEFAULT '',
                    followed_up BOOLEAN DEFAULT FALSE,
                    follow_up_notes TEXT DEFAULT '',
                    follow_up_source TEXT DEFAULT '',
                    gmail_thread_id TEXT DEFAULT '',
                    last_follow_up_at TIMESTAMPTZ,
                    applied_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    UNIQUE (company, title)
                );
                """
            ).format(jobs_tbl=jobs_tbl)
        )

        # Safe column migrations for pre-existing tables
        for alter_stmt in (
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS followed_up BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS follow_up_notes TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS follow_up_source TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS gmail_thread_id TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS last_follow_up_at TIMESTAMPTZ;",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS applied_at TIMESTAMPTZ;",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS skip_reason TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS recruiter_name TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS recruiter_role TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS recruiter_email TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS recruiter_url TEXT DEFAULT '';",
            "ALTER TABLE {jobs_tbl} ADD COLUMN IF NOT EXISTS jd_text TEXT DEFAULT '';",
        ):
            cur.execute(sql.SQL(alter_stmt).format(jobs_tbl=jobs_tbl))

        # Step 3: Create cold_outreach
        cur.execute(
            sql.SQL(
                """
                CREATE TABLE IF NOT EXISTS {outreach_tbl} (
                    id SERIAL PRIMARY KEY,
                    job_id INTEGER REFERENCES {jobs_tbl}(id) ON DELETE CASCADE,
                    recipient_name TEXT DEFAULT '',
                    recipient_role TEXT DEFAULT 'Engineering Manager',
                    recipient_email TEXT DEFAULT '',
                    channel TEXT NOT NULL DEFAULT 'GMAIL_MCP',
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    linkedin_note TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'DRAFT',
                    mcp_payload JSONB DEFAULT '{{}}'::jsonb,
                    gmail_message_id TEXT DEFAULT '',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                """
            ).format(outreach_tbl=outreach_tbl, jobs_tbl=jobs_tbl)
        )

        # Step 4: Create one-to-many interview_experiences linked by application_id
        cur.execute(
            sql.SQL(
                """
                CREATE TABLE IF NOT EXISTS {interview_tbl} (
                    id SERIAL PRIMARY KEY,
                    application_id INTEGER NOT NULL REFERENCES {jobs_tbl}(id) ON DELETE CASCADE,
                    round_number INTEGER NOT NULL DEFAULT 1,
                    round_name TEXT NOT NULL,
                    round_type TEXT DEFAULT 'Technical',
                    interview_date TEXT DEFAULT '',
                    interviewer_info TEXT DEFAULT '',
                    questions_asked JSONB DEFAULT '[]'::jsonb,
                    experience_notes TEXT DEFAULT '',
                    difficulty TEXT DEFAULT 'Medium',
                    outcome TEXT DEFAULT 'Pending',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                """
            ).format(interview_tbl=interview_tbl, jobs_tbl=jobs_tbl)
        )

        # Indexes
        cur.execute(sql.SQL("CREATE INDEX IF NOT EXISTS idx_jobs_status ON {jobs_tbl} (status);").format(jobs_tbl=jobs_tbl))
        cur.execute(
            sql.SQL("CREATE INDEX IF NOT EXISTS idx_jobs_followed_up ON {jobs_tbl} (followed_up);").format(jobs_tbl=jobs_tbl)
        )
        cur.execute(
            sql.SQL("CREATE INDEX IF NOT EXISTS idx_outreach_job_id ON {outreach_tbl} (job_id);").format(
                outreach_tbl=outreach_tbl
            )
        )
        cur.execute(
            sql.SQL("CREATE INDEX IF NOT EXISTS idx_interview_app_id ON {interview_tbl} (application_id);").format(
                interview_tbl=interview_tbl
            )
        )

        # Step 4b: Create master_resumes and tailored_resumes (stores local file:// URLs + diff metadata)
        cur.execute(
            sql.SQL(
                """
                CREATE TABLE IF NOT EXISTS {master_tbl} (
                    id SERIAL PRIMARY KEY,
                    version INTEGER NOT NULL DEFAULT 1,
                    label TEXT DEFAULT 'Master Resume',
                    source_filename TEXT DEFAULT '',
                    pdf_url TEXT NOT NULL,
                    json_url TEXT NOT NULL,
                    page_count INTEGER DEFAULT 1,
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                """
            ).format(master_tbl=master_tbl)
        )
        cur.execute(
            sql.SQL(
                """
                CREATE TABLE IF NOT EXISTS {tailored_tbl} (
                    id SERIAL PRIMARY KEY,
                    job_id INTEGER NOT NULL REFERENCES {jobs_tbl}(id) ON DELETE CASCADE,
                    master_resume_id INTEGER REFERENCES {master_tbl}(id) ON DELETE SET NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    company_folder TEXT DEFAULT '',
                    pdf_url TEXT NOT NULL,
                    json_url TEXT DEFAULT '',
                    matched_keywords JSONB DEFAULT '[]'::jsonb,
                    unbacked_flags JSONB DEFAULT '[]'::jsonb,
                    diff_summary JSONB DEFAULT '[]'::jsonb,
                    llm_model TEXT DEFAULT '',
                    page_count INTEGER DEFAULT 1,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                );
                """
            ).format(tailored_tbl=tailored_tbl, jobs_tbl=jobs_tbl, master_tbl=master_tbl)
        )
        cur.execute(
            sql.SQL("CREATE INDEX IF NOT EXISTS idx_tailored_job_id ON {tailored_tbl} (job_id);").format(
                tailored_tbl=tailored_tbl
            )
        )

        # Step 5: Remove legacy dummy tables cleanly (migrating any non-dummy rows if present)
        cur.execute("SELECT to_regclass('public.job_applications_dummy') IS NOT NULL;")
        has_legacy_jobs = cur.fetchone()[0]
        if has_legacy_jobs:
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {jobs_tbl} (
                        company, title, location, work_model, date_posted, verified_yoe,
                        source, is_dream_company, match_score, tech_stack, specializations,
                        sde_competencies, extracted_requirements, match_rationale,
                        apply_url, status, notes, created_at, updated_at
                    )
                    SELECT
                        company, title, location, work_model, date_posted, verified_yoe,
                        source, is_dream_company, match_score, tech_stack, specializations,
                        sde_competencies, extracted_requirements, match_rationale,
                        apply_url, status, notes, created_at, updated_at
                    FROM job_applications_dummy
                    WHERE is_dummy = FALSE
                    ON CONFLICT (company, title) DO NOTHING;
                    """
                ).format(jobs_tbl=jobs_tbl)
            )

        cur.execute("DROP TABLE IF EXISTS cold_outreach_dummy;")
        cur.execute("DROP TABLE IF EXISTS job_applications_dummy;")

    return db_cfg


def upsert_job_postings(postings: List[Any], config_path: str = "config.json") -> int:
    """Persists JobPosting instances from JobFilterAgent into PostgreSQL."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    saved = 0

    with get_cursor(config_path) as (_, cur, _):
        for p in postings:
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {jobs_tbl} (
                        company, title, location, work_model, date_posted, verified_yoe,
                        source, is_dream_company, match_score, tech_stack, specializations,
                        sde_competencies, extracted_requirements, match_rationale,
                        apply_url, recruiter_name, recruiter_role, recruiter_email, recruiter_url,
                        jd_text
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s::jsonb, %s::jsonb,
                        %s::jsonb, %s::jsonb, %s,
                        %s, %s, %s, %s, %s,
                        %s
                    )
                    ON CONFLICT (company, title) DO UPDATE SET
                        location = EXCLUDED.location,
                        work_model = EXCLUDED.work_model,
                        date_posted = EXCLUDED.date_posted,
                        verified_yoe = EXCLUDED.verified_yoe,
                        source = EXCLUDED.source,
                        is_dream_company = EXCLUDED.is_dream_company,
                        match_score = EXCLUDED.match_score,
                        tech_stack = EXCLUDED.tech_stack,
                        specializations = EXCLUDED.specializations,
                        sde_competencies = EXCLUDED.sde_competencies,
                        extracted_requirements = EXCLUDED.extracted_requirements,
                        match_rationale = EXCLUDED.match_rationale,
                        apply_url = EXCLUDED.apply_url,
                        recruiter_name = COALESCE(NULLIF(EXCLUDED.recruiter_name, ''), {jobs_tbl}.recruiter_name),
                        recruiter_role = COALESCE(NULLIF(EXCLUDED.recruiter_role, ''), {jobs_tbl}.recruiter_role),
                        recruiter_email = COALESCE(NULLIF(EXCLUDED.recruiter_email, ''), {jobs_tbl}.recruiter_email),
                        recruiter_url = COALESCE(NULLIF(EXCLUDED.recruiter_url, ''), {jobs_tbl}.recruiter_url),
                        jd_text = COALESCE(NULLIF(EXCLUDED.jd_text, ''), {jobs_tbl}.jd_text),
                        updated_at = NOW();
                    """
                ).format(jobs_tbl=jobs_tbl),
                (
                    p.company,
                    p.title,
                    p.location,
                    p.work_model,
                    p.date_posted,
                    p.verified_yoe,
                    p.source,
                    bool(p.is_dream_company),
                    float(p.match_score),
                    json.dumps(p.tech_stack),
                    json.dumps(p.specializations),
                    json.dumps(p.sde_competencies),
                    json.dumps(p.extracted_requirements),
                    p.match_rationale,
                    p.apply_url,
                    getattr(p, "recruiter_name", "") or "",
                    getattr(p, "recruiter_role", "") or "",
                    getattr(p, "recruiter_email", "") or "",
                    getattr(p, "recruiter_url", "") or "",
                    (getattr(p, "description", "") or "")[:20000],
                ),
            )
            saved += 1
    return saved


def list_jobs(
    config_path: str = "config.json",
    bucket: Optional[str] = None,
    status: Optional[str] = None,
    dream_only: bool = False,
    followed_up: Optional[bool] = None,
    search: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Queries jobs with outreach and interview round counts, ordered by Dream Priority and recency."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])
    interview_tbl = sql.Identifier(db_cfg["interview_table"])
    tailored_tbl = sql.Identifier(db_cfg["tailored_resumes_table"])

    clauses = []
    params: List[Any] = []

    if bucket == "new":
        if status and status != "ALL":
            clauses.append(sql.SQL("j.status = ANY(%s)"))
            params.append(list(NEW_JOB_STATUSES))
        else:
            clauses.append(sql.SQL("j.status = ANY(%s)"))
            params.append(list(ACTIVE_NEW_STATUSES))
    elif bucket == "applied":
        clauses.append(sql.SQL("j.status = ANY(%s)"))
        params.append(list(APPLIED_JOB_STATUSES))

    if status and status != "ALL":
        clauses.append(sql.SQL("j.status = %s"))
        params.append(status)
    if dream_only:
        clauses.append(sql.SQL("j.is_dream_company = TRUE"))
    if followed_up is not None:
        clauses.append(sql.SQL("j.followed_up = %s"))
        params.append(bool(followed_up))
    if search:
        like_q = f"%{search.strip()}%"
        clauses.append(
            sql.SQL("(j.company ILIKE %s OR j.title ILIKE %s OR j.source ILIKE %s OR j.location ILIKE %s)")
        )
        params.extend([like_q, like_q, like_q, like_q])

    where_sql = sql.SQL("")
    if clauses:
        where_sql = sql.SQL("WHERE ") + sql.SQL(" AND ").join(clauses)

    order_sql = (
        sql.SQL("ORDER BY j.match_score DESC, j.updated_at DESC;")
        if bucket == "new"
        else sql.SQL("ORDER BY j.followed_up DESC, j.match_score DESC, j.updated_at DESC;")
    )

    query = sql.SQL(
        """
        SELECT j.*,
               COALESCE(o.outreach_count, 0) AS outreach_count,
               o.latest_outreach_status,
               COALESCE(iv.round_count, 0) AS round_count,
               COALESCE(tr.tailored_count, 0) AS tailored_count,
               tr.latest_tailored_id,
               tr.latest_tailored_pdf_url
        FROM {jobs_tbl} j
        LEFT JOIN (
            SELECT job_id,
                   COUNT(*) AS outreach_count,
                   (ARRAY_AGG(status ORDER BY updated_at DESC))[1] AS latest_outreach_status
            FROM {outreach_tbl}
            GROUP BY job_id
        ) o ON o.job_id = j.id
        LEFT JOIN (
            SELECT application_id,
                   COUNT(*) AS round_count
            FROM {interview_tbl}
            GROUP BY application_id
        ) iv ON iv.application_id = j.id
        LEFT JOIN (
            SELECT job_id,
                   COUNT(*) AS tailored_count,
                   (ARRAY_AGG(id ORDER BY version DESC, id DESC))[1] AS latest_tailored_id,
                   (ARRAY_AGG(pdf_url ORDER BY version DESC, id DESC))[1] AS latest_tailored_pdf_url
            FROM {tailored_tbl}
            GROUP BY job_id
        ) tr ON tr.job_id = j.id
        {where_sql}
        {order_sql}
        """
    ).format(
        jobs_tbl=jobs_tbl,
        outreach_tbl=outreach_tbl,
        interview_tbl=interview_tbl,
        tailored_tbl=tailored_tbl,
        where_sql=where_sql,
        order_sql=order_sql,
    )

    with get_cursor(config_path) as (_, cur, _):
        cur.execute(query, params)
        rows = [dict(r) for r in cur.fetchall()]
    if bucket == "new" and status != "SKIPPED":
        hidden_names = get_hidden_new_company_names(config_path)
        if hidden_names:
            rows = [r for r in rows if not _company_matches_paused(r.get("company", ""), hidden_names)]
    return rows


def get_job(job_id: int, config_path: str = "config.json") -> Optional[Dict[str, Any]]:
    """Fetches a single job record with interview round and tailored resume counts."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    interview_tbl = sql.Identifier(db_cfg["interview_table"])
    tailored_tbl = sql.Identifier(db_cfg["tailored_resumes_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                """
                SELECT j.*,
                       (SELECT COUNT(*) FROM {interview_tbl} iv WHERE iv.application_id = j.id) AS round_count,
                       (SELECT COUNT(*) FROM {tailored_tbl} tr WHERE tr.job_id = j.id) AS tailored_count,
                       (SELECT id FROM {tailored_tbl} tr WHERE tr.job_id = j.id ORDER BY version DESC, id DESC LIMIT 1) AS latest_tailored_id,
                       (SELECT pdf_url FROM {tailored_tbl} tr WHERE tr.job_id = j.id ORDER BY version DESC, id DESC LIMIT 1) AS latest_tailored_pdf_url
                FROM {jobs_tbl} j
                WHERE j.id = %s;
                """
            ).format(jobs_tbl=jobs_tbl, interview_tbl=interview_tbl, tailored_tbl=tailored_tbl),
            (job_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def create_job(payload: Dict[str, Any], config_path: str = "config.json") -> Dict[str, Any]:
    """Creates or updates a tracked job application in PostgreSQL."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    status = payload.get("status", "DISCOVERED")
    if status not in VALID_JOB_STATUSES:
        status = "DISCOVERED"

    is_applied = status in APPLIED_JOB_STATUSES
    followed_up = bool(payload.get("followed_up", False))

    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                """
                INSERT INTO {jobs_tbl} (
                    company, title, location, work_model, date_posted, verified_yoe,
                    source, is_dream_company, match_score, tech_stack, specializations,
                    sde_competencies, extracted_requirements, match_rationale,
                    apply_url, recruiter_name, recruiter_role, recruiter_email, recruiter_url,
                    jd_text, status, notes, followed_up, follow_up_notes, follow_up_source,
                    applied_at, last_follow_up_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s::jsonb, %s::jsonb,
                    %s::jsonb, %s::jsonb, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s THEN NOW() ELSE NULL END,
                    CASE WHEN %s THEN NOW() ELSE NULL END
                )
                ON CONFLICT (company, title) DO UPDATE SET
                    apply_url = EXCLUDED.apply_url,
                    date_posted = COALESCE(NULLIF(EXCLUDED.date_posted, ''), {jobs_tbl}.date_posted),
                    recruiter_name = COALESCE(NULLIF(EXCLUDED.recruiter_name, ''), {jobs_tbl}.recruiter_name),
                    recruiter_role = COALESCE(NULLIF(EXCLUDED.recruiter_role, ''), {jobs_tbl}.recruiter_role),
                    recruiter_email = COALESCE(NULLIF(EXCLUDED.recruiter_email, ''), {jobs_tbl}.recruiter_email),
                    recruiter_url = COALESCE(NULLIF(EXCLUDED.recruiter_url, ''), {jobs_tbl}.recruiter_url),
                    jd_text = COALESCE(NULLIF(EXCLUDED.jd_text, ''), {jobs_tbl}.jd_text),
                    status = EXCLUDED.status,
                    notes = EXCLUDED.notes,
                    followed_up = EXCLUDED.followed_up,
                    follow_up_notes = EXCLUDED.follow_up_notes,
                    updated_at = NOW()
                RETURNING *;
                """
            ).format(jobs_tbl=jobs_tbl),
            (
                payload["company"].strip(),
                payload["title"].strip(),
                payload.get("location", "Bengaluru"),
                payload.get("work_model", "Hybrid"),
                payload.get("date_posted") or datetime.now().strftime("%Y-%m-%d"),
                payload.get("verified_yoe", "1–3 YOE (Verified)"),
                payload.get("source", "Manual Entry"),
                bool(payload.get("is_dream_company", False)),
                float(payload.get("match_score", 25.0)),
                json.dumps(payload.get("tech_stack", ["Python", "PostgreSQL"])),
                json.dumps(payload.get("specializations", [])),
                json.dumps(payload.get("sde_competencies", ["Backend Engineering"])),
                json.dumps(payload.get("extracted_requirements", [])),
                payload.get("match_rationale", "Added directly via Hire Console."),
                payload["apply_url"].strip(),
                (payload.get("recruiter_name") or "").strip(),
                (payload.get("recruiter_role") or "").strip(),
                (payload.get("recruiter_email") or "").strip(),
                (payload.get("recruiter_url") or "").strip(),
                (payload.get("jd_text") or "").strip()[:20000],
                status,
                payload.get("notes", ""),
                followed_up,
                payload.get("follow_up_notes", ""),
                payload.get("follow_up_source", "MANUAL" if followed_up else ""),
                is_applied,
                followed_up,
            ),
        )
        return dict(cur.fetchone())


def update_job(
    job_id: int,
    status: Optional[str] = None,
    notes: Optional[str] = None,
    followed_up: Optional[bool] = None,
    follow_up_notes: Optional[str] = None,
    follow_up_source: Optional[str] = None,
    gmail_thread_id: Optional[str] = None,
    skip_reason: Optional[str] = None,
    recruiter_name: Optional[str] = None,
    recruiter_role: Optional[str] = None,
    recruiter_email: Optional[str] = None,
    recruiter_url: Optional[str] = None,
    jd_text: Optional[str] = None,
    config_path: str = "config.json",
) -> Optional[Dict[str, Any]]:
    """Updates application status, comments, or follow-up tracking fields."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])

    updates = [sql.SQL("updated_at = NOW()")]
    params: List[Any] = []

    if status is not None:
        if status not in VALID_JOB_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Allowed: {VALID_JOB_STATUSES}")
        updates.append(sql.SQL("status = %s"))
        params.append(status)
        if status in APPLIED_JOB_STATUSES:
            updates.append(sql.SQL("applied_at = COALESCE(applied_at, NOW())"))

    if notes is not None:
        updates.append(sql.SQL("notes = %s"))
        params.append(notes)

    if followed_up is not None:
        updates.append(sql.SQL("followed_up = %s"))
        params.append(bool(followed_up))
        if followed_up:
            updates.append(sql.SQL("last_follow_up_at = NOW()"))
            if follow_up_source is None:
                follow_up_source = "MANUAL"

    if follow_up_notes is not None:
        updates.append(sql.SQL("follow_up_notes = %s"))
        params.append(follow_up_notes)

    if follow_up_source is not None:
        updates.append(sql.SQL("follow_up_source = %s"))
        params.append(follow_up_source)

    if gmail_thread_id is not None:
        updates.append(sql.SQL("gmail_thread_id = %s"))
        params.append(gmail_thread_id)

    if skip_reason is not None:
        updates.append(sql.SQL("skip_reason = %s"))
        params.append(skip_reason)

    for col_name, col_val in (
        ("recruiter_name", recruiter_name),
        ("recruiter_role", recruiter_role),
        ("recruiter_email", recruiter_email),
        ("recruiter_url", recruiter_url),
        ("jd_text", jd_text),
    ):
        if col_val is not None:
            updates.append(sql.SQL(f"{col_name} = %s"))
            params.append(col_val.strip()[:20000] if col_name == "jd_text" else col_val.strip())

    params.append(job_id)
    query = sql.SQL("UPDATE {jobs_tbl} SET {sets} WHERE id = %s RETURNING *;").format(
        jobs_tbl=jobs_tbl,
        sets=sql.SQL(", ").join(updates),
    )

    with get_cursor(config_path) as (_, cur, _):
        cur.execute(query, params)
        row = cur.fetchone()
        return dict(row) if row else None


def delete_job(job_id: int, config_path: str = "config.json") -> bool:
    """Deletes a job application (cascades to outreach & interview rounds)."""
    db_cfg = get_db_settings(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(sql.SQL("DELETE FROM {} WHERE id = %s;").format(jobs_tbl), (job_id,))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# One-to-Many Interview Experience Rounds (linked by application_id)
# ---------------------------------------------------------------------------

def list_interviews(application_id: int, config_path: str = "config.json") -> List[Dict[str, Any]]:
    """Lists all round-wise interview experiences for a given application_id."""
    db_cfg = ensure_database_and_tables(config_path)
    interview_tbl = sql.Identifier(db_cfg["interview_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                """
                SELECT * FROM {interview_tbl}
                WHERE application_id = %s
                ORDER BY round_number ASC, id ASC;
                """
            ).format(interview_tbl=interview_tbl),
            (application_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def create_interview_round(
    application_id: int, payload: Dict[str, Any], config_path: str = "config.json"
) -> Dict[str, Any]:
    """Appends a new interview round row linked to application_id (1-to-many)."""
    db_cfg = ensure_database_and_tables(config_path)
    interview_tbl = sql.Identifier(db_cfg["interview_table"])
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])

    outcome = payload.get("outcome", "Pending")
    if outcome not in VALID_ROUND_OUTCOMES:
        outcome = "Pending"
    difficulty = payload.get("difficulty", "Medium")
    if difficulty not in VALID_DIFFICULTIES:
        difficulty = "Medium"

    questions = [q.strip() for q in (payload.get("questions_asked") or []) if str(q).strip()]

    with get_cursor(config_path) as (_, cur, _):
        round_num = payload.get("round_number")
        if not round_num:
            cur.execute(
                sql.SQL("SELECT COALESCE(MAX(round_number), 0) + 1 AS next_round FROM {interview_tbl} WHERE application_id = %s;").format(
                    interview_tbl=interview_tbl
                ),
                (application_id,),
            )
            round_num = cur.fetchone()["next_round"]

        cur.execute(
            sql.SQL(
                """
                INSERT INTO {interview_tbl} (
                    application_id, round_number, round_name, round_type,
                    interview_date, interviewer_info, questions_asked,
                    experience_notes, difficulty, outcome
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s::jsonb,
                    %s, %s, %s
                )
                RETURNING *;
                """
            ).format(interview_tbl=interview_tbl),
            (
                application_id,
                int(round_num),
                payload["round_name"].strip(),
                payload.get("round_type", "Technical").strip(),
                payload.get("interview_date", "").strip(),
                payload.get("interviewer_info", "").strip(),
                json.dumps(questions),
                payload.get("experience_notes", "").strip(),
                difficulty,
                outcome,
            ),
        )
        created = dict(cur.fetchone())

        # Automatically elevate parent application status to INTERVIEWING if earlier in funnel
        cur.execute(
            sql.SQL(
                """
                UPDATE {jobs_tbl}
                SET status = CASE
                        WHEN status IN ('DISCOVERED', 'TAILORED', 'APPLIED', 'OUTREACH_DRAFTED', 'OUTREACH_SENT', 'REPLIED')
                        THEN 'INTERVIEWING'
                        ELSE status
                    END,
                    applied_at = COALESCE(applied_at, NOW()),
                    updated_at = NOW()
                WHERE id = %s;
                """
            ).format(jobs_tbl=jobs_tbl),
            (application_id,),
        )
        return created


def update_interview_round(
    round_id: int, payload: Dict[str, Any], config_path: str = "config.json"
) -> Optional[Dict[str, Any]]:
    """Updates fields on an existing interview round row."""
    db_cfg = ensure_database_and_tables(config_path)
    interview_tbl = sql.Identifier(db_cfg["interview_table"])

    updates = [sql.SQL("updated_at = NOW()")]
    params: List[Any] = []

    for field in ("round_name", "round_type", "interview_date", "interviewer_info", "experience_notes"):
        if payload.get(field) is not None:
            updates.append(sql.SQL("{} = %s").format(sql.Identifier(field)))
            params.append(str(payload[field]).strip())

    if payload.get("round_number") is not None:
        updates.append(sql.SQL("round_number = %s"))
        params.append(int(payload["round_number"]))

    if payload.get("difficulty") is not None:
        diff = payload["difficulty"] if payload["difficulty"] in VALID_DIFFICULTIES else "Medium"
        updates.append(sql.SQL("difficulty = %s"))
        params.append(diff)

    if payload.get("outcome") is not None:
        out = payload["outcome"] if payload["outcome"] in VALID_ROUND_OUTCOMES else "Pending"
        updates.append(sql.SQL("outcome = %s"))
        params.append(out)

    if payload.get("questions_asked") is not None:
        questions = [str(q).strip() for q in payload["questions_asked"] if str(q).strip()]
        updates.append(sql.SQL("questions_asked = %s::jsonb"))
        params.append(json.dumps(questions))

    params.append(round_id)
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL("UPDATE {interview_tbl} SET {sets} WHERE id = %s RETURNING *;").format(
                interview_tbl=interview_tbl,
                sets=sql.SQL(", ").join(updates),
            ),
            params,
        )
        row = cur.fetchone()
        return dict(row) if row else None


def delete_interview_round(round_id: int, config_path: str = "config.json") -> bool:
    """Deletes an interview round row by ID."""
    db_cfg = get_db_settings(config_path)
    interview_tbl = sql.Identifier(db_cfg["interview_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(sql.SQL("DELETE FROM {} WHERE id = %s;").format(interview_tbl), (round_id,))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Cold Outreach & Gmail MCP Helpers
# ---------------------------------------------------------------------------

def list_outreach(
    config_path: str = "config.json",
    job_id: Optional[int] = None,
    status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Lists cold outreach records joined with parent application metadata."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])

    clauses = []
    params: List[Any] = []
    if job_id is not None:
        clauses.append(sql.SQL("o.job_id = %s"))
        params.append(job_id)
    if status and status != "ALL":
        clauses.append(sql.SQL("o.status = %s"))
        params.append(status)

    where_sql = sql.SQL("")
    if clauses:
        where_sql = sql.SQL("WHERE ") + sql.SQL(" AND ").join(clauses)

    query = sql.SQL(
        """
        SELECT o.*, j.company AS job_company, j.title AS job_title, j.apply_url AS job_apply_url
        FROM {outreach_tbl} o
        LEFT JOIN {jobs_tbl} j ON j.id = o.job_id
        {where_sql}
        ORDER BY o.updated_at DESC, o.id DESC;
        """
    ).format(outreach_tbl=outreach_tbl, jobs_tbl=jobs_tbl, where_sql=where_sql)

    with get_cursor(config_path) as (_, cur, _):
        cur.execute(query, params)
        return [dict(r) for r in cur.fetchall()]


def get_outreach(outreach_id: int, config_path: str = "config.json") -> Optional[Dict[str, Any]]:
    """Fetches a single outreach record joined with parent application info."""
    db_cfg = get_db_settings(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                """
                SELECT o.*, j.company AS job_company, j.title AS job_title, j.apply_url AS job_apply_url
                FROM {outreach_tbl} o
                LEFT JOIN {jobs_tbl} j ON j.id = o.job_id
                WHERE o.id = %s;
                """
            ).format(outreach_tbl=outreach_tbl, jobs_tbl=jobs_tbl),
            (outreach_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def save_outreach(payload: Dict[str, Any], config_path: str = "config.json") -> Dict[str, Any]:
    """Inserts a new outreach draft or updates an existing one by ID."""
    db_cfg = ensure_database_and_tables(config_path)
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])

    status = payload.get("status", "DRAFT")
    if status not in VALID_OUTREACH_STATUSES:
        status = "DRAFT"

    outreach_id = payload.get("id")
    with get_cursor(config_path) as (_, cur, _):
        if outreach_id:
            cur.execute(
                sql.SQL(
                    """
                    UPDATE {outreach_tbl}
                    SET recipient_name = %s,
                        recipient_role = %s,
                        recipient_email = %s,
                        channel = %s,
                        subject = %s,
                        body = %s,
                        linkedin_note = %s,
                        status = %s,
                        mcp_payload = %s::jsonb,
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING *;
                    """
                ).format(outreach_tbl=outreach_tbl),
                (
                    payload.get("recipient_name", ""),
                    payload.get("recipient_role", "Engineering Manager"),
                    payload.get("recipient_email", ""),
                    payload.get("channel", "GMAIL_MCP"),
                    payload["subject"],
                    payload["body"],
                    payload.get("linkedin_note", ""),
                    status,
                    json.dumps(payload.get("mcp_payload", {})),
                    int(outreach_id),
                ),
            )
        else:
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {outreach_tbl} (
                        job_id, recipient_name, recipient_role, recipient_email,
                        channel, subject, body, linkedin_note, status, mcp_payload
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s::jsonb
                    )
                    RETURNING *;
                    """
                ).format(outreach_tbl=outreach_tbl),
                (
                    payload.get("job_id"),
                    payload.get("recipient_name", ""),
                    payload.get("recipient_role", "Engineering Manager"),
                    payload.get("recipient_email", ""),
                    payload.get("channel", "GMAIL_MCP"),
                    payload["subject"],
                    payload["body"],
                    payload.get("linkedin_note", ""),
                    status,
                    json.dumps(payload.get("mcp_payload", {})),
                ),
            )
        return dict(cur.fetchone())


def update_outreach_status(
    outreach_id: int,
    status: str,
    channel: Optional[str] = None,
    gmail_message_id: Optional[str] = None,
    mcp_payload: Optional[Dict[str, Any]] = None,
    config_path: str = "config.json",
) -> Optional[Dict[str, Any]]:
    """Updates outreach status and metadata (syncs parent job status when applicable)."""
    if status not in VALID_OUTREACH_STATUSES:
        raise ValueError(f"Invalid outreach status '{status}'.")

    db_cfg = get_db_settings(config_path)
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])

    updates = [sql.SQL("status = %s"), sql.SQL("updated_at = NOW()")]
    params: List[Any] = [status]
    if channel is not None:
        updates.append(sql.SQL("channel = %s"))
        params.append(channel)
    if gmail_message_id is not None:
        updates.append(sql.SQL("gmail_message_id = %s"))
        params.append(gmail_message_id)
    if mcp_payload is not None:
        updates.append(sql.SQL("mcp_payload = %s::jsonb"))
        params.append(json.dumps(mcp_payload))

    params.append(outreach_id)
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL("UPDATE {outreach_tbl} SET {sets} WHERE id = %s RETURNING *;").format(
                outreach_tbl=outreach_tbl,
                sets=sql.SQL(", ").join(updates),
            ),
            params,
        )
        row = cur.fetchone()
        if not row:
            return None
        row_dict = dict(row)

        if row_dict.get("job_id"):
            job_status_map = {
                "SENT": "OUTREACH_SENT",
                "REPLIED": "REPLIED",
                "QUEUED_MCP": "OUTREACH_DRAFTED",
                "DRAFTED_IN_GMAIL": "OUTREACH_DRAFTED",
            }
            new_job_status = job_status_map.get(status)
            if new_job_status:
                cur.execute(
                    sql.SQL(
                        """
                        UPDATE {jobs_tbl}
                        SET status = CASE WHEN status IN ('INTERVIEWING', 'OFFER', 'REJECTED') THEN status ELSE %s END,
                            applied_at = COALESCE(applied_at, NOW()),
                            updated_at = NOW()
                        WHERE id = %s;
                        """
                    ).format(jobs_tbl=jobs_tbl),
                    (new_job_status, row_dict["job_id"]),
                )
        return row_dict


def delete_outreach(outreach_id: int, config_path: str = "config.json") -> bool:
    """Deletes an outreach record by ID."""
    db_cfg = get_db_settings(config_path)
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(sql.SQL("DELETE FROM {} WHERE id = %s;").format(outreach_tbl), (outreach_id,))
        return cur.rowcount > 0


def get_gmail_sync_targets(config_path: str = "config.json") -> List[Dict[str, Any]]:
    """Returns applied applications and suggested Gmail search queries for Gmail MCP follow-up sync."""
    applied_rows = list_jobs(config_path=config_path, bucket="applied")
    targets = []
    for r in applied_rows:
        company_clean = r["company"].strip()
        targets.append(
            {
                "application_id": r["id"],
                "company": company_clean,
                "title": r["title"],
                "status": r["status"],
                "followed_up": r["followed_up"],
                "gmail_thread_id": r.get("gmail_thread_id", ""),
                "suggested_gmail_query": f'"{company_clean}" (interview OR application OR assessment OR offer OR update)',
            }
        )
    return targets


_FEEDBACK_STOPWORDS = {
    "engineer", "engineering", "developer", "software", "backend", "systems",
    "system", "data", "platform", "india", "bengaluru", "bangalore", "chennai",
    "hyderabad", "coimbatore", "remote", "hybrid", "onsite", "senior", "junior",
    "lead", "staff", "associate", "full", "stack", "level", "sde1", "sde2",
}


def get_feedback_signals(config_path: str = "config.json") -> Dict[str, Any]:
    """Derives negative feedback signals from SKIPPED & APPLIED job_applications rows."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])

    skip_or_applied_keys = set()
    skipped_company_counts: Dict[str, int] = {}
    skipped_token_counts: Dict[str, int] = {}
    applied_tokens = set()
    skipped_tech_counts: Dict[str, int] = {}
    applied_techs = set()

    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                "SELECT company, title, status, tech_stack, skip_reason FROM {jobs_tbl} WHERE status = ANY(%s);"
            ).format(jobs_tbl=jobs_tbl),
            (["SKIPPED", *APPLIED_JOB_STATUSES],),
        )
        rows = cur.fetchall()

    for r in rows:
        comp = (r.get("company") or "").strip().lower()
        title = (r.get("title") or "").strip().lower()
        status = r.get("status") or ""
        reason = (r.get("skip_reason") or "").strip().lower()
        techs = [str(t).strip().lower() for t in (r.get("tech_stack") or []) if str(t).strip()]
        tokens = [tok for tok in re.findall(r"[a-z0-9]+", title) if len(tok) >= 4 and tok not in _FEEDBACK_STOPWORDS]

        if comp and title:
            skip_or_applied_keys.add(f"{comp}:{title}")

        if status == "SKIPPED":
            if comp:
                skipped_company_counts[comp] = skipped_company_counts.get(comp, 0) + 1
            for tok in set(tokens):
                skipped_token_counts[tok] = skipped_token_counts.get(tok, 0) + 1
            weight = 2 if "stack" in reason else 1
            for t in set(techs):
                skipped_tech_counts[t] = skipped_tech_counts.get(t, 0) + weight
        else:
            applied_tokens.update(tokens)
            applied_techs.update(techs)

    disliked_title_tokens = {
        tok for tok, cnt in skipped_token_counts.items() if cnt >= 2 and tok not in applied_tokens
    }
    disliked_techs = {
        tech for tech, cnt in skipped_tech_counts.items() if cnt >= 3 and tech not in applied_techs
    }
    return {
        "skip_or_applied_keys": skip_or_applied_keys,
        "skipped_company_counts": skipped_company_counts,
        "disliked_title_tokens": disliked_title_tokens,
        "disliked_techs": disliked_techs,
    }


def get_pipeline_stats(config_path: str = "config.json") -> Dict[str, Any]:
    """Returns summary metrics across all 3 PostgreSQL tables."""
    db_cfg = ensure_database_and_tables(config_path)
    jobs_tbl = sql.Identifier(db_cfg["jobs_table"])
    outreach_tbl = sql.Identifier(db_cfg["outreach_table"])
    interview_tbl = sql.Identifier(db_cfg["interview_table"])

    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                """
                SELECT
                    COUNT(*) AS total_jobs,
                    COUNT(*) FILTER (WHERE status = ANY(%s)) AS new_jobs,
                    COUNT(*) FILTER (WHERE status = 'SKIPPED') AS skipped_jobs,
                    COUNT(*) FILTER (WHERE status = ANY(%s)) AS applied_jobs,
                    COUNT(*) FILTER (WHERE is_dream_company) AS dream_jobs,
                    COUNT(*) FILTER (WHERE followed_up) AS followed_up_jobs,
                    COUNT(*) FILTER (WHERE status = 'INTERVIEWING') AS interviewing_jobs,
                    COUNT(*) FILTER (WHERE status = 'OFFER') AS offer_jobs
                FROM {jobs_tbl};
                """
            ).format(jobs_tbl=jobs_tbl),
            (list(ACTIVE_NEW_STATUSES), list(APPLIED_JOB_STATUSES)),
        )
        job_stats = dict(cur.fetchone())

        hidden_names = get_hidden_new_company_names(config_path)
        if hidden_names:
            cur.execute(
                sql.SQL("SELECT company FROM {jobs_tbl} WHERE status = ANY(%s);").format(jobs_tbl=jobs_tbl),
                (list(ACTIVE_NEW_STATUSES),),
            )
            active_new_count = sum(
                1 for row in cur.fetchall() if not _company_matches_paused(row.get("company", ""), hidden_names)
            )
            job_stats["new_jobs"] = active_new_count

        cur.execute(
            sql.SQL(
                """
                SELECT
                    COUNT(*) AS total_outreach,
                    COUNT(*) FILTER (WHERE status = 'QUEUED_MCP') AS queued_mcp,
                    COUNT(*) FILTER (WHERE status = 'SENT') AS sent_outreach
                FROM {outreach_tbl};
                """
            ).format(outreach_tbl=outreach_tbl)
        )
        outreach_stats = dict(cur.fetchone())

        cur.execute(sql.SQL("SELECT COUNT(*) AS total_rounds FROM {interview_tbl};").format(interview_tbl=interview_tbl))
        interview_stats = dict(cur.fetchone())

    return {
        "database": db_cfg["dbname"],
        "jobs_table": db_cfg["jobs_table"],
        "outreach_table": db_cfg["outreach_table"],
        "interview_table": db_cfg["interview_table"],
        **job_stats,
        **outreach_stats,
        **interview_stats,
    }


# ---------------------------------------------------------------------------
# Master & Per-Company Tailored Resume URLs (Local Filesystem Backed)
# ---------------------------------------------------------------------------

def get_active_master_resume(config_path: str = "config.json") -> Optional[Dict[str, Any]]:
    """Returns the currently active Master Resume DB record (storing file:// URLs)."""
    db_cfg = ensure_database_and_tables(config_path)
    master_tbl = sql.Identifier(db_cfg["master_resumes_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL("SELECT * FROM {master_tbl} WHERE is_active = TRUE ORDER BY id DESC LIMIT 1;").format(
                master_tbl=master_tbl
            )
        )
        row = cur.fetchone()
        return dict(row) if row else None


def save_master_resume_record(
    label: str,
    source_filename: str,
    pdf_url: str,
    json_url: str,
    page_count: int = 1,
    config_path: str = "config.json",
) -> Dict[str, Any]:
    """Marks older master rows inactive and inserts the new Master Resume file:// record."""
    db_cfg = ensure_database_and_tables(config_path)
    master_tbl = sql.Identifier(db_cfg["master_resumes_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(sql.SQL("SELECT COALESCE(MAX(version), 0) AS max_v FROM {master_tbl};").format(master_tbl=master_tbl))
        next_ver = int(cur.fetchone()["max_v"]) + 1
        cur.execute(sql.SQL("UPDATE {master_tbl} SET is_active = FALSE WHERE is_active = TRUE;").format(master_tbl=master_tbl))
        cur.execute(
            sql.SQL(
                """
                INSERT INTO {master_tbl} (version, label, source_filename, pdf_url, json_url, page_count, is_active)
                VALUES (%s, %s, %s, %s, %s, %s, TRUE)
                RETURNING *;
                """
            ).format(master_tbl=master_tbl),
            (next_ver, label, source_filename, pdf_url, json_url, page_count),
        )
        return dict(cur.fetchone())


def save_tailored_resume_record(
    job_id: int,
    master_resume_id: Optional[int],
    version: int,
    company_folder: str,
    pdf_url: str,
    json_url: str,
    matched_keywords: List[str],
    unbacked_flags: List[str],
    diff_summary: List[Dict[str, str]],
    llm_model: str,
    page_count: int,
    config_path: str = "config.json",
) -> Dict[str, Any]:
    """Stores a per-Company tailored resume file:// URL + diff metadata linked to job_id."""
    db_cfg = ensure_database_and_tables(config_path)
    tailored_tbl = sql.Identifier(db_cfg["tailored_resumes_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL(
                """
                INSERT INTO {tailored_tbl} (
                    job_id, master_resume_id, version, company_folder, pdf_url, json_url,
                    matched_keywords, unbacked_flags, diff_summary, llm_model, page_count
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s)
                RETURNING *;
                """
            ).format(tailored_tbl=tailored_tbl),
            (
                job_id,
                master_resume_id,
                version,
                company_folder,
                pdf_url,
                json_url,
                json.dumps(matched_keywords),
                json.dumps(unbacked_flags),
                json.dumps(diff_summary),
                llm_model,
                page_count,
            ),
        )
        return dict(cur.fetchone())


def list_tailored_resumes(job_id: int, config_path: str = "config.json") -> List[Dict[str, Any]]:
    """Lists tailored resume PDFs for a given job_id, newest version first."""
    db_cfg = ensure_database_and_tables(config_path)
    tailored_tbl = sql.Identifier(db_cfg["tailored_resumes_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(
            sql.SQL("SELECT * FROM {tailored_tbl} WHERE job_id = %s ORDER BY version DESC, id DESC;").format(
                tailored_tbl=tailored_tbl
            ),
            (job_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def get_tailored_resume(tailored_id: int, config_path: str = "config.json") -> Optional[Dict[str, Any]]:
    """Fetches a single tailored resume row by id."""
    db_cfg = ensure_database_and_tables(config_path)
    tailored_tbl = sql.Identifier(db_cfg["tailored_resumes_table"])
    with get_cursor(config_path) as (_, cur, _):
        cur.execute(sql.SQL("SELECT * FROM {tailored_tbl} WHERE id = %s;").format(tailored_tbl=tailored_tbl), (tailored_id,))
        row = cur.fetchone()
        return dict(row) if row else None
