"""Risk and readiness scoring for RTI applications (0-100)."""

from __future__ import annotations

import re

from app.schemas import CaseInput, ExtractedCaseData, RiskIssue, RiskReport, RoutingResult

_VAGUE_PATTERNS = [
    r"\btell me everything\b",
    r"\ball details\b",
    r"\ball information\b",
    r"\bfull information\b",
    r"\bcomplete details\b",
    r"\banything about\b",
    r"\bplease help\b",
    r"\bwhat happened\b",
    r"\bdetails please\b",
    r"\binfo please\b",
    r"\bshare everything\b",
]

_NON_RECORD_PATTERNS = [
    r"\bwhy did\b",
    r"\bwhy was\b",
    r"\bwhy is\b",
    r"\bwhy are\b",
    r"\bwhy not\b",
    r"\bwhy hasn't\b",
    r"\bwhy haven't\b",
    r"\bexplain why\b",
    r"\bjustify\b",
    r"\bwhat is your opinion\b",
    r"\byour opinion\b",
    r"\bplease advise\b",
    r"\bgive advice\b",
    r"\bsuggest\b",
    r"\brecommend\b",
    r"\bwhat action should\b",
    r"\bshould the department\b",
    r"\bwhen will\b",
    r"\bhow long will it take\b",
    r"\bfuture plan\b",
    r"\bhypothetical\b",
]

_NEEDS_REF_KEYWORDS = [
    "application",
    "claim",
    "complaint",
    "ticket",
    "refund",
    "order",
    "file",
    "case",
    "passport",
    "itr",
    "fir",
    "pnr",
    "grievance",
    "update",
]

_DATE_OR_PERIOD_RE = re.compile(
    r"\b(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{4}"
    r"|(?:20\d{2}|19\d{2})"
    r"|last\s+\d+\s+(?:day|week|month|year)s?"
    r"|past\s+\d+\s+(?:day|week|month|year)s?)\b",
    re.IGNORECASE,
)


def _add_issue(
    issues: list[RiskIssue],
    code: str,
    severity: str,
    penalty: int,
    message: str,
    suggestion: str,
) -> None:
    issues.append(
        RiskIssue(
            code=code,
            severity=severity,  # type: ignore[arg-type]
            penalty=penalty,
            message=message,
            suggestion=suggestion,
        )
    )


