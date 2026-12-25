"""Minimal Streamlit web interface for Case Guardian (FileMyRTI.com)."""

from __future__ import annotations

from datetime import date
import os
from pathlib import Path
import sys
import uuid

import streamlit as st

# Ensure imports work regardless of whether Streamlit runs from repo root or case_guardian/
_APP_ROOT = Path(__file__).resolve().parent
if str(_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(_APP_ROOT))

# Forward Streamlit Community Cloud secrets into os.environ when present
try:
    for _key in (
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "CASE_GUARDIAN_DB",
        "CASE_GUARDIAN_OUTBOX",
        "WHATSAPP_MOCK_MODE",
        "CASE_GUARDIAN_REMINDER_MODE",
    ):
        if _key in st.secrets and not os.getenv(_key):
            os.environ[_key] = str(st.secrets[_key])
except Exception:
    pass

from app.appeals import analyze_reply, extract_text_from_upload, generate_first_appeal
from app.database import (
    get_case,
    get_conversation,
    init_db,
    list_whatsapp_messages,
    save_reply_check,
    save_whatsapp_message,
    update_case_tracking,
)
from app.orchestrator import handle_whatsapp_message, process_case
from app.scheduler import read_outbox, run_due_reminders
from app.schemas import CaseInput
from app.tracking import calculate_rti_deadlines
from app.whatsapp import download_whatsapp_media, send_text_message

init_db()

st.set_page_config(page_title="Case Guardian — FileMyRTI.com", layout="wide")
st.title("Case Guardian (FileMyRTI.com)")
st.caption("Minimal working interface reusing the shared FastAPI/orchestrator backend.")

if "last_case_id" not in st.session_state:
    st.session_state["last_case_id"] = 1

tab_new, tab_track, tab_reply, tab_wa = st.tabs(
    ["1. New RTI", "2. Track RTI", "3. Check Government Reply", "4. WhatsApp Demo"]
)

# ---------------------------------------------------------------------------
# 1. NEW RTI
# ---------------------------------------------------------------------------
with tab_new:
    st.subheader("New RTI Intake & Draft")
    with st.form("new_rti_form"):
        description = st.text_area(
            "Describe your issue (plain language or regional language)",
            placeholder="Example: My EPFO pension claim submitted in January 2025 under UAN 100987654321 is still pending.",
            height=120,
        )
        col1, col2 = st.columns(2)
        with col1:
            department_hint = st.text_input("Department (optional)", placeholder="EPFO, Passport Seva, BBMP, Revenue...")
            applicant_name = st.text_input("Applicant Name (optional)")
            selected_jurisdiction = st.selectbox(
                "Selected Jurisdiction (optional)",
                options=["Auto-detect", "Central", "State", "UT"],
            )
        with col2:
            applicant_state = st.text_input("State / UT (optional)", placeholder="Karnataka, Telangana, Maharashtra...")
            applicant_address = st.text_input("Applicant Address (optional)")
            reference_text = st.text_input("Reference Numbers (comma-separated, optional)")

        questions_text = st.text_area(
            "Specific Questions (one per line, optional)",
            height=100,
        )
        uploaded_file = st.file_uploader(
            "Attach supporting document (PDF/TXT/Image/Audio, optional)",
            type=["pdf", "txt", "md", "png", "jpg", "jpeg", "ogg", "mp3"],
        )
        submitted = st.form_submit_button("Generate RTI Draft & Score")

    if submitted:
        if not description.strip():
            st.error("Please describe your issue before submitting.")
        else:
            full_description = description.strip()
            if uploaded_file is not None:
                raw_bytes = uploaded_file.getvalue()
                if uploaded_file.name.lower().endswith((".pdf", ".txt", ".md")):
                    try:
                        extracted_doc_text = extract_text_from_upload(uploaded_file.name, raw_bytes)
                        full_description = f"{full_description}\n\nAttached document text ({uploaded_file.name}):\n{extracted_doc_text[:2000]}"
                    except ValueError as exc:
                        st.warning(f"Could not extract text from {uploaded_file.name}: {exc}")
                else:
                    full_description = f"{full_description}\n\nAttached file: {uploaded_file.name}"

            questions = [q.strip() for q in questions_text.splitlines() if q.strip()]
            refs = [r.strip() for r in reference_text.split(",") if r.strip()]
            case_input = CaseInput(
                applicant_name=applicant_name.strip() or None,
                applicant_address=applicant_address.strip() or None,
                applicant_state=applicant_state.strip() or None,
                department_hint=department_hint.strip() or None,
                selected_jurisdiction=None if selected_jurisdiction == "Auto-detect" else selected_jurisdiction,
                description=full_description,
                questions=questions,
                reference_numbers=refs,
            )
            result = process_case(case_input, user_id=applicant_name.strip() or "streamlit-user", channel="web")
            st.session_state["last_case_id"] = result.case_id

            st.success(f"Case #{result.case_id} created and saved to SQLite.")
            m1, m2, m3 = st.columns(3)
            m1.metric("Jurisdiction", result.routing.jurisdiction)
            m2.metric("Risk / Readiness Score", f"{result.risk_report.score}/100")
            m3.metric("Risk Level", result.risk_report.risk_level.upper())

            st.write("**Authority:**", result.routing.authority.name if result.routing.authority else "To be confirmed")
            st.write("**Routing Reason:**", result.routing.reason)
            if result.routing.needs_clarification and result.routing.clarification_question:
                st.warning(result.routing.clarification_question)

            st.write("### Missing Details & Risk Issues")
            if not result.risk_report.issues:
                st.info("No major issues detected.")
            else:
                for issue in result.risk_report.issues:
                    st.write(f"- **[{issue.severity.upper()}] {issue.code} (-{issue.penalty})**: {issue.message} — *Fix:* {issue.suggestion}")

            st.write("### Generated RTI Draft")
            st.write(result.draft.simple_summary)
            st.text_area("Application Text", value=result.draft.application_text, height=320)

