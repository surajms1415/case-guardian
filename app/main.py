"""FastAPI entrypoint for Case Guardian (Web + WhatsApp + Tracking & Appeals)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.appeals import analyze_reply, extract_text_from_upload, generate_first_appeal
from app.database import (
    get_case,
    get_whatsapp_message_by_wamid,
    init_db,
    list_cases,
    list_whatsapp_messages,
    save_reply_check,
    save_whatsapp_message,
    update_case_tracking,
)
from app.orchestrator import handle_whatsapp_message, process_case
from app.scheduler import create_scheduler, read_outbox, run_due_reminders
from app.schemas import (
    CaseInput,
    CheckReplyResponse,
    IntakeAndScoreResponse,
    TrackRequest,
    TrackResponse,
)
from app.tracking import calculate_rti_deadlines, parse_iso_date
from app.whatsapp import (
    SUPPORTED_MEDIA_TYPES,
    download_whatsapp_media,
    parse_webhook_messages,
    send_text_message,
    verify_signature,
    verify_webhook_token,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    scheduler = None
    disable = os.getenv("CASE_GUARDIAN_DISABLE_SCHEDULER", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not disable:
        scheduler = create_scheduler()
        scheduler.start()
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)


app = FastAPI(
    title="Case Guardian",
    description=(
        "RTI intake, jurisdiction routing, risk scoring, drafting, WhatsApp Cloud API, "
        "deadline tracking, reply analysis, and First Appeal preparation for FileMyRTI.com."
    ),
    version="0.3.0",
    lifespan=lifespan,
)


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "case-guardian"}


@app.post("/intake-and-score", response_model=IntakeAndScoreResponse)
def intake_and_score(case_input: CaseInput) -> IntakeAndScoreResponse:
    """
    Web intake endpoint sharing the same orchestrator pipeline as WhatsApp:
    Input -> AI extraction -> Jurisdiction routing -> Risk scoring -> Draft generation -> JSON response.
    """
    return process_case(case_input)


@app.post("/track-30d", response_model=TrackResponse)
def track_rti_case(req: TrackRequest) -> TrackResponse:
    """Calculate statutory RTI response deadline, save tracking dates, and enable reminders."""
    existing = get_case(req.case_id)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"Case {req.case_id} not found")

    try:
        dates = calculate_rti_deadlines(
            filing_date_str=req.filing_date,
            life_or_liberty=req.life_or_liberty,
            transferred_under_6_3=req.transferred_under_6_3,
            involves_third_party=req.involves_third_party,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid filing_date (expected YYYY-MM-DD): {exc}")

    updated = update_case_tracking(
        case_id=req.case_id,
        filing_date=str(dates["filing_date"]),
        due_date=str(dates["due_date"]),
        day_15_date=str(dates["day_15_date"]),
        appeal_eligible_date=str(dates["first_appeal_eligible_date"]),
        appeal_deadline_date=str(dates["first_appeal_deadline_date"]),
        response_days=int(dates["response_days"]),
        statutory_basis=str(dates["statutory_basis"]),
        user_id=req.user_id,
        authority=req.authority,
        channel=req.channel,
        status="tracking",
    )
    assert updated is not None

    return TrackResponse(
        case_id=updated["case_id"],
        user_id=updated["user_id"],
        authority=updated["authority"] or "To be confirmed",
        channel=updated["channel"],
        status=updated["status"],
        filing_date=str(dates["filing_date"]),
        day_15_date=str(dates["day_15_date"]),
        due_date=str(dates["due_date"]),
        first_appeal_eligible_date=str(dates["first_appeal_eligible_date"]),
        first_appeal_deadline_date=str(dates["first_appeal_deadline_date"]),
        response_days=int(dates["response_days"]),
        statutory_basis=str(dates["statutory_basis"]),
        tracking_enabled=True,
    )


@app.post("/check-reply", response_model=CheckReplyResponse)
async def check_reply(request: Request) -> CheckReplyResponse:
    """
    Analyze a government RTI reply (JSON `reply_text` or multipart uploaded PDF/TXT document),
    classify each original question, and draft a First Appeal (never auto-submitted) if needed.
    """
    content_type = request.headers.get("content-type", "").lower()
    reply_text = ""
    reply_date_str: str | None = None
    case_id_raw: str | int | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        case_id_raw = form.get("case_id")
        reply_date_str = str(form.get("reply_date")).strip() if form.get("reply_date") else None
        text_field = form.get("reply_text")
        if text_field:
            reply_text = str(text_field).strip()
        upload = form.get("reply_file")
        if upload is not None and hasattr(upload, "read"):
            file_bytes = await upload.read()
            if file_bytes:
                try:
                    extracted_text = extract_text_from_upload(upload.filename or "reply.txt", file_bytes)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                reply_text = f"{reply_text}\n{extracted_text}".strip() if reply_text else extracted_text
    else:
        body = await request.json()
        case_id_raw = body.get("case_id")
        reply_text = str(body.get("reply_text") or "").strip()
        reply_date_str = str(body.get("reply_date")).strip() if body.get("reply_date") else None

    if case_id_raw is None:
        raise HTTPException(status_code=400, detail="case_id is required.")
    try:
        case_id = int(case_id_raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="case_id must be an integer.")

    case_record = get_case(case_id)
    if case_record is None:
        raise HTTPException(status_code=404, detail=f"Case {case_id} not found")

    if not reply_text:
        raise HTTPException(status_code=400, detail="Provide reply_text or upload a non-empty reply_file.")

    parsed_reply_date = None
    if reply_date_str:
        try:
            parsed_reply_date = parse_iso_date(reply_date_str)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid reply_date (expected YYYY-MM-DD): {exc}")

    analysis = analyze_reply(case_record, reply_text=reply_text, reply_date=parsed_reply_date)
    first_appeal = None
    if analysis.appeal_recommended:
        first_appeal = generate_first_appeal(
            case_record,
            analysis,
            reply_date=parsed_reply_date,
        )

    new_status = "answered" if analysis.overall_status == "fully_answered" and not analysis.is_late_reply else "appeal_recommended"
    save_reply_check(
        case_id=case_id,
        status=new_status,
        reply_date=parsed_reply_date.isoformat() if parsed_reply_date else None,
        reply_text=reply_text,
        analysis_dict=analysis.model_dump(),
        first_appeal_dict=first_appeal.model_dump() if first_appeal else None,
    )

    return CheckReplyResponse(
        case_id=case_id,
        status=new_status,
        reply_date=parsed_reply_date.isoformat() if parsed_reply_date else None,
        analysis=analysis,
        first_appeal=first_appeal,
    )


@app.post("/reminders/run")
def trigger_reminders(as_of_date: str | None = Query(default=None)) -> dict:
    """Run due reminder checks on demand (writes to outbox.jsonl in demo mode)."""
    try:
        emitted = run_due_reminders(as_of_date=as_of_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid as_of_date (expected YYYY-MM-DD): {exc}")
    return {"status": "ok", "count": len(emitted), "reminders": emitted}


@app.get("/outbox")
def get_outbox_entries() -> list[dict]:
    """Return demo reminder entries recorded in outbox.jsonl."""
    return read_outbox()


@app.get("/webhook")
def verify_whatsapp_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Meta WhatsApp Cloud API webhook verification endpoint."""
    if not verify_webhook_token(hub_mode, hub_verify_token) or hub_challenge is None:
        raise HTTPException(status_code=403, detail="Webhook verification failed")
    return PlainTextResponse(content=hub_challenge, status_code=200)


