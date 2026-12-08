#!/usr/bin/env python3
"""
Cold Outreach & Gmail MCP Bridge Service
----------------------------------------
Generates role-specific cold outreach emails and LinkedIn connection notes
from scraped Job Descriptions stored in PostgreSQL, constructs Gmail MCP-ready
tool payloads, pushes drafts to `[Gmail]/Drafts` via IMAP, reads follow-ups
from `INBOX` via IMAP (when triggered directly), and sends single SMTP emails.
"""

import email
import imaplib
import smtplib
import time
from email.header import decode_header
from email.message import EmailMessage
from typing import Any, Dict, List


def _decode_mime_header(value: str) -> str:
    """Decodes MIME-encoded email subject/sender headers cleanly."""
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(str(chunk))
    return "".join(decoded).strip()


def draft_cold_outreach(
    job_row: Dict[str, Any],
    candidate_profile: Dict[str, Any],
    recipient_name: str = "",
    recipient_role: str = "Engineering Manager",
    recipient_email: str = "",
) -> Dict[str, Any]:
    """Builds a personalized cold email, LinkedIn connection note, and Gmail MCP payload."""
    company = job_row.get("company", "the engineering team")
    title = job_row.get("title", "Backend Engineer")
    apply_url = job_row.get("apply_url", "")
    tech_stack: List[str] = job_row.get("tech_stack") or ["Python", "PostgreSQL"]
    competencies: List[str] = job_row.get("sde_competencies") or ["Backend Systems Architecture"]
    reqs: List[str] = job_row.get("extracted_requirements") or []

    full_name = candidate_profile.get("full_name", "Gunasridhar")
    yoe = candidate_profile.get("years_of_experience", "2+ years")
    github_url = candidate_profile.get("github_url", "")
    linkedin_url = candidate_profile.get("linkedin_url", "")
    highlights: List[str] = candidate_profile.get("key_highlights") or [
        "Built high-concurrency backend microservices with Python, FastAPI, Rust, and PostgreSQL"
    ]

    top_techs = ", ".join(tech_stack[:4])
    top_comp = competencies[0] if competencies else "Backend Engineering"
    req_hook = reqs[0] if reqs else f"scalable backend services with {top_techs}"

    greeting = f"Hi {recipient_name.strip()}," if recipient_name.strip() else f"Hi {company} Engineering Team,"
    subject = f"{full_name} — Backend / Systems Engineer ({top_techs}) | Re: {title}"

    bullet_lines = "\n".join([f"- {h}" for h in highlights[:2]])
    links_line = " | ".join([u for u in [github_url, linkedin_url] if u])

    body = (
        f"{greeting}\n\n"
        f"I recently applied for the {title} opening at {company} ({apply_url}) and wanted to reach out directly. "
        f"I noticed the team is focused on {req_hook}, which overlaps closely with my {yoe} of production work in {top_comp}.\n\n"
        f"Quick highlights:\n{bullet_lines}\n\n"
        f"If helpful, I'd love to share a concise walkthrough or code samples. "
        f"{('Links: ' + links_line) if links_line else ''}\n\n"
        f"Thanks,\n{full_name}"
    ).strip()

    linkedin_note = (
        f"Hi {recipient_name.strip() or 'there'}, I applied for {title} at {company}. "
        f"I have {yoe} building {top_techs} backend systems and would love to connect!"
    )
    if len(linkedin_note) > 295:
        linkedin_note = linkedin_note[:292] + "..."

    mcp_payload = build_gmail_mcp_payload(
        recipient_email=recipient_email,
        subject=subject,
        body=body,
        job_row=job_row,
        action="create_draft",
    )

    return {
        "job_id": job_row.get("id"),
        "recipient_name": recipient_name.strip(),
        "recipient_role": recipient_role.strip() or "Engineering Manager",
        "recipient_email": recipient_email.strip(),
        "channel": "GMAIL_MCP",
        "subject": subject,
        "body": body,
        "linkedin_note": linkedin_note,
        "status": "DRAFT",
        "mcp_payload": mcp_payload,
    }


def build_gmail_mcp_payload(
    recipient_email: str,
    subject: str,
    body: str,
    job_row: Dict[str, Any],
    action: str = "create_draft",
) -> Dict[str, Any]:
    """Builds a structured JSON payload ready for a Gmail MCP server/plugin tool call."""
    tool_name = "gmail_create_draft" if action == "create_draft" else "gmail_send_message"
    return {
        "mcp_target": "gmail",
        "recommended_tool": tool_name,
        "arguments": {
            "to": recipient_email.strip(),
            "subject": subject,
            "body": body,
        },
        "metadata": {
            "job_id": job_row.get("id") or job_row.get("job_id"),
            "company": job_row.get("job_company") or job_row.get("company", ""),
            "title": job_row.get("job_title") or job_row.get("title", ""),
            "apply_url": job_row.get("job_apply_url") or job_row.get("apply_url", ""),
        },
    }


