#!/usr/bin/env python3
"""
Hire Studio: Job Applications, Gmail MCP Sync & Interview Experience Tracker
----------------------------------------------------------------------------
FastAPI backend & REST/MCP-ready API backed by local PostgreSQL 17:
  - `job_applications`
  - `cold_outreach`
  - `interview_experiences` (1-to-many round-wise questions & notes per application_id)
"""

import copy
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import outreach_service
import resume_service
from job_agent import JobFilterAgent, check_posting_live_status

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATIC_DIR = os.path.join(BASE_DIR, "static")


class JobCreateRequest(BaseModel):
    company: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    location: str = "Bengaluru"
    work_model: str = "Hybrid"
    apply_url: str = Field(..., min_length=4)
    tech_stack: List[str] = Field(default_factory=lambda: ["Python", "PostgreSQL"])
    is_dream_company: bool = False
    verified_yoe: str = "1–3 YOE (Verified)"
    date_posted: str = ""
    source: str = "Manual Entry"
    status: str = "DISCOVERED"
    notes: str = ""
    followed_up: bool = False
    follow_up_notes: str = ""
    recruiter_name: str = ""
    recruiter_role: str = ""
    recruiter_email: str = ""
    recruiter_url: str = ""
    jd_text: str = ""


class JobUpdateRequest(BaseModel):
    status: Optional[str] = None
    notes: Optional[str] = None
    followed_up: Optional[bool] = None
    follow_up_notes: Optional[str] = None
    follow_up_source: Optional[str] = None
    gmail_thread_id: Optional[str] = None
    skip_reason: Optional[str] = None
    recruiter_name: Optional[str] = None
    recruiter_role: Optional[str] = None
    recruiter_email: Optional[str] = None
    recruiter_url: Optional[str] = None
    jd_text: Optional[str] = None


class JobFeedbackRequest(BaseModel):
    reason: str = ""
    block_company: bool = False
    exclude_keyword: str = ""


class FollowUpPayload(BaseModel):
    followed_up: bool = True
    follow_up_subject: str = ""
    follow_up_snippet: str = ""
    follow_up_notes: str = ""
    follow_up_source: str = "GMAIL_MCP"
    gmail_thread_id: str = ""
    auto_status: Optional[str] = "REPLIED"


class InterviewRoundCreateRequest(BaseModel):
    round_number: Optional[int] = None
    round_name: str = Field(..., min_length=1)
    round_type: str = "Technical"
    interview_date: str = ""
    interviewer_info: str = ""
    questions_asked: List[str] = Field(default_factory=list)
    experience_notes: str = ""
    difficulty: str = "Medium"
    outcome: str = "Pending"


class InterviewRoundUpdateRequest(BaseModel):
    round_number: Optional[int] = None
    round_name: Optional[str] = None
    round_type: Optional[str] = None
    interview_date: Optional[str] = None
    interviewer_info: Optional[str] = None
    questions_asked: Optional[List[str]] = None
    experience_notes: Optional[str] = None
    difficulty: Optional[str] = None
    outcome: Optional[str] = None


class OutreachGenerateRequest(BaseModel):
    recipient_name: str = ""
    recipient_role: str = "Engineering Manager"
    recipient_email: str = ""


class OutreachSaveRequest(BaseModel):
    id: Optional[int] = None
    job_id: Optional[int] = None
    recipient_name: str = ""
    recipient_role: str = "Engineering Manager"
    recipient_email: str = ""
    channel: str = "GMAIL_MCP"
    subject: str = Field(..., min_length=1)
    body: str = Field(..., min_length=1)
    linkedin_note: str = ""
    status: str = "DRAFT"
    action: str = "create_draft"


class OutreachStatusRequest(BaseModel):
    status: str


class ScanRequest(BaseModel):
    send_digest: bool = False


class ConfigUpdateRequest(BaseModel):
    dream_companies: List[Dict[str, Any]]
    job_sources: Dict[str, bool]
    search_criteria: Dict[str, Any]
    candidate_profile: Dict[str, Any]


