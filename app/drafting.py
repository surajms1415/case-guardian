"""RTI application drafting without inventing facts or reference numbers."""

from __future__ import annotations

from app.schemas import CaseInput, ExtractedCaseData, RiskReport, RoutingResult, RTIDraft


def _build_questions(case_input: CaseInput, extracted: ExtractedCaseData) -> list[str]:
    """Use only user-provided or extracted questions; otherwise derive factual record prompts."""
    explicit = [q.strip() for q in [*case_input.questions, *extracted.extracted_questions] if q and q.strip()]
    questions = list(dict.fromkeys(explicit))
    if questions:
        return questions

    topic = extracted.normalized_description.strip().rstrip(".")
    return [
        f"Please provide the current status, as per official records, regarding: {topic}.",
        "Please provide certified copies of relevant file notings, correspondence, or action-taken records held on this matter.",
        "If no action has been taken or the request was transferred, please provide the recorded dates and the name/designation of the office holding the file.",
    ]


def generate_draft(
    case_input: CaseInput,
    extracted: ExtractedCaseData,
    routing: RoutingResult,
    risk_report: RiskReport,
) -> RTIDraft:
    """
    Generate a clean RTI application draft grounded strictly in supplied/extracted facts.
    Never fabricates reference numbers, dates, names, or addresses.
    """
    placeholders: list[str] = []

    applicant_name = (case_input.applicant_name or extracted.applicant_name or "").strip()
    if not applicant_name:
        applicant_name = "[Applicant Name]"
        placeholders.append("Applicant Name")

    applicant_address = (case_input.applicant_address or "").strip()
    if not applicant_address:
        applicant_address = "[Full Postal Address]"
        placeholders.append("Full Postal Address")

    applicant_contact = (case_input.applicant_contact or "").strip()
    if not applicant_contact:
        applicant_contact = "[Phone / Email]"
        placeholders.append("Phone / Email")

    placeholders.append("Filing Date")

    if routing.authority is not None:
        to_authority = routing.authority.public_information_officer
        authority_label = routing.authority.name
        portal_note = (
            f"Suggested portal: {routing.authority.portal_name} ({routing.authority.portal_url})"
            if routing.authority.portal_name and routing.authority.portal_url
            else "Verify the official RTI filing portal before submission."
        )
    else:
        to_authority = "[Public Information Officer — Exact Department/Authority to be confirmed]"
        authority_label = "To be confirmed"
        placeholders.append("Public Authority Name and Address")
        portal_note = routing.clarification_question or "Confirm the exact public authority before filing."

    refs = list(
        dict.fromkeys(
            r.strip()
            for r in [*case_input.reference_numbers, *extracted.reference_numbers]
            if r and r.strip()
        )
    )
    questions = _build_questions(case_input, extracted)

    subject = (
        f"Request for information under the Right to Information Act, 2005 — {authority_label}"
        if routing.authority
        else "Request for information under the Right to Information Act, 2005"
    )

    lines: list[str] = [
        "To,",
        to_authority,
        "",
        f"Subject: {subject}",
        "",
        "Sir/Madam,",
        "",
        "Under Section 6(1) of the Right to Information Act, 2005, I request certified copies / "
        "existing official information on the following matter:",
        "",
        f"Background: {extracted.normalized_description.strip()}",
    ]

    if refs:
        lines.append(f"Reference Number(s) Provided: {', '.join(refs)}")
    if extracted.time_period:
        lines.append(f"Time Period Mentioned: {extracted.time_period}")

    lines.extend(["", "Information Requested:"])
    for idx, question in enumerate(questions, start=1):
        lines.append(f"{idx}. {question}")

    lines.extend(
        [
            "",
            "I request that the information be furnished within the statutory period of 30 days under "
            "Section 7(1) of the RTI Act, 2005. If any part of this request pertains to another public "
            "authority, please transfer it under Section 6(3) and inform me.",
            "",
            "I am enclosing/paying the prescribed RTI application fee as applicable (or claiming exemption if BPL, with proof attached).",
            "",
            "Date: [Filing Date]",
            "Yours faithfully,",
            applicant_name,
            f"Address: {applicant_address}",
            f"Contact: {applicant_contact}",
        ]
    )

    application_text = "\n".join(lines)

    ref_summary = (
        f"Includes reference number(s): {', '.join(refs)}."
        if refs
        else "No reference numbers were provided, so none were added."
    )
    simple_summary = (
        f"This RTI draft is addressed to {authority_label} ({routing.jurisdiction} jurisdiction) "
        f"with {len(questions)} numbered question(s). {ref_summary} "
        f"Current readiness score: {risk_report.score}/100 ({risk_report.risk_level} risk). "
        f"Please fill in: {', '.join(placeholders)}."
    )

    return RTIDraft(
        title=f"RTI Application Draft — {authority_label}",
        to_authority=to_authority,
        jurisdiction=routing.jurisdiction,
        subject=subject,
        application_text=application_text,
        questions=questions,
        applicant_name=applicant_name,
        reference_numbers_included=refs,
        simple_summary=simple_summary,
        placeholders_needed=placeholders,
        filing_note=portal_note,
    )