def save_gmail_draft_imap(
    email_cfg: Dict[str, Any],
    recipient_email: str,
    subject: str,
    body: str,
) -> str:
    """Appends a real email draft into `[Gmail]/Drafts` via IMAP SSL without sending it."""
    sender = email_cfg.get("sender_email", "").strip()
    password = email_cfg.get("sender_password", "").strip()
    if not sender or not password:
        raise ValueError("Gmail sender_email and sender_password (App Password) are required in config.json.")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient_email.strip() or sender
    msg["Subject"] = subject
    msg.set_content(body)

    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        imap.login(sender, password)
        status, data = imap.append(
            '"[Gmail]/Drafts"',
            "\\Draft",
            imaplib.Time2Internaldate(time.time()),
            msg.as_bytes(),
        )
        if status != "OK":
            raise RuntimeError(f"IMAP APPEND failed: {status} {data}")
        return f"imap-draft:{int(time.time())}"
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def scan_gmail_followups_imap(
    email_cfg: Dict[str, Any],
    targets: List[Dict[str, Any]],
    max_recent: int = 40,
) -> List[Dict[str, Any]]:
    """
    Scans recent INBOX headers via IMAP SSL for replies or interview invites
    matching applied companies. Serves as a built-in fallback alongside Gmail MCP sync.
    """
    sender = email_cfg.get("sender_email", "").strip()
    password = email_cfg.get("sender_password", "").strip()
    if not sender or not password:
        raise ValueError("Gmail sender_email and sender_password are required in config.json.")

    if not targets:
        return []

    matches: List[Dict[str, Any]] = []
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    try:
        imap.login(sender, password)
        imap.select("INBOX", readonly=True)
        status, msg_nums = imap.search(None, "ALL")
        if status != "OK" or not msg_nums or not msg_nums[0]:
            return []

        ids = msg_nums[0].split()
        recent_ids = ids[-max_recent:]

        recent_headers: List[Dict[str, str]] = []
        for num in reversed(recent_ids):
            st, msg_data = imap.fetch(num, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
            if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            raw_hdr = msg_data[0][1]
            parsed = email.message_from_bytes(raw_hdr)
            from_hdr = _decode_mime_header(parsed.get("From", ""))
            subj_hdr = _decode_mime_header(parsed.get("Subject", ""))
            date_hdr = parsed.get("Date", "")
            msg_id = parsed.get("Message-ID", "")
            # Ignore self-sent job digest notifications
            if "Job Matches Digest:" in subj_hdr:
                continue
            recent_headers.append(
                {
                    "from": from_hdr,
                    "subject": subj_hdr,
                    "date": date_hdr,
                    "message_id": msg_id,
                    "haystack": f"{from_hdr} {subj_hdr}".lower(),
                }
            )

        for t in targets:
            comp = t["company"].strip().lower()
            if len(comp) < 3:
                continue
            for hdr in recent_headers:
                if comp in hdr["haystack"]:
                    matches.append(
                        {
                            "application_id": t["application_id"],
                            "company": t["company"],
                            "title": t["title"],
                            "from": hdr["from"],
                            "subject": hdr["subject"],
                            "date": hdr["date"],
                            "message_id": hdr["message_id"],
                        }
                    )
                    break
        return matches
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def send_smtp_email(
    email_cfg: Dict[str, Any],
    recipient_email: str,
    subject: str,
    body: str,
) -> str:
    """Sends a single outreach email via Gmail SMTP when explicitly approved."""
    if not email_cfg.get("enable_smtp", False):
        raise ValueError("SMTP is disabled in config.json (`enable_smtp: false`).")

    sender = email_cfg.get("sender_email", "").strip()
    password = email_cfg.get("sender_password", "").strip()
    host = email_cfg.get("smtp_server", "smtp.gmail.com")
    port = int(email_cfg.get("smtp_port", 587))
    target = recipient_email.strip()
    if not target:
        raise ValueError("Recipient email is required before sending via SMTP.")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = target
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(host, port) as server:
        server.starttls()
        server.login(sender, password)
        server.send_message(msg)

    return f"smtp-sent:{int(time.time())}"
