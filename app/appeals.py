"""Reply analysis and First Appeal drafting for Case Guardian."""

from __future__ import annotations

import io
import json
import os
import re
from datetime import date, timedelta
from typing import Any

from dotenv import load_dotenv

from app.schemas import FirstAppealDraft, ReplyAnalysisResult, ReplyQuestionAssessment
from app.tracking import parse_iso_date

load_dotenv()

DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
ALLOWED_CLASSIFICATIONS = {"ANSWERED", "PARTIALLY_ANSWERED", "UNANSWERED", "DENIED"}

_DENIAL_TERMS = (
    "denied",
    "rejected",
    "refused",
    "exempt",
    "exempted",
    "section 8",
    "section 9",
    "cannot be provided",
    "cannot be disclosed",
    "declined",
    "third party information",
    "personal information",
)

_PARTIAL_TERMS = (
    "partially",
    "partly",
    "under process",
    "still pending",
    "forwarded",
    "transferred",
    "enclosed only",
    "remaining",
    "will be provided",
    "not yet available",
)

_UNANSWERED_TERMS = (
    "no response",
    "no reply",
    "not addressed",
    "no information provided",
    "query ignored",
)

_STOPWORDS = {
    "please", "provide", "copies", "copy", "certified", "official", "records",
    "record", "current", "status", "about", "under", "their", "there", "which",
    "where", "what", "when", "with", "from", "have", "this", "that", "your",
    "into", "regarding", "details", "information", "request", "requested",
}

_REPLY_SYSTEM_PROMPT = """
You are Case Guardian's RTI reply analyst for Indian RTI Act, 2005 applications.
Compare each original RTI question strictly against the provided government reply text.
Classify every question as exactly one of:
- ANSWERED
- PARTIALLY_ANSWERED
- UNANSWERED
- DENIED

Never invent evidence or facts. Quote a short excerpt from the reply as `evidence`.
Return ONLY valid JSON:
{
  "assessments": [
    {
      "question_number": 1,
      "classification": "ANSWERED|PARTIALLY_ANSWERED|UNANSWERED|DENIED",
      "evidence": "exact excerpt or 'No relevant text found in reply.'",
      "explanation": "brief explanation"
    }
  ],
  "summary": "overall plain-language summary"
}
""".strip()

_APPEAL_SYSTEM_PROMPT = """
You are Case Guardian's First Appeal drafting assistant under Section 19(1) of the RTI Act, 2005.
Draft clear, respectful, formal appeal grounds and letter text based ONLY on the facts supplied.
Do NOT invent dates, reference numbers, names, or legal citations beyond the provided statutory provisions.
Return ONLY valid JSON:
{
  "grounds_for_appeal": ["string"],
  "appeal_text": "full formal First Appeal letter text"
}
""".strip()


def extract_text_from_upload(filename: str, content: bytes) -> str:
    """Extract text from an uploaded PDF or plain-text reply document."""
    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        from PyPDF2 import PdfReader

        reader = PdfReader(io.BytesIO(content))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = "\n".join(pages).strip()
        if not text:
            raise ValueError("Uploaded PDF contains no extractable text.")
        return text

    if lower.endswith((".txt", ".md", ".csv")):
        text = content.decode("utf-8", errors="replace").strip()
        if not text:
            raise ValueError("Uploaded text document is empty.")
        return text

    raise ValueError(f"Unsupported reply file format '{filename}'. Upload a PDF or TXT file.")


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _call_gemini_json(system_prompt: str, user_prompt: str, api_key: str, model_name: str) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model_name,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            temperature=0.0,
        ),
    )
    return response.text or ""