# ---------------------------------------------------------------------------
# 2. TRACK RTI
# ---------------------------------------------------------------------------
with tab_track:
    st.subheader("Track RTI Response Deadlines")
    with st.form("track_form"):
        track_case_id = st.number_input("Case ID", min_value=1, value=int(st.session_state["last_case_id"]), step=1)
        filing_date = st.date_input("Filing Date", value=date.today())
        col1, col2, col3 = st.columns(3)
        with col1:
            life_or_liberty = st.checkbox("Life or Liberty (48 hrs / Sec 7(1))")
        with col2:
            transferred = st.checkbox("Transferred under Sec 6(3) (+5 days)")
        with col3:
            third_party = st.checkbox("Third-party info (40 days / Sec 11(3))")
        enable_btn = st.form_submit_button("Enable Tracking")

    if enable_btn:
        existing = get_case(int(track_case_id))
        if existing is None:
            st.error(f"Case #{int(track_case_id)} not found. Create an RTI in Tab 1 first.")
        else:
            dates = calculate_rti_deadlines(
                filing_date_str=filing_date.isoformat(),
                life_or_liberty=life_or_liberty,
                transferred_under_6_3=transferred,
                involves_third_party=third_party,
            )
            updated = update_case_tracking(
                case_id=int(track_case_id),
                filing_date=str(dates["filing_date"]),
                due_date=str(dates["due_date"]),
                day_15_date=str(dates["day_15_date"]),
                appeal_eligible_date=str(dates["first_appeal_eligible_date"]),
                appeal_deadline_date=str(dates["first_appeal_deadline_date"]),
                response_days=int(dates["response_days"]),
                statutory_basis=str(dates["statutory_basis"]),
                status="tracking",
            )
            st.success(f"Tracking enabled for Case #{updated['case_id']} ({updated['authority']}).")
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Day-15 Check", dates["day_15_date"])
            c2.metric("Response Due Date", dates["due_date"])
            c3.metric("First Appeal Eligible", dates["first_appeal_eligible_date"])
            c4.metric("First Appeal Deadline", dates["first_appeal_deadline_date"])
            st.caption(str(dates["statutory_basis"]))

    st.divider()
    st.write("#### Demo Reminder Check (`outbox.jsonl`)")
    sim_date = st.date_input("Simulate Reminder Date", value=date.today(), key="sim_reminder_date")
    if st.button("Run Due Reminders Now"):
        emitted = run_due_reminders(as_of_date=sim_date)
        st.info(f"Generated {len(emitted)} new reminder(s).")
        if emitted:
            st.json(emitted)
    outbox_entries = read_outbox()
    if outbox_entries:
        with st.expander(f"View outbox.jsonl ({len(outbox_entries)} entries)"):
            st.json(outbox_entries)