class MasterResumeSaveRequest(BaseModel):
    label: str = "Master Resume"
    structured: Dict[str, Any]


class TailorPreviewRequest(BaseModel):
    jd_text: str = ""


class TailorSaveRequest(BaseModel):
    tailored: Dict[str, Any]
    diff_summary: List[Dict[str, str]] = Field(default_factory=list)
    matched_keywords: List[str] = Field(default_factory=list)
    unbacked_flags: List[str] = Field(default_factory=list)
    llm_model: str = ""


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Initializes PostgreSQL database and seeds Master Resume on D:\\Resume cleanly."""
    db.ensure_database_and_tables(CONFIG_PATH)
    try:
        seeded = resume_service.ensure_master_resume_seeded(CONFIG_PATH)
        if not db.get_active_master_resume(CONFIG_PATH):
            db.save_master_resume_record(
                label="Master Resume",
                source_filename="Guna_Resume_Master.pdf",
                pdf_url=seeded["pdf_url"],
                json_url=seeded["json_url"],
                page_count=1,
                config_path=CONFIG_PATH,
            )
    except Exception as exc:
        print(f"[RESUME] Non-fatal master resume seed warning: {exc}")
    yield


app = FastAPI(
    title="Hire Studio — Job Pipeline, Gmail MCP & Interview Tracker",
    version="2.0.0",
    lifespan=lifespan,
)

if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_dashboard():
    """Serves the 3-tab dark studio dashboard."""
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="Dashboard UI static/index.html not found.")
    return FileResponse(index_path)


@app.get("/api/health")
def health_check() -> Dict[str, Any]:
    """Reports PostgreSQL connectivity, table names, and Gmail configuration readiness."""
    try:
        stats = db.get_pipeline_stats(CONFIG_PATH)
        email_cfg = db.get_email_settings(CONFIG_PATH)
        return {
            "ok": True,
            "postgres_connected": True,
            "stats": stats,
            "gmail_configured": bool(email_cfg.get("sender_email") and email_cfg.get("sender_password")),
            "mcp_queue_endpoint": "/api/mcp/queue",
            "gmail_sync_targets_endpoint": "/api/gmail-sync/targets",
        }
    except Exception as exc:
        return {"ok": False, "postgres_connected": False, "error": str(exc)}


@app.get("/api/stats")
def get_stats() -> Dict[str, Any]:
    """Returns live metrics across job_applications, cold_outreach, and interview_experiences."""
    return db.get_pipeline_stats(CONFIG_PATH)


@app.get("/api/jobs")
def get_jobs(
    bucket: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    dream_only: bool = Query(default=False),
    followed_up: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
) -> List[Dict[str, Any]]:
    """Lists job records stored in PostgreSQL."""
    return db.list_jobs(
        config_path=CONFIG_PATH,
        bucket=bucket,
        status=status,
        dream_only=dream_only,
        followed_up=followed_up,
        search=q,
    )


@app.post("/api/jobs")
def create_job(req: JobCreateRequest) -> Dict[str, Any]:
    """Adds a job application directly to PostgreSQL."""
    return db.create_job(req.model_dump(), config_path=CONFIG_PATH)


@app.patch("/api/jobs/{job_id}")
def update_job(job_id: int, req: JobUpdateRequest) -> Dict[str, Any]:
    """Updates status, comments, or follow-up toggle on an application."""
    try:
        updated = db.update_job(
            job_id,
            status=req.status,
            notes=req.notes,
            followed_up=req.followed_up,
            follow_up_notes=req.follow_up_notes,
            follow_up_source=req.follow_up_source,
            gmail_thread_id=req.gmail_thread_id,
            skip_reason=req.skip_reason,
            recruiter_name=req.recruiter_name,
            recruiter_role=req.recruiter_role,
            recruiter_email=req.recruiter_email,
            recruiter_url=req.recruiter_url,
            jd_text=req.jd_text,
            config_path=CONFIG_PATH,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    if not updated:
        raise HTTPException(status_code=404, detail="Job application not found.")
    return db.get_job(job_id, config_path=CONFIG_PATH) or updated


@app.post("/api/jobs/{job_id}/feedback")
def submit_job_feedback(job_id: int, req: JobFeedbackRequest) -> Dict[str, Any]:
    """Records negative feedback on a role (skip reason, block company, or exclude title keyword)."""
    job = db.get_job(job_id, config_path=CONFIG_PATH)
    if not job:
        raise HTTPException(status_code=404, detail="Job application not found.")

    updated = db.update_job(
        job_id,
        status="SKIPPED",
        skip_reason=req.reason.strip() or ("Blocked Company" if req.block_company else "Skipped"),
        config_path=CONFIG_PATH,
    )

    cfg = db.load_config(CONFIG_PATH)
    sc = cfg.setdefault("search_criteria", {})
    changed_cfg = False

    if req.block_company and job.get("company"):
        comp = job["company"].strip()
        blocked = sc.get("blocked_companies") or []
        if not any(str(b).strip().lower() == comp.lower() for b in blocked):
            blocked.append(comp)
            sc["blocked_companies"] = blocked
            changed_cfg = True

    kw = req.exclude_keyword.strip().lower()
    if kw:
        excluded = sc.get("excluded_title_keywords") or []
        if not any(str(k).strip().lower() == kw for k in excluded):
            excluded.append(kw)
            sc["excluded_title_keywords"] = excluded
            changed_cfg = True

    if changed_cfg:
        db.save_config(cfg, CONFIG_PATH)

    return {
        "ok": True,
        "job": db.get_job(job_id, config_path=CONFIG_PATH) or updated,
        "config_updated": changed_cfg,
    }


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int) -> Dict[str, bool]:
    """Deletes a job application (cascading to outreach and interview rounds)."""
    if not db.delete_job(job_id, config_path=CONFIG_PATH):
        raise HTTPException(status_code=404, detail="Job application not found.")
    return {"deleted": True}


@app.post("/api/scan")
def run_job_scan(req: ScanRequest = ScanRequest()) -> Dict[str, Any]:
    """Runs JobFilterAgent across live streams and persists screened 1–3 YOE SDE jobs."""
    agent = JobFilterAgent(config_path=CONFIG_PATH)
    matches = agent.run(send_digest=req.send_digest, persist_db=True)
    return {
        "ok": True,
        "matched_count": len(matches),
        "stats": db.get_pipeline_stats(CONFIG_PATH),
    }


@app.post("/api/jobs/verify-active")
def verify_active_jobs() -> Dict[str, Any]:
    """Checks active New Jobs URLs and auto-skips postings that are closed or 404."""
    active_jobs = db.list_jobs(config_path=CONFIG_PATH, bucket="new")
    closed_jobs: List[Dict[str, Any]] = []

    def _check_one(job: Dict[str, Any]):
        is_open, reason = check_posting_live_status(job.get("apply_url", ""), job.get("company", ""))
        return job, is_open, reason

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_check_one, active_jobs))

    for job, is_open, reason in results:
        if not is_open:
            db.update_job(
                job["id"],
                status="SKIPPED",
                skip_reason=reason,
                config_path=CONFIG_PATH,
            )
            closed_jobs.append({"id": job["id"], "company": job["company"], "title": job["title"], "reason": reason})

    return {
        "ok": True,
        "checked_count": len(active_jobs),
        "closed_count": len(closed_jobs),
        "closed_jobs": closed_jobs,
        "stats": db.get_pipeline_stats(CONFIG_PATH),
    }


# ---------------------------------------------------------------------------
# One-to-Many Interview Experience Rounds (linked by application_id)
# ---------------------------------------------------------------------------

@app.get("/api/applications/{application_id}/interviews")
def get_application_interviews(application_id: int) -> List[Dict[str, Any]]:
    """Lists all interview rounds for an application_id."""
    if not db.get_job(application_id, config_path=CONFIG_PATH):
        raise HTTPException(status_code=404, detail="Application not found.")
    return db.list_interviews(application_id, config_path=CONFIG_PATH)


@app.post("/api/applications/{application_id}/interviews")
def add_interview_round(application_id: int, req: InterviewRoundCreateRequest) -> Dict[str, Any]:
    """Creates a new interview round row linked to application_id."""
    if not db.get_job(application_id, config_path=CONFIG_PATH):
        raise HTTPException(status_code=404, detail="Application not found.")
    return db.create_interview_round(application_id, req.model_dump(), config_path=CONFIG_PATH)


@app.patch("/api/interviews/{round_id}")
def edit_interview_round(round_id: int, req: InterviewRoundUpdateRequest) -> Dict[str, Any]:
    """Updates an existing interview round row."""
    updated = db.update_interview_round(round_id, req.model_dump(exclude_none=True), config_path=CONFIG_PATH)
    if not updated:
        raise HTTPException(status_code=404, detail="Interview round not found.")
    return updated


@app.delete("/api/interviews/{round_id}")
def remove_interview_round(round_id: int) -> Dict[str, bool]:
    """Deletes an interview round row."""
    if not db.delete_interview_round(round_id, config_path=CONFIG_PATH):
        raise HTTPException(status_code=404, detail="Interview round not found.")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Gmail MCP Follow-Up Sync & IMAP Fallback
# ---------------------------------------------------------------------------

@app.get("/api/gmail-sync/targets")
def gmail_sync_targets() -> Dict[str, Any]:
    """Returns applied applications and suggested Gmail search queries for Gmail MCP reads."""
    targets = db.get_gmail_sync_targets(CONFIG_PATH)
    return {
        "count": len(targets),
        "targets": targets,
    }


@app.post("/api/applications/{application_id}/followup")
def record_application_followup(application_id: int, req: FollowUpPayload) -> Dict[str, Any]:
    """
    Records a follow-up event (called by Gmail MCP sync or UI).
    Updates `followed_up`, appends subject/snippet to `follow_up_notes`, and updates status.
    """
    job = db.get_job(application_id, config_path=CONFIG_PATH)
    if not job:
        raise HTTPException(status_code=404, detail="Application not found.")

    notes_parts = []
    if req.follow_up_subject:
        notes_parts.append(f"Subject: {req.follow_up_subject}")
    if req.follow_up_snippet:
        notes_parts.append(f"Summary: {req.follow_up_snippet}")
    if req.follow_up_notes:
        notes_parts.append(req.follow_up_notes)
    combined_notes = "\n".join(notes_parts).strip()

    existing_notes = (job.get("follow_up_notes") or "").strip()
    if combined_notes and existing_notes and combined_notes not in existing_notes:
        final_notes = f"{combined_notes}\n---\n{existing_notes}"
    else:
        final_notes = combined_notes or existing_notes

    next_status = None
    if req.auto_status and req.auto_status in db.VALID_JOB_STATUSES:
        if job.get("status") not in ("INTERVIEWING", "OFFER"):
            next_status = req.auto_status

    updated = db.update_job(
        application_id,
        status=next_status,
        followed_up=req.followed_up,
        follow_up_notes=final_notes,
        follow_up_source=req.follow_up_source or "GMAIL_MCP",
        gmail_thread_id=req.gmail_thread_id or None,
        config_path=CONFIG_PATH,
    )
    return db.get_job(application_id, config_path=CONFIG_PATH) or updated


@app.post("/api/gmail-sync/imap")
def sync_gmail_followups_imap() -> Dict[str, Any]:
    """Scans INBOX headers via IMAP SSL for replies matching applied companies."""
    email_cfg = db.get_email_settings(CONFIG_PATH)
    targets = db.get_gmail_sync_targets(CONFIG_PATH)
    try:
        hits = outreach_service.scan_gmail_followups_imap(email_cfg, targets)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"IMAP follow-up check failed: {exc}") from exc

    updated_ids = []
    for hit in hits:
        app_id = hit["application_id"]
        note_line = f"[{hit['date']}] From: {hit['from']} | Subject: {hit['subject']}"
        db.update_job(
            app_id,
            status="REPLIED",
            followed_up=True,
            follow_up_notes=note_line,
            follow_up_source="GMAIL_IMAP",
            gmail_thread_id=hit.get("message_id", ""),
            config_path=CONFIG_PATH,
        )
        updated_ids.append(app_id)

    return {
        "ok": True,
        "checked_targets": len(targets),
        "matched_count": len(hits),
        "updated_application_ids": updated_ids,
        "matches": hits,
    }


# ---------------------------------------------------------------------------
# Cold Outreach & Gmail MCP Queue
# ---------------------------------------------------------------------------

@app.get("/api/outreach")
def get_outreach_list(
    job_id: Optional[int] = Query(default=None),
    status: Optional[str] = Query(default=None),
) -> List[Dict[str, Any]]:
    """Lists cold outreach drafts and sent logs from PostgreSQL."""
    return db.list_outreach(config_path=CONFIG_PATH, job_id=job_id, status=status)


@app.post("/api/outreach/generate/{job_id}")
def generate_outreach_draft(job_id: int, req: OutreachGenerateRequest) -> Dict[str, Any]:
    """Generates a tailored cold email + LinkedIn note + Gmail MCP payload for a job."""
    job_row = db.get_job(job_id, config_path=CONFIG_PATH)
    if not job_row:
        raise HTTPException(status_code=404, detail="Job not found.")
    cfg = db.load_config(CONFIG_PATH)
    profile = cfg.get("candidate_profile", {})
    email_cfg = db.get_email_settings(CONFIG_PATH)
    resolved_name = req.recipient_name.strip() or (job_row.get("recruiter_name") or "").strip()
    req_role = req.recipient_role.strip()
    scraped_role = (job_row.get("recruiter_role") or "").strip()
    resolved_role = (
        scraped_role
        if (not req.recipient_name.strip() and req_role in ("", "Engineering Manager") and scraped_role)
        else (req_role or scraped_role or "Engineering Manager")
    )
    resolved_email = (
        req.recipient_email.strip()
        or (job_row.get("recruiter_email") or "").strip()
        or email_cfg.get("recipient_email", "")
    )
    draft = outreach_service.draft_cold_outreach(
        job_row=job_row,
        candidate_profile=profile,
        recipient_name=resolved_name,
        recipient_role=resolved_role,
        recipient_email=resolved_email,
    )
    saved = db.save_outreach(draft, config_path=CONFIG_PATH)
    return db.get_outreach(saved["id"], config_path=CONFIG_PATH) or saved


@app.post("/api/outreach")
def save_outreach_record(req: OutreachSaveRequest) -> Dict[str, Any]:
    """Saves or updates an outreach draft and regenerates its Gmail MCP payload."""
    job_row: Dict[str, Any] = {}
    if req.job_id:
        job_row = db.get_job(req.job_id, config_path=CONFIG_PATH) or {}

    payload = req.model_dump()
    payload["mcp_payload"] = outreach_service.build_gmail_mcp_payload(
        recipient_email=req.recipient_email,
        subject=req.subject,
        body=req.body,
        job_row=job_row or {"job_id": req.job_id},
        action=req.action,
    )
    saved = db.save_outreach(payload, config_path=CONFIG_PATH)
    return db.get_outreach(saved["id"], config_path=CONFIG_PATH) or saved


@app.post("/api/outreach/{outreach_id}/queue-mcp")
def queue_for_gmail_mcp(outreach_id: int) -> Dict[str, Any]:
    """Marks an outreach item as `QUEUED_MCP` with a fresh Gmail MCP tool payload."""
    row = db.get_outreach(outreach_id, config_path=CONFIG_PATH)
    if not row:
        raise HTTPException(status_code=404, detail="Outreach record not found.")

    mcp_payload = outreach_service.build_gmail_mcp_payload(
        recipient_email=row.get("recipient_email", ""),
        subject=row["subject"],
        body=row["body"],
        job_row=row,
        action="create_draft",
    )
    updated = db.update_outreach_status(
        outreach_id,
        status="QUEUED_MCP",
        channel="GMAIL_MCP",
        mcp_payload=mcp_payload,
        config_path=CONFIG_PATH,
    )
    return db.get_outreach(updated["id"], config_path=CONFIG_PATH) or updated


@app.post("/api/outreach/{outreach_id}/gmail-draft")
def push_to_gmail_drafts(outreach_id: int) -> Dict[str, Any]:
    """Creates a safe draft inside `[Gmail]/Drafts` via IMAP SSL without sending."""
    row = db.get_outreach(outreach_id, config_path=CONFIG_PATH)
    if not row:
        raise HTTPException(status_code=404, detail="Outreach record not found.")
    email_cfg = db.get_email_settings(CONFIG_PATH)
    try:
        draft_ref = outreach_service.save_gmail_draft_imap(
            email_cfg=email_cfg,
            recipient_email=row.get("recipient_email", ""),
            subject=row["subject"],
            body=row["body"],
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Gmail IMAP draft failed: {exc}") from exc

    db.update_outreach_status(
        outreach_id,
        status="DRAFTED_IN_GMAIL",
        channel="GMAIL_DRAFT_IMAP",
        gmail_message_id=draft_ref,
        config_path=CONFIG_PATH,
    )
    return db.get_outreach(outreach_id, config_path=CONFIG_PATH)


@app.post("/api/outreach/{outreach_id}/send-smtp")
def send_via_smtp(outreach_id: int) -> Dict[str, Any]:
    """Dispatches a single outreach email via Gmail SMTP when explicitly confirmed."""
    row = db.get_outreach(outreach_id, config_path=CONFIG_PATH)
    if not row:
        raise HTTPException(status_code=404, detail="Outreach record not found.")
    email_cfg = db.get_email_settings(CONFIG_PATH)
    try:
        msg_ref = outreach_service.send_smtp_email(
            email_cfg=email_cfg,
            recipient_email=row.get("recipient_email", ""),
            subject=row["subject"],
            body=row["body"],
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"SMTP send failed: {exc}") from exc

    db.update_outreach_status(
        outreach_id,
        status="SENT",
        channel="GMAIL_SMTP",
        gmail_message_id=msg_ref,
        config_path=CONFIG_PATH,
    )
    return db.get_outreach(outreach_id, config_path=CONFIG_PATH)


@app.patch("/api/outreach/{outreach_id}/status")
def set_outreach_status(outreach_id: int, req: OutreachStatusRequest) -> Dict[str, Any]:
    """Manually updates outreach status."""
    try:
        updated = db.update_outreach_status(outreach_id, status=req.status, config_path=CONFIG_PATH)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    if not updated:
        raise HTTPException(status_code=404, detail="Outreach record not found.")
    return db.get_outreach(outreach_id, config_path=CONFIG_PATH) or updated


@app.delete("/api/outreach/{outreach_id}")
def delete_outreach_record(outreach_id: int) -> Dict[str, bool]:
    """Deletes an outreach record from PostgreSQL."""
    if not db.delete_outreach(outreach_id, config_path=CONFIG_PATH):
        raise HTTPException(status_code=404, detail="Outreach record not found.")
    return {"deleted": True}


@app.get("/api/mcp/queue")
def get_gmail_mcp_queue() -> Dict[str, Any]:
    """Returns pending outreach items formatted for Gmail MCP plugin execution."""
    rows = db.list_outreach(config_path=CONFIG_PATH, status="QUEUED_MCP")
    return {
        "count": len(rows),
        "target": "gmail-mcp",
        "items": [
            {
                "outreach_id": r["id"],
                "job_id": r["job_id"],
                "company": r.get("job_company", ""),
                "title": r.get("job_title", ""),
                "mcp_payload": r.get("mcp_payload", {}),
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# Full Config Editor (config.json)
# ---------------------------------------------------------------------------

@app.get("/api/config")
def get_config() -> Dict[str, Any]:
    """Reads UI-editable preferences (excludes Postgres & Gmail credentials, which belong in env vars)."""
    cfg = copy.deepcopy(db.load_config(CONFIG_PATH))
    return {
        "dream_companies": cfg.get("dream_companies", []),
        "job_sources": cfg.get("job_sources", {}),
        "search_criteria": cfg.get("search_criteria", {}),
        "candidate_profile": cfg.get("candidate_profile", {}),
    }


@app.put("/api/config")
def update_config(req: ConfigUpdateRequest) -> Dict[str, Any]:
    """Updates search, dream companies, sources, and profile preferences in config.json."""
    existing_cfg = db.load_config(CONFIG_PATH)
    updates = req.model_dump()
    existing_cfg["dream_companies"] = updates["dream_companies"]
    existing_cfg["job_sources"] = updates["job_sources"]
    existing_cfg["search_criteria"] = updates["search_criteria"]
    existing_cfg["candidate_profile"] = updates["candidate_profile"]
    db.save_config(existing_cfg, CONFIG_PATH)
    return get_config()


# ---------------------------------------------------------------------------
# Master & Per-Company Tailored Resumes (D:\Resume + file:// URLs in DB)
# ---------------------------------------------------------------------------

def _build_master_response() -> Dict[str, Any]:
    seeded = resume_service.ensure_master_resume_seeded(CONFIG_PATH)
    row = db.get_active_master_resume(CONFIG_PATH)
    if not row:
        row = db.save_master_resume_record(
            label="Master Resume",
            source_filename="Guna_Resume_Master.pdf",
            pdf_url=seeded["pdf_url"],
            json_url=seeded["json_url"],
            page_count=1,
            config_path=CONFIG_PATH,
        )
    pdf_path = resume_service.from_file_url(row["pdf_url"]) if row.get("pdf_url") else seeded["pdf_path"]
    return {
        "record": row,
        "structured": seeded["structured"],
        "rendered_html": resume_service.render_resume_html(seeded["structured"]),
        "file_exists": os.path.isfile(pdf_path),
        "resume_root": resume_service.get_resume_root(),
    }


@app.get("/api/resume/master")
def get_master_resume() -> Dict[str, Any]:
    """Returns active Master Resume file:// URL, structured JSON, and HTML preview."""
    return _build_master_response()