def _keywords(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{4,}", text.lower())
    return {w for w in words if w not in _STOPWORDS}


def _find_best_evidence(question: str, question_number: int, reply_text: str) -> str:
    """Pick the most relevant line/sentence from the reply using numbered hits or keyword overlap."""
    lines = [line.strip() for line in reply_text.splitlines() if line.strip()]
    if not lines:
        return "No reply text provided."

    num_pattern = re.compile(rf"^(?:q\.?|point|item)?\s*{question_number}[\s).:-]+(?:\S)", re.IGNORECASE)
    for line in lines:
        if num_pattern.search(line):
            return line

    # Fall back to keyword overlap across sentences while ignoring bare numbering prefixes.
    segments = [
        s.strip()
        for line in lines
        for s in re.split(r"(?<!\b\d)(?<!\b\d\d)(?<=[.!?])\s+", line)
        if s.strip()
    ]
    q_words = _keywords(question)
    best_seg = ""
    best_score = 0
    for seg in segments:
        overlap = len(q_words & _keywords(seg))
        if overlap > best_score:
            best_score = overlap
            best_seg = seg

    return best_seg if best_score > 0 else ""


def _fallback_assess_question(question_number: int, question: str, reply_text: str) -> ReplyQuestionAssessment:
    stripped_reply = reply_text.strip()
    if not stripped_reply:
        return ReplyQuestionAssessment(
            question_number=question_number,
            question=question,
            classification="UNANSWERED",
            evidence="No reply text provided.",
            explanation="No response from the public authority was provided for this question.",
        )

    evidence = _find_best_evidence(question, question_number, stripped_reply)
    if not evidence:
        return ReplyQuestionAssessment(
            question_number=question_number,
            question=question,
            classification="UNANSWERED",
            evidence="No matching text found in reply.",
            explanation="The reply does not appear to address this specific question.",
        )

    ev_lower = evidence.lower()
    if any(term in ev_lower for term in _DENIAL_TERMS):
        return ReplyQuestionAssessment(
            question_number=question_number,
            question=question,
            classification="DENIED",
            evidence=evidence,
            explanation="The reply denies or claims an exemption for this requested information.",
        )

    if any(term in ev_lower for term in _UNANSWERED_TERMS):
        return ReplyQuestionAssessment(
            question_number=question_number,
            question=question,
            classification="UNANSWERED",
            evidence=evidence,
            explanation="The reply states that no response or information was supplied.",
        )

    if any(term in ev_lower for term in _PARTIAL_TERMS):
        return ReplyQuestionAssessment(
            question_number=question_number,
            question=question,
            classification="PARTIALLY_ANSWERED",
            evidence=evidence,
            explanation="The reply indicates the matter is pending, transferred, or only partly addressed.",
        )

    return ReplyQuestionAssessment(
        question_number=question_number,
        question=question,
        classification="ANSWERED",
        evidence=evidence,
        explanation="The reply contains information responding directly to this question.",
    )


def _compute_lateness(case_record: dict[str, Any], reply_date: date | None) -> tuple[bool, int]:
    due_str = case_record.get("due_date")
    if not due_str:
        return False, 0
    due = parse_iso_date(due_str)
    ref = reply_date or date.today()
    overdue = max(0, (ref - due).days)
    return overdue > 0, overdue


def _summarize_assessments(
    assessments: list[ReplyQuestionAssessment],
    is_late_reply: bool,
    days_overdue: int,
) -> tuple[str, bool, str]:
    counts = {cls: 0 for cls in ALLOWED_CLASSIFICATIONS}
    for a in assessments:
        counts[a.classification] += 1

    total = len(assessments)
    if total == 0:
        return "unanswered", True, "No original RTI questions were found to compare against the reply."

    if counts["ANSWERED"] == total:
        overall = "fully_answered"
    elif counts["DENIED"] > 0 and counts["ANSWERED"] == 0 and counts["PARTIALLY_ANSWERED"] == 0:
        overall = "denied"
    elif counts["UNANSWERED"] == total:
        overall = "unanswered"
    else:
        overall = "incomplete"

    appeal_recommended = overall != "fully_answered" or is_late_reply
    parts = [
        f"Compared {total} question(s): {counts['ANSWERED']} answered, "
        f"{counts['PARTIALLY_ANSWERED']} partially answered, "
        f"{counts['UNANSWERED']} unanswered, {counts['DENIED']} denied."
    ]
    if is_late_reply:
        parts.append(f"Reply is overdue/late by {days_overdue} day(s).")
    if appeal_recommended:
        parts.append("First Appeal under Section 19(1) is recommended.")
    return overall, appeal_recommended, " ".join(parts)


def analyze_reply(
    case_record: dict[str, Any],
    reply_text: str,
    reply_date: date | None = None,
    gemini_client: Any | None = None,
    mock_response: dict[str, Any] | str | None = None,
) -> ReplyAnalysisResult:
    """Compare a government RTI reply against original RTI questions."""
    case_id = int(case_record["case_id"])
    questions: list[str] = list((case_record.get("draft") or {}).get("questions") or [])
    is_late, days_overdue = _compute_lateness(case_record, reply_date)

    raw_json: str | None = None
    source = "fallback"

    if mock_response is not None:
        raw_json = json.dumps(mock_response) if isinstance(mock_response, dict) else mock_response
        source = "mock"
    else:
        prompt = json.dumps(
            {
                "case_id": case_id,
                "original_questions": [
                    {"question_number": i + 1, "question": q} for i, q in enumerate(questions)
                ],
                "government_reply_text": reply_text,
            },
            ensure_ascii=False,
        )
        if gemini_client is not None:
            try:
                res = gemini_client.models.generate_content(
                    model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
                    contents=prompt,
                )
                raw_json = res.text or ""
                source = "gemini"
            except Exception:
                raw_json = None
        else:
            api_key = os.getenv("GEMINI_API_KEY", "").strip()
            if api_key and api_key != "your_gemini_api_key_here":
                try:
                    raw_json = _call_gemini_json(
                        _REPLY_SYSTEM_PROMPT,
                        prompt,
                        api_key=api_key,
                        model_name=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
                    )
                    source = "gemini"
                except Exception:
                    raw_json = None

    assessments: list[ReplyQuestionAssessment] = []
    if raw_json:
        try:
            payload = json.loads(_strip_json_fences(raw_json))
            by_num = {int(a["question_number"]): a for a in payload.get("assessments", [])}
            for idx, q in enumerate(questions, start=1):
                entry = by_num.get(idx)
                if entry and str(entry.get("classification", "")).upper() in ALLOWED_CLASSIFICATIONS:
                    assessments.append(
                        ReplyQuestionAssessment(
                            question_number=idx,
                            question=q,
                            classification=str(entry["classification"]).upper(),  # type: ignore[arg-type]
                            evidence=str(entry.get("evidence") or "No evidence cited."),
                            explanation=str(entry.get("explanation") or ""),
                        )
                    )
                else:
                    assessments.append(_fallback_assess_question(idx, q, reply_text))
        except Exception:
            assessments = []
            source = "fallback"

    if not assessments:
        assessments = [
            _fallback_assess_question(idx, q, reply_text)
            for idx, q in enumerate(questions, start=1)
        ]

    overall, appeal_recommended, summary = _summarize_assessments(
        assessments, is_late_reply=is_late, days_overdue=days_overdue
    )
    return ReplyAnalysisResult(
        case_id=case_id,
        overall_status=overall,  # type: ignore[arg-type]
        appeal_recommended=appeal_recommended,
        is_late_reply=is_late,
        days_overdue=days_overdue,
        assessments=assessments,
        summary=summary,
        source=source,  # type: ignore[arg-type]
    )


def _deterministic_appeal_rules(
    case_record: dict[str, Any],
    analysis: ReplyAnalysisResult,
    reply_date: date | None,
    today: date,
) -> dict[str, Any]:
    """Compute and validate all First Appeal dates and legal provisions deterministically."""
    filing_str = case_record.get("filing_date")
    due_str = case_record.get("due_date")
    reply_str = reply_date.isoformat() if reply_date else None

    anchor_date: date | None = None
    if reply_date is not None:
        anchor_date = reply_date
    elif due_str:
        anchor_date = parse_iso_date(due_str)

    appeal_deadline = anchor_date + timedelta(days=30) if anchor_date else None
    within_window = today <= appeal_deadline if appeal_deadline else None
    is_deemed_refusal = bool(
        reply_date is None and due_str and today > parse_iso_date(due_str)
    ) or analysis.overall_status == "unanswered"

    missing_items = [
        f"Q{a.question_number} ({a.classification}): {a.question}"
        for a in analysis.assessments
        if a.classification != "ANSWERED"
    ]

    provisions = [
        "Section 19(1) of the RTI Act, 2005 — Right to file a First Appeal before the First Appellate Authority within 30 days."
    ]
    if is_deemed_refusal or any(a.classification == "UNANSWERED" for a in analysis.assessments) or analysis.is_late_reply:
        provisions.append("Section 7(1) of the RTI Act, 2005 — Statutory duty to respond within 30 days (48 hours for life or liberty).")
        provisions.append("Section 7(2) of the RTI Act, 2005 — Failure to give a decision within the prescribed period is deemed refusal.")
    if any(a.classification == "DENIED" for a in analysis.assessments):
        provisions.append("Section 7(8) of the RTI Act, 2005 — Rejection must state specific reasons, appeal period, and FAA details.")
        provisions.append("Section 19(5) of the RTI Act, 2005 — Onus to prove that denial of information was justified lies on the PIO.")
    if any(a.classification == "PARTIALLY_ANSWERED" for a in analysis.assessments):
        provisions.append("Section 6(1) & Section 2(f) of the RTI Act, 2005 — Right to complete existing records held by the public authority.")

    grounds: list[str] = []
    if is_deemed_refusal:
        grounds.append("No complete decision/response was supplied within the statutory deadline (deemed refusal under Section 7(2)).")
    if analysis.is_late_reply:
        grounds.append(f"The reply was delayed by {analysis.days_overdue} day(s) beyond the statutory due date ({due_str}).")
    for a in analysis.assessments:
        if a.classification == "UNANSWERED":
            grounds.append(f"Question {a.question_number} remained unanswered.")
        elif a.classification == "PARTIALLY_ANSWERED":
            grounds.append(f"Question {a.question_number} received only a partial/incomplete response: {a.explanation}")
        elif a.classification == "DENIED":
            grounds.append(f"Question {a.question_number} was denied without complete justification: {a.explanation}")
    if not grounds:
        grounds.append("Requesting review of the PIO's reply to ensure complete, certified disclosure of existing records.")

    requested_relief = [
        "Direct the PIO/CPIO to provide complete, point-wise certified information for all missing/unanswered/denied items free of cost under Section 7(6) if overdue.",
        "If any record is claimed to be exempt, direct the PIO to furnish specific statutory reasons under Section 7(8) and severable portions under Section 10(1).",
        "Pass a reasoned speaking order disposing of this First Appeal within the statutory period under Section 19(6).",
    ]

    checklist = [
        "Copy of the original RTI application submitted under Section 6(1).",
        "Proof of RTI submission/filing date and application fee payment (postal receipt / online acknowledgement).",
        "Copy of the PIO's reply / envelope showing receipt date (if any reply was received).",
        "Copy of supporting reference documents or claim/file numbers cited in the RTI.",
        "Signed copy of this First Appeal application (note: check FAA address and any state-specific appeal fee rules).",
    ]

    return {
        "filing_date": filing_str,
        "due_date": due_str,
        "reply_date": reply_str,
        "first_appeal_deadline_date": appeal_deadline.isoformat() if appeal_deadline else None,
        "within_appeal_window": within_window,
        "is_deemed_refusal": is_deemed_refusal,
        "missing_answers": missing_items,
        "statutory_provisions": provisions,
        "grounds_for_appeal": grounds,
        "requested_relief": requested_relief,
        "supporting_document_checklist": checklist,
    }


def _render_appeal_text(
    case_record: dict[str, Any],
    rules: dict[str, Any],
    grounds: list[str],
) -> str:
    authority = case_record.get("authority") or "[Public Authority Name]"
    draft = case_record.get("draft") or {}
    applicant_name = draft.get("applicant_name") or "[Applicant Name]"
    refs = draft.get("reference_numbers_included") or []
    original_questions = draft.get("questions") or []

    lines = [
        "To,",
        f"The First Appellate Authority (FAA), {authority}",
        "",
        f"Subject: First Appeal under Section 19(1) of the Right to Information Act, 2005 (Case #{case_record['case_id']})",
        "",
        "Sir/Madam,",
        "",
        f"1. Original RTI Authority: {authority}",
        f"2. Original Filing Date: {rules['filing_date'] or '[Filing Date]'}",
        f"3. Statutory Due Date: {rules['due_date'] or '[Due Date]'}",
    ]
    if rules["reply_date"]:
        lines.append(f"4. Date of PIO Reply: {rules['reply_date']}")
    if refs:
        lines.append(f"Reference Number(s): {', '.join(refs)}")

    lines.extend(["", "Original RTI Questions:"])
    for idx, q in enumerate(original_questions, start=1):
        lines.append(f"{idx}. {q}")

    lines.extend(["", "Missing / Disputed Answers:"])
    if rules["missing_answers"]:
        for item in rules["missing_answers"]:
            lines.append(f"- {item}")
    else:
        lines.append("- None noted (appeal seeks timely/complete verification).")

    lines.extend(["", "Grounds for Appeal:"])
    for idx, g in enumerate(grounds, start=1):
        lines.append(f"{idx}. {g}")

    lines.extend(["", "Relevant Statutory Provisions:"])
    for prov in rules["statutory_provisions"]:
        lines.append(f"- {prov}")

    lines.extend(["", "Relief Requested:"])
    for idx, relief in enumerate(rules["requested_relief"], start=1):
        lines.append(f"{idx}. {relief}")

    lines.extend(
        [
            "",
            "Note: This appeal is a draft for manual review and submission by the applicant.",
            "",
            "Date: [Appeal Filing Date]",
            "Yours faithfully,",
            applicant_name,
        ]
    )
    return "\n".join(lines)


def generate_first_appeal(
    case_record: dict[str, Any],
    analysis: ReplyAnalysisResult,
    reply_date: date | None = None,
    today: date | None = None,
    gemini_client: Any | None = None,
    mock_response: dict[str, Any] | str | None = None,
) -> FirstAppealDraft:
    """
    Generate a First Appeal draft using Gemini for prose while validating
    all dates and statutory provisions deterministically. Never auto-submits.
    """
    ref_today = today or date.today()
    rules = _deterministic_appeal_rules(case_record, analysis, reply_date=reply_date, today=ref_today)
    authority = case_record.get("authority") or "To be confirmed"
    original_questions: list[str] = list((case_record.get("draft") or {}).get("questions") or [])

    grounds = list(rules["grounds_for_appeal"])
    appeal_text: str | None = None
    source = "fallback"

    raw_json: str | None = None
    if mock_response is not None:
        raw_json = json.dumps(mock_response) if isinstance(mock_response, dict) else mock_response
        source = "mock"
    else:
        prompt = json.dumps(
            {
                "case_id": case_record["case_id"],
                "authority": authority,
                "validated_dates": {
                    "filing_date": rules["filing_date"],
                    "due_date": rules["due_date"],
                    "reply_date": rules["reply_date"],
                    "first_appeal_deadline_date": rules["first_appeal_deadline_date"],
                },
                "original_questions": original_questions,
                "missing_answers": rules["missing_answers"],
                "statutory_provisions": rules["statutory_provisions"],
                "grounds_seed": grounds,
                "requested_relief": rules["requested_relief"],
            },
            ensure_ascii=False,
        )
        if gemini_client is not None:
            try:
                res = gemini_client.models.generate_content(
                    model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
                    contents=prompt,
                )
                raw_json = res.text or ""
                source = "gemini"
            except Exception:
                raw_json = None
        else:
            api_key = os.getenv("GEMINI_API_KEY", "").strip()
            if api_key and api_key != "your_gemini_api_key_here":
                try:
                    raw_json = _call_gemini_json(
                        _APPEAL_SYSTEM_PROMPT,
                        prompt,
                        api_key=api_key,
                        model_name=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
                    )
                    source = "gemini"
                except Exception:
                    raw_json = None

    if raw_json:
        try:
            payload = json.loads(_strip_json_fences(raw_json))
            llm_grounds = [str(g).strip() for g in payload.get("grounds_for_appeal", []) if str(g).strip()]
            if llm_grounds:
                grounds = llm_grounds
            llm_text = str(payload.get("appeal_text") or "").strip()
            if llm_text:
                appeal_text = llm_text
        except Exception:
            source = "fallback"

    if not appeal_text:
        appeal_text = _render_appeal_text(case_record, rules, grounds)

    return FirstAppealDraft(
        case_id=int(case_record["case_id"]),
        title=f"First Appeal Draft (Section 19(1)) — {authority}",
        original_authority=authority,
        filing_date=rules["filing_date"],
        due_date=rules["due_date"],
        reply_date=rules["reply_date"],
        first_appeal_deadline_date=rules["first_appeal_deadline_date"],
        within_appeal_window=rules["within_appeal_window"],
        is_deemed_refusal=rules["is_deemed_refusal"],
        original_questions=original_questions,
        missing_answers=rules["missing_answers"],
        grounds_for_appeal=grounds,
        statutory_provisions=rules["statutory_provisions"],
        requested_relief=rules["requested_relief"],
        supporting_document_checklist=rules["supporting_document_checklist"],
        appeal_text=appeal_text,
        auto_submitted=False,
        source=source,  # type: ignore[arg-type]
    )
