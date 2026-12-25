"""Shared Case Guardian orchestrator for Web and WhatsApp channels."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.ai_service import extract_case_info
from app.database import get_conversation, reset_conversation, save_case, upsert_conversation
from app.drafting import generate_draft
from app.router import load_rules, route_case
from app.schemas import CaseInput, ExtractedCaseData, IntakeAndScoreResponse
from app.scorer import score_case

_RESET_COMMANDS = {"new", "restart", "reset", "start over"}
_GREETINGS = {"hi", "hello", "hey", "namaste", "start"}
_SKIP_WORDS = {"skip", "none", "no", "na", "n/a", "dont have", "don't have", "no ref"}


def process_case(
    case_input: CaseInput,
    gemini_client: Any | None = None,
    mock_ai_response: dict[str, Any] | str | None = None,
    db_path: str | Path | None = None,
    extracted: ExtractedCaseData | None = None,
    user_id: str | None = None,
    channel: str = "web",
) -> IntakeAndScoreResponse:
    """
    Shared Phase 1 pipeline used by BOTH Web and WhatsApp:
    Input -> AI extraction -> Jurisdiction routing -> Risk scoring -> Draft generation -> SQLite save.
    """
    if extracted is None:
        extracted = extract_case_info(
            case_input,
            gemini_client=gemini_client,
            mock_response=mock_ai_response,
        )
    routing = route_case(case_input, extracted)
    risk_report = score_case(case_input, extracted, routing)
    draft = generate_draft(case_input, extracted, routing, risk_report)
    case_id = save_case(
        case_input,
        extracted,
        routing,
        risk_report,
        draft,
        db_path=db_path,
        user_id=user_id,
        channel=channel,
    )

    return IntakeAndScoreResponse(
        case_id=case_id,
        input=case_input,
        extracted=extracted,
        routing=routing,
        risk_report=risk_report,
        draft=draft,
    )


def _format_case_reply(result: IntakeAndScoreResponse) -> str:
    """Format a concise WhatsApp summary of the routed authority, score, and RTI draft."""
    authority_name = result.routing.authority.name if result.routing.authority else "To be confirmed"
    lines = [
        f"Case #{result.case_id} ready!",
        f"Authority: {authority_name} ({result.routing.jurisdiction})",
    ]
    if result.routing.priority_applied:
        lines.append("Note: Central authority takes priority over your location.")
    lines.append(
        f"Readiness Score: {result.risk_report.score}/100 ({result.risk_report.risk_level} risk)"
    )

    if result.draft.reference_numbers_included:
        lines.append(f"Reference(s): {', '.join(result.draft.reference_numbers_included)}")

    lines.append("")
    lines.append("RTI Questions:")
    for idx, question in enumerate(result.draft.questions, start=1):
        lines.append(f"{idx}. {question}")

    if result.risk_report.issues:
        lines.append("")
        lines.append("Before filing, note:")
        for issue in result.risk_report.issues[:3]:
            lines.append(f"- {issue.message}")

    lines.append("")
    lines.append("Reply 'new' to start another RTI request.")
    return "\n".join(lines)


def _media_note(message: dict[str, Any], downloaded_media: dict[str, Any] | None) -> str | None:
    msg_type = message.get("type")
    if msg_type not in ("image", "audio", "document"):
        return None
    label = "voice note" if message.get("is_voice") else msg_type
    if downloaded_media:
        return (
            f"Attached {label}: {downloaded_media.get('filename')} "
            f"({downloaded_media.get('mime_type')}, saved locally)."
        )
    return f"Attached {label} (media_id: {message.get('media_id')})."


def _looks_like_reference(text: str) -> list[str]:
    cleaned = text.strip()
    if cleaned.lower() in _SKIP_WORDS:
        return []
    tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9/-]{3,24}", cleaned)
    return [tok for tok in tokens if any(ch.isdigit() for ch in tok)]


def _match_only_state(text: str) -> str | None:
    """Return canonical state/UT name when a short reply is just a state/city name."""
    cleaned = text.strip().lower()
    if not cleaned:
        return None
    _, state_aliases = load_rules()
    for canonical, aliases in state_aliases.items():
        if cleaned == canonical.lower() or cleaned in {a.lower() for a in aliases}:
            return canonical
    return None


def handle_whatsapp_message(
    message: dict[str, Any],
    downloaded_media: dict[str, Any] | None = None,
    gemini_client: Any | None = None,
    mock_ai_response: dict[str, Any] | str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Advance a WhatsApp sender's multi-turn conversation stored in SQLite.

    Conversation steps:
    1. awaiting_issue      -> ask about the issue
    2. awaiting_department -> ask for department (if unknown)
    3. awaiting_state      -> ask for state/UT (only if needed)
    4. awaiting_reference  -> ask for reference number (or 'skip')
    5. completed           -> run shared `process_case()` and send draft + risk score
    """
    sender_id = message["sender_id"]
    raw_text = (message.get("body") or "").strip()
    lowered = raw_text.lower()

    note = _media_note(message, downloaded_media)

    if lowered in _RESET_COMMANDS:
        reset_conversation(sender_id, db_path=db_path)
        upsert_conversation(sender_id, stage="awaiting_issue", db_path=db_path)
        return {
            "sender_id": sender_id,
            "stage": "awaiting_issue",
            "reply": (
                "Started a new RTI request. Please briefly describe your issue "
                "(you can also attach an image, voice note, or PDF document)."
            ),
            "case_result": None,
        }

    state = get_conversation(sender_id, db_path=db_path) or {
        "sender_id": sender_id,
        "stage": "awaiting_issue",
        "issue_text": None,
        "department_hint": None,
        "state_hint": None,
        "reference_numbers": [],
        "media_notes": [],
        "last_case_id": None,
    }

    # After completion, any non-greeting starts a fresh request automatically.
    if state["stage"] == "completed":
        state = {
            "sender_id": sender_id,
            "stage": "awaiting_issue",
            "issue_text": None,
            "department_hint": None,
            "state_hint": None,
            "reference_numbers": [],
            "media_notes": [],
            "last_case_id": None,
        }

    media_notes = list(state["media_notes"])
    if note:
        media_notes.append(note)

    issue_text = state["issue_text"]
    department_hint = state["department_hint"]
    state_hint = state["state_hint"]
    reference_numbers = list(state["reference_numbers"])
    skip_reference = False
    stage = state["stage"]

    if stage == "awaiting_issue":
        if not raw_text or lowered in _GREETINGS:
            upsert_conversation(
                sender_id=sender_id,
                stage="awaiting_issue",
                issue_text=issue_text,
                department_hint=department_hint,
                state_hint=state_hint,
                reference_numbers=reference_numbers,
                media_notes=media_notes,
                db_path=db_path,
            )
            ack = f"I received your attachment ({note}). " if note else ""
            return {
                "sender_id": sender_id,
                "stage": "awaiting_issue",
                "reply": (
                    f"{ack}Hello! I am Case Guardian for FileMyRTI.com. "
                    "Please describe your issue and what information or records you need."
                ),
                "case_result": None,
            }
        issue_text = raw_text
    elif stage == "awaiting_department":
        if raw_text:
            maybe_state = _match_only_state(raw_text)
            maybe_refs = _looks_like_reference(raw_text)
            if maybe_state:
                state_hint = maybe_state
            elif maybe_refs and len(raw_text.split()) <= 2:
                reference_numbers = list(dict.fromkeys([*reference_numbers, *maybe_refs]))
            else:
                department_hint = raw_text
        elif note:
            upsert_conversation(
                sender_id=sender_id,
                stage="awaiting_department",
                issue_text=issue_text,
                department_hint=department_hint,
                state_hint=state_hint,
                reference_numbers=reference_numbers,
                media_notes=media_notes,
                db_path=db_path,
            )
            return {
                "sender_id": sender_id,
                "stage": "awaiting_department",
                "reply": f"Saved your attachment ({note}). Please reply with the department or authority name.",
                "case_result": None,
            }
    elif stage == "awaiting_state":
        if raw_text:
            maybe_refs = _looks_like_reference(raw_text)
            if maybe_refs and len(raw_text.split()) <= 2 and not _match_only_state(raw_text):
                reference_numbers = list(dict.fromkeys([*reference_numbers, *maybe_refs]))
            else:
                state_hint = raw_text
    elif stage == "awaiting_reference":
        if lowered in _SKIP_WORDS:
            skip_reference = True
        else:
            found_refs = _looks_like_reference(raw_text)
            if found_refs:
                reference_numbers = list(dict.fromkeys([*reference_numbers, *found_refs]))
            elif raw_text:
                reference_numbers = list(dict.fromkeys([*reference_numbers, raw_text]))
            else:
                skip_reference = True

    description_parts = [issue_text or ""]
    if media_notes:
        description_parts.extend(media_notes)
    full_description = "\n".join(part for part in description_parts if part).strip()

    probe_input = CaseInput(
        description=full_description,
        department_hint=department_hint,
        applicant_state=state_hint,
        reference_numbers=reference_numbers,
    )

    # Reuse Phase 1 extraction and routing to decide the next conversation step.
    extracted = extract_case_info(
        probe_input,
        gemini_client=gemini_client,
        mock_response=mock_ai_response,
    )
    if extracted.reference_numbers:
        reference_numbers = list(dict.fromkeys([*reference_numbers, *extracted.reference_numbers]))
        probe_input = probe_input.model_copy(update={"reference_numbers": reference_numbers})

    routing = route_case(probe_input, extracted)

    if routing.jurisdiction == "Unknown":
        if not routing.matched_authorities:
            next_stage = "awaiting_department"
            prefixes: list[str] = []
            if state_hint and _match_only_state(raw_text):
                prefixes.append(f"Noted state: {state_hint}.")
            if _looks_like_reference(raw_text) and len(raw_text.split()) <= 2:
                prefixes.append(f"Saved reference number: {', '.join(_looks_like_reference(raw_text))}.")
            prefix = (" ".join(prefixes) + " ") if prefixes else ""
            reply = (
                f"{prefix}Which government department or public authority holds your records? "
                "(For example: EPFO, Passport Seva, Income Tax, Indian Railways, CBSE, UIDAI, "
                "or a state department like Revenue / Municipal / Police.)"
            )
        else:
            next_stage = "awaiting_state"
            reply = routing.clarification_question or "Which state or Union Territory is this department in?"

        upsert_conversation(
            sender_id=sender_id,
            stage=next_stage,
            issue_text=issue_text,
            department_hint=department_hint,
            state_hint=state_hint,
            reference_numbers=reference_numbers,
            media_notes=media_notes,
            db_path=db_path,
        )
        return {
            "sender_id": sender_id,
            "stage": next_stage,
            "reply": reply,
            "case_result": None,
        }

    # Authority is resolved (Central automatically skips asking for state).
    if not reference_numbers and not skip_reference:
        authority_name = routing.authority.name if routing.authority else routing.jurisdiction
        upsert_conversation(
            sender_id=sender_id,
            stage="awaiting_reference",
            issue_text=issue_text,
            department_hint=department_hint,
            state_hint=state_hint,
            reference_numbers=reference_numbers,
            media_notes=media_notes,
            db_path=db_path,
        )
        return {
            "sender_id": sender_id,
            "stage": "awaiting_reference",
            "reply": (
                f"Got it — this looks like {authority_name} ({routing.jurisdiction}). "
                "Please share any application, claim, file, PNR, or reference number "
                "(or reply 'skip' if you do not have one)."
            ),
            "case_result": None,
        }

    # All required turns complete -> execute the shared Phase 1 pipeline without re-calling AI!
    result = process_case(
        probe_input,
        gemini_client=gemini_client,
        mock_ai_response=mock_ai_response,
        db_path=db_path,
        extracted=extracted,
        user_id=sender_id,
        channel="whatsapp",
    )
    upsert_conversation(
        sender_id=sender_id,
        stage="completed",
        issue_text=issue_text,
        department_hint=department_hint,
        state_hint=state_hint,
        reference_numbers=reference_numbers,
        media_notes=media_notes,
        last_case_id=result.case_id,
        db_path=db_path,
    )
    return {
        "sender_id": sender_id,
        "stage": "completed",
        "reply": _format_case_reply(result),
        "case_result": result,
    }