@app.put("/api/resume/master")
def update_master_resume(req: MasterResumeSaveRequest) -> Dict[str, Any]:
    """Archives old master, saves structured edits, and re-renders 1-page Master PDF."""
    saved = resume_service.save_master_resume_structured(
        structured=req.structured,
        label=req.label.strip() or "Master Resume",
        source_filename="Guna_Resume_Master.pdf",
    )
    db.save_master_resume_record(
        label=saved["label"],
        source_filename=saved["source_filename"],
        pdf_url=saved["pdf_url"],
        json_url=saved["json_url"],
        page_count=saved["page_count"],
        config_path=CONFIG_PATH,
    )
    return _build_master_response()


@app.post("/api/resume/upload")
async def upload_master_resume(file: UploadFile = File(...)) -> Dict[str, Any]:
    """Uploads a PDF resume into D:\\Resume\\Master\\, archives prior master, and parses structured JSON."""
    raw_bytes = await file.read()
    try:
        saved = resume_service.import_master_pdf(
            pdf_bytes=raw_bytes,
            filename=file.filename or "Master_Resume.pdf",
            config_path=CONFIG_PATH,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err

    db.save_master_resume_record(
        label=saved["label"],
        source_filename=saved["source_filename"],
        pdf_url=saved["pdf_url"],
        json_url=saved["json_url"],
        page_count=saved["page_count"],
        config_path=CONFIG_PATH,
    )
    return _build_master_response()


@app.post("/api/jobs/{job_id}/tailor-resume/preview")
def preview_tailored_resume(job_id: int, req: TailorPreviewRequest) -> Dict[str, Any]:
    """Runs guarded Groq/fallback resume tailoring + returns diff & live HTML preview."""
    job_row = db.get_job(job_id, config_path=CONFIG_PATH)
    if not job_row:
        raise HTTPException(status_code=404, detail="Job not found.")
    if req.jd_text.strip():
        job_row = db.update_job(job_id, jd_text=req.jd_text, config_path=CONFIG_PATH) or job_row
    return resume_service.generate_tailored_preview(
        job_row=job_row,
        jd_override=req.jd_text,
        config_path=CONFIG_PATH,
    )


@app.post("/api/jobs/{job_id}/tailor-resume/save")
def save_tailored_resume(job_id: int, req: TailorSaveRequest) -> Dict[str, Any]:
    """Renders 1-page tailored PDF to D:\\Resume\\Companies\\<Company>\\ and records file:// URL."""
    job_row = db.get_job(job_id, config_path=CONFIG_PATH)
    if not job_row:
        raise HTTPException(status_code=404, detail="Job not found.")
    master_rec = db.get_active_master_resume(CONFIG_PATH)

    saved = resume_service.save_tailored_pdf(
        job_row=job_row,
        tailored_structured=req.tailored,
        diff_summary=req.diff_summary,
        matched_keywords=req.matched_keywords,
        unbacked_flags=req.unbacked_flags,
        llm_model=req.llm_model,
        config_path=CONFIG_PATH,
    )
    record = db.save_tailored_resume_record(
        job_id=job_id,
        master_resume_id=master_rec["id"] if master_rec else None,
        version=saved["version"],
        company_folder=saved["company_folder"],
        pdf_url=saved["pdf_url"],
        json_url=saved["json_url"],
        matched_keywords=saved["matched_keywords"],
        unbacked_flags=saved["unbacked_flags"],
        diff_summary=saved["diff_summary"],
        llm_model=saved["llm_model"],
        page_count=saved["page_count"],
        config_path=CONFIG_PATH,
    )
    if job_row.get("status") == "DISCOVERED":
        db.update_job(job_id, status="TAILORED", config_path=CONFIG_PATH)
    return {
        "record": record,
        "page_count": saved["page_count"],
        "pdf_url": saved["pdf_url"],
        "company_folder": saved["company_folder"],
    }


@app.get("/api/jobs/{job_id}/tailored-resumes")
def get_job_tailored_resumes(job_id: int) -> List[Dict[str, Any]]:
    """Lists tailored resume versions for a job, verifying each local PDF exists."""
    rows = db.list_tailored_resumes(job_id, config_path=CONFIG_PATH)
    for r in rows:
        try:
            p = resume_service.from_file_url(r.get("pdf_url", ""))
            r["file_exists"] = bool(p and os.path.isfile(p))
        except ValueError:
            r["file_exists"] = False
    return rows


@app.get("/api/resumes/file")
def serve_managed_resume_pdf(
    kind: str = Query(default="master"),
    id: Optional[int] = Query(default=None),
):
    """Safely serves a managed Master or Company Tailored PDF inline in the browser."""
    if kind == "master":
        row = db.get_active_master_resume(CONFIG_PATH)
        if not row:
            seeded = resume_service.ensure_master_resume_seeded(CONFIG_PATH)
            target_path = seeded["pdf_path"]
        else:
            target_path = resume_service.from_file_url(row["pdf_url"])
    elif kind == "tailored" and id is not None:
        row = db.get_tailored_resume(id, config_path=CONFIG_PATH)
        if not row:
            raise HTTPException(status_code=404, detail="Tailored resume record not found.")
        target_path = resume_service.from_file_url(row["pdf_url"])
    else:
        raise HTTPException(status_code=400, detail="Invalid resume file query.")

    if not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="PDF file not found on disk.")
    return FileResponse(
        target_path,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{os.path.basename(target_path)}"'},
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