# ---------------------------------------------------------------------------
# 3. CHECK GOVERNMENT REPLY
# ---------------------------------------------------------------------------
with tab_reply:
    st.subheader("Check Government Reply & Prepare First Appeal")
    with st.form("check_reply_form"):
        reply_case_id = st.number_input("Case ID", min_value=1, value=int(st.session_state["last_case_id"]), step=1, key="reply_case_id")
        reply_date = st.date_input("Reply Receipt Date (optional)", value=date.today(), key="reply_date")
        reply_text_input = st.text_area("Paste Government Reply Text (optional if uploading file)", height=140)
        reply_file = st.file_uploader("Upload Government Reply (PDF or TXT)", type=["pdf", "txt", "md"], key="reply_upload")
        check_btn = st.form_submit_button("Analyze Reply")

    if check_btn:
        case_record = get_case(int(reply_case_id))
        if case_record is None:
            st.error(f"Case #{int(reply_case_id)} not found.")
        else:
            combined_reply = reply_text_input.strip()
            if reply_file is not None:
                try:
                    file_text = extract_text_from_upload(reply_file.name, reply_file.getvalue())
                    combined_reply = f"{combined_reply}\n{file_text}".strip() if combined_reply else file_text
                except ValueError as exc:
                    st.error(str(exc))
                    st.stop()

            if not combined_reply:
                st.error("Provide reply text or upload a PDF/TXT reply file.")
            else:
                analysis = analyze_reply(case_record, reply_text=combined_reply, reply_date=reply_date)
                first_appeal = None
                if analysis.appeal_recommended:
                    first_appeal = generate_first_appeal(case_record, analysis, reply_date=reply_date)

                new_status = (
                    "answered"
                    if analysis.overall_status == "fully_answered" and not analysis.is_late_reply
                    else "appeal_recommended"
                )
                save_reply_check(
                    case_id=int(reply_case_id),
                    status=new_status,
                    reply_date=reply_date.isoformat(),
                    reply_text=combined_reply,
                    analysis_dict=analysis.model_dump(),
                    first_appeal_dict=first_appeal.model_dump() if first_appeal else None,
                )

                st.info(analysis.summary)
                st.write("### Question-wise Analysis")
                for a in analysis.assessments:
                    st.write(
                        f"**Q{a.question_number}. [{a.classification}]** {a.question}\n\n"
                        f"- *Evidence:* {a.evidence}\n"
                        f"- *Explanation:* {a.explanation}"
                    )

                if first_appeal is not None:
                    st.divider()
                    st.write("### First Appeal Grounds & Draft")
                    st.warning(first_appeal.submission_notice)
                    st.write("**Statutory Deadline:**", first_appeal.first_appeal_deadline_date or "N/A")
                    st.write("**Grounds for Appeal:**")
                    for ground in first_appeal.grounds_for_appeal:
                        st.write(f"- {ground}")
                    st.write("**Relevant Statutory Provisions:**")
                    for prov in first_appeal.statutory_provisions:
                        st.write(f"- {prov}")
                    st.write("**Supporting Document Checklist:**")
                    for doc in first_appeal.supporting_document_checklist:
                        st.write(f"- [ ] {doc}")
                    st.text_area("First Appeal Draft Text", value=first_appeal.appeal_text, height=320)

