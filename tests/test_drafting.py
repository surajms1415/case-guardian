"""Tests for AI extraction mocking and RTI draft generation."""

from app.ai_service import extract_case_info
from app.drafting import generate_draft
from app.router import route_case
from app.schemas import CaseInput
from app.scorer import score_case


def test_draft_includes_authority_numbered_questions_and_never_invents_refs():
    case = CaseInput(
        description="I want status of my CBSE marksheet revaluation submitted in June 2025.",
        questions=[
            "Provide current status of my revaluation request submitted in June 2025.",
            "Provide certified copy of the updated result dispatch record.",
        ],
    )
    mock_gemini = {
        "detected_language": "en",
        "normalized_description": "Request for status of CBSE marksheet revaluation submitted in June 2025.",
        "mentioned_authorities": ["CBSE"],
        "extracted_questions": case.questions,
        "reference_numbers": [],
        "time_period": "June 2025",
        "location_hint": None,
        "applicant_name": None,
        "missing_details": ["applicant_name", "applicant_address", "reference_numbers"],
    }
    extracted = extract_case_info(case, mock_response=mock_gemini)
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)
    draft = generate_draft(case, extracted, routing, report)

    assert "Central Board of Secondary Education (CBSE)" in draft.subject
    assert "CPIO" in draft.to_authority
    assert "1. Provide current status of my revaluation request submitted in June 2025." in draft.application_text
    assert "2. Provide certified copy of the updated result dispatch record." in draft.application_text
    assert draft.reference_numbers_included == []
    assert "Reference Number(s) Provided" not in draft.application_text
    assert "No reference numbers were provided" in draft.simple_summary
    assert "[Applicant Name]" in draft.application_text
    assert "Applicant Name" in draft.placeholders_needed


def test_regional_language_mock_extraction_and_draft():
    case = CaseInput(
        applicant_name="Ramesh Verma",
        applicant_address="Mumbai, Maharashtra",
        applicant_state="Maharashtra",
        description="मेरा पासपोर्ट आवेदन अप्रैल 2025 से लंबित है, फाइल नंबर PA12345678 है।",
    )
    mock_gemini = {
        "detected_language": "hi",
        "normalized_description": "Passport application has been pending since April 2025, file number PA12345678.",
        "mentioned_authorities": ["Passport Seva"],
        "extracted_questions": [
            "Please provide the current status of passport file number PA12345678 as per official records."
        ],
        "reference_numbers": ["PA12345678"],
        "time_period": "April 2025",
        "location_hint": "Maharashtra",
        "applicant_name": "Ramesh Verma",
        "missing_details": [],
    }
    extracted = extract_case_info(case, mock_response=mock_gemini)
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)
    draft = generate_draft(case, extracted, routing, report)

    assert extracted.detected_language == "hi"
    assert extracted.source == "mock"
    assert routing.jurisdiction == "Central"
    assert routing.priority_applied is True
    assert "PA12345678" in draft.reference_numbers_included
    assert "PA12345678" in draft.application_text
    assert draft.applicant_name == "Ramesh Verma"