def score_case(
    case_input: CaseInput,
    extracted: ExtractedCaseData,
    routing: RoutingResult,
) -> RiskReport:
    """Evaluate RTI readiness on a 0-100 scale and explain every issue and fix."""
    issues: list[RiskIssue] = []

    all_questions = list(
        dict.fromkeys(
            q.strip()
            for q in [*case_input.questions, *extracted.extracted_questions]
            if q and q.strip()
        )
    )
    all_refs = list(
        dict.fromkeys(
            r.strip()
            for r in [*case_input.reference_numbers, *extracted.reference_numbers]
            if r and r.strip()
        )
    )
    combined_text = " ".join(
        [case_input.description, extracted.normalized_description, *all_questions]
    ).lower()

    # 1. Jurisdiction checks
    has_jurisdiction_mismatch = False
    if routing.jurisdiction == "Unknown" or routing.needs_clarification:
        _add_issue(
            issues,
            code="UNCLEAR_JURISDICTION",
            severity="high",
            penalty=20,
            message="The exact public authority or state/UT jurisdiction could not be confirmed.",
            suggestion=(
                routing.clarification_question
                or "Specify the exact government department and state/UT before filing."
            ),
        )
    else:
        if (
            case_input.selected_jurisdiction
            and case_input.selected_jurisdiction != routing.jurisdiction
        ):
            has_jurisdiction_mismatch = True
            authority_name = routing.authority.name if routing.authority else routing.jurisdiction
            _add_issue(
                issues,
                code="INCORRECT_JURISDICTION",
                severity="high",
                penalty=25,
                message=(
                    f"Selected jurisdiction '{case_input.selected_jurisdiction}' does not match "
                    f"the routed jurisdiction '{routing.jurisdiction}' for {authority_name}."
                ),
                suggestion=(
                    f"Change the filing jurisdiction to '{routing.jurisdiction}' "
                    f"and address the RTI to {authority_name}."
                ),
            )

        if (
            routing.jurisdiction in ("State", "UT")
            and case_input.selected_state_or_ut
            and routing.state_or_ut
            and case_input.selected_state_or_ut.strip().lower() != routing.state_or_ut.lower()
        ):
            has_jurisdiction_mismatch = True
            _add_issue(
                issues,
                code="INCORRECT_STATE_OR_UT",
                severity="high",
                penalty=20,
                message=(
                    f"Selected state/UT '{case_input.selected_state_or_ut}' conflicts with "
                    f"routed state/UT '{routing.state_or_ut}'."
                ),
                suggestion=f"Update the filing state/UT to '{routing.state_or_ut}'.",
            )

    # 2. Multiple departments check
    if len(routing.matched_authorities) > 1:
        names = ", ".join(a.name for a in routing.matched_authorities)
        _add_issue(
            issues,
            code="MULTIPLE_DEPARTMENTS",
            severity="high",
            penalty=20,
            message=f"Your request references multiple public authorities: {names}.",
            suggestion=(
                "Split this into separate RTI applications—one per public authority—to avoid "
                "delays or partial rejection under Section 6(3) of the RTI Act."
            ),
        )

    # 3. Missing applicant & case details
    if not (case_input.applicant_name or extracted.applicant_name):
        _add_issue(
            issues,
            code="MISSING_APPLICANT_NAME",
            severity="low",
            penalty=8,
            message="Applicant name is missing.",
            suggestion="Add the applicant's full name as required for an RTI application.",
        )

    if not case_input.applicant_address:
        _add_issue(
            issues,
            code="MISSING_APPLICANT_ADDRESS",
            severity="low",
            penalty=7,
            message="Applicant postal address is missing.",
            suggestion="Provide a postal address so the PIO can send certified replies or fee notices.",
        )

    if not all_questions:
        _add_issue(
            issues,
            code="MISSING_QUESTIONS",
            severity="medium",
            penalty=15,
            message="No specific numbered questions were provided.",
            suggestion="List clear, numbered questions asking for specific records or status updates.",
        )

    needs_ref = any(keyword in combined_text for keyword in _NEEDS_REF_KEYWORDS)
    if needs_ref and not all_refs:
        _add_issue(
            issues,
            code="MISSING_REFERENCE_NUMBER",
            severity="medium",
            penalty=12,
            message="This looks like an individual case/application request, but no reference number was found.",
            suggestion=(
                "Include an application/claim/file/PNR/complaint/FIR number (if available) so the PIO "
                "can locate the exact record."
            ),
        )

    has_time_period = bool(extracted.time_period or _DATE_OR_PERIOD_RE.search(combined_text))
    if not has_time_period:
        _add_issue(
            issues,
            code="MISSING_TIME_PERIOD",
            severity="low",
            penalty=8,
            message="No date or time period is specified.",
            suggestion="Specify a filing date or time range (e.g., 'from January 2025 to March 2025').",
        )

    # 4. Vague questions check
    vague_hits = [
        q for q in all_questions
        if len(q.split()) < 4 or any(re.search(pat, q.lower()) for pat in _VAGUE_PATTERNS)
    ]
    if not vague_hits and any(re.search(pat, combined_text) for pat in _VAGUE_PATTERNS):
        vague_hits = ["request description"]

    if vague_hits:
        _add_issue(
            issues,
            code="VAGUE_QUESTIONS",
            severity="medium",
            penalty=12,
            message=f"Detected vague or overly broad wording ({len(vague_hits)} item(s)).",
            suggestion=(
                "Replace broad phrases like 'all details' or 'everything' with specific record requests "
                "(e.g., certified copy of order, file notings, dispatch date, or current status)."
            ),
        )

    # 5. Non-record / opinion / "why" questions check (RTI Act Section 2(f))
    non_record_hits = [
        q for q in all_questions
        if any(re.search(pat, q.lower()) for pat in _NON_RECORD_PATTERNS)
    ]
    if not non_record_hits and any(re.search(pat, combined_text) for pat in _NON_RECORD_PATTERNS):
        non_record_hits = ["request description"]

    if non_record_hits:
        _add_issue(
            issues,
            code="NON_RECORD_QUESTION",
            severity="medium",
            penalty=15,
            message=(
                f"Detected {len(non_record_hits)} question(s) asking for reasons, opinions, advice, "
                "or future predictions instead of existing records."
            ),
            suggestion=(
                "Under Section 2(f) of the RTI Act, PIOs only supply existing records. Reframe 'why' or "
                "'when will' questions to ask for recorded reasons, file notings, inspection reports, "
                "or action-taken documents."
            ),
        )

    total_penalty = sum(issue.penalty for issue in issues)
    score = max(0, min(100, 100 - total_penalty))

    if score >= 80:
        risk_level = "low"
    elif score >= 50:
        risk_level = "medium"
    else:
        risk_level = "high"

    ready_to_file = score >= 70 and not routing.needs_clarification and not has_jurisdiction_mismatch
    recommendations = [issue.suggestion for issue in issues]

    if not issues:
        summary = f"Score {score}/100 (low risk). The RTI request looks specific, properly routed, and ready to file."
    else:
        summary = (
            f"Score {score}/100 ({risk_level} risk) with {len(issues)} issue(s) found. "
            + ("Address the items above before filing." if not ready_to_file else "Minor improvements recommended.")
        )

    return RiskReport(
        score=score,
        risk_level=risk_level,  # type: ignore[arg-type]
        ready_to_file=ready_to_file,
        issues=issues,
        recommendations=recommendations,
        summary=summary,
    )