@app.post("/webhook")
async def receive_whatsapp_webhook(request: Request) -> dict:
    """
    Receive Meta WhatsApp Cloud API webhook events:
    1. Verify X-Hub-Signature-256 (HMAC SHA256).
    2. Extract messages, sender ID, and wamid.
    3. Deduplicate using wamid in SQLite.
    4. Download image/audio/PDF media by media ID before processing.
    5. Run through shared orchestrator (reusing Phase 1 AI/routing/scoring/drafting).
    6. Send reply (or record in mock mode) and return HTTP 200.
    """
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    if not verify_signature(raw_body, signature):
        raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256 signature")

    payload = await request.json()
    messages = parse_webhook_messages(payload)
    results: list[dict] = []

    for msg in messages:
        wamid = msg.get("wamid")
        sender_id = msg.get("sender_id", "")
        msg_type = msg.get("type", "unknown")

        if wamid and get_whatsapp_message_by_wamid(wamid) is not None:
            results.append({"wamid": wamid, "sender_id": sender_id, "status": "duplicate"})
            continue

        downloaded_media = None
        if msg_type in SUPPORTED_MEDIA_TYPES and msg.get("media_id"):
            downloaded_media = download_whatsapp_media(
                media_id=msg["media_id"],
                mime_type=msg.get("mime_type"),
                filename=msg.get("filename"),
            )

        _, is_duplicate = save_whatsapp_message(
            sender_id=sender_id,
            direction="in",
            message_type=msg_type,
            wamid=wamid,
            body=msg.get("body"),
            media_id=msg.get("media_id"),
            media_mime_type=msg.get("mime_type"),
            media_filename=msg.get("filename"),
            media_local_path=downloaded_media.get("local_path") if downloaded_media else None,
            raw_payload=msg.get("raw"),
        )
        if is_duplicate:
            results.append({"wamid": wamid, "sender_id": sender_id, "status": "duplicate"})
            continue

        turn = handle_whatsapp_message(msg, downloaded_media=downloaded_media)
        send_result = send_text_message(to=sender_id, body=turn["reply"])

        results.append(
            {
                "wamid": wamid,
                "sender_id": sender_id,
                "type": msg_type,
                "status": "processed",
                "stage": turn["stage"],
                "reply": turn["reply"],
                "case_id": turn["case_result"].case_id if turn["case_result"] else None,
                "media_downloaded": bool(downloaded_media),
                "outbound": send_result,
            }
        )

    return {"status": "ok", "processed": results}


@app.get("/cases")
def get_recent_cases(limit: int = 20) -> list[dict]:
    return list_cases(limit=limit)


@app.get("/cases/{case_id}")
def get_case_by_id(case_id: int) -> dict:
    record = get_case(case_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return record


@app.get("/whatsapp/messages")
def get_whatsapp_messages(sender_id: str | None = None, limit: int = 50) -> list[dict]:
    return list_whatsapp_messages(sender_id=sender_id, limit=limit)