# ---------------------------------------------------------------------------
# 4. WHATSAPP DEMO
# ---------------------------------------------------------------------------
with tab_wa:
    st.subheader("Mock WhatsApp Conversation Demo")
    st.caption("Uses the real `orchestrator.handle_whatsapp_message()` and SQLite conversation state.")

    sender_id = st.text_input("Simulated WhatsApp Sender ID", value="919900001234")

    current_conv = get_conversation(sender_id)
    if current_conv:
        st.caption(
            f"**Current Stage:** `{current_conv['stage']}` | "
            f"**Issue:** {current_conv['issue_text'] or '—'} | "
            f"**Department:** {current_conv['department_hint'] or '—'} | "
            f"**State:** {current_conv['state_hint'] or '—'} | "
            f"**Refs:** {', '.join(current_conv['reference_numbers']) or '—'}"
        )
    else:
        st.caption("**Current Stage:** `awaiting_issue` (no messages yet)")

    with st.form("wa_send_form", clear_on_submit=True):
        wa_text = st.text_input("Incoming message text", placeholder="Example: My application is pending since February 2025.")
        wa_upload = st.file_uploader(
            "Simulate uploaded document/image/audio (optional)",
            type=["pdf", "txt", "png", "jpg", "jpeg", "ogg", "mp3"],
            key="wa_upload",
        )
        send_wa = st.form_submit_button("Send Mock WhatsApp Message")

    reset_wa = st.button("Reset Conversation ('new')")

    if send_wa or reset_wa:
        wamid = f"demo.{uuid.uuid4().hex[:12]}"
        if reset_wa:
            msg = {
                "wamid": wamid,
                "sender_id": sender_id,
                "type": "text",
                "body": "new",
                "media_id": None,
                "mime_type": None,
                "filename": None,
                "is_voice": False,
                "raw": {"id": wamid, "from": sender_id, "type": "text", "text": {"body": "new"}},
            }
            downloaded = None
        else:
            downloaded = None
            msg_type = "text"
            media_id = None
            mime_type = None
            filename = None
            if wa_upload is not None:
                mime_type = wa_upload.type or "application/octet-stream"
                filename = wa_upload.name
                media_id = f"media_{uuid.uuid4().hex[:8]}"
                if mime_type.startswith("image/"):
                    msg_type = "image"
                elif mime_type.startswith("audio/"):
                    msg_type = "audio"
                else:
                    msg_type = "document"
                downloaded = download_whatsapp_media(media_id=media_id, mime_type=mime_type, filename=filename)

            msg = {
                "wamid": wamid,
                "sender_id": sender_id,
                "type": msg_type,
                "body": wa_text.strip() or None,
                "media_id": media_id,
                "mime_type": mime_type,
                "filename": filename,
                "is_voice": msg_type == "audio",
                "raw": {"id": wamid, "from": sender_id, "type": msg_type, "body": wa_text.strip()},
            }

        save_whatsapp_message(
            sender_id=sender_id,
            direction="in",
            message_type=msg["type"],
            wamid=wamid,
            body=msg.get("body"),
            media_id=msg.get("media_id"),
            media_mime_type=msg.get("mime_type"),
            media_filename=msg.get("filename"),
            media_local_path=downloaded.get("local_path") if downloaded else None,
            raw_payload=msg.get("raw"),
        )
        turn = handle_whatsapp_message(msg, downloaded_media=downloaded)
        send_text_message(to=sender_id, body=turn["reply"])
        if turn["case_result"] is not None:
            st.session_state["last_case_id"] = turn["case_result"].case_id
        st.success(f"Stage: {turn['stage']}")
        st.info(turn["reply"])

    history = list_whatsapp_messages(sender_id=sender_id, limit=50)
    st.write("### Conversation History (newest first)")
    if not history:
        st.info("No messages yet for this sender ID.")
    else:
        for row in history:
            role = "USER" if row["direction"] == "in" else "CASE GUARDIAN"
            label = f"**{role}** (`{row['message_type']}`)"
            if row.get("media_filename"):
                label += f" — file: `{row['media_filename']}`"
            st.markdown(label)
            if row.get("body"):
                st.write(row["body"])
            st.divider()
