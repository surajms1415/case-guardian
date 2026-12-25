"""Tests for Case Guardian risk and readiness scorer."""

from app.router import route_case
from app.schemas import CaseInput, ExtractedCaseData
from app.scorer import score_case


def _extracted(description: str, questions=None, refs=None, time_period=None) -> ExtractedCaseData:
    return ExtractedCaseData(
        detected_language="en",
        normalized_description=description,
        extracted_questions=questions or [],
        reference_numbers=refs or [],
        time_period=time_period,
        source="mock",
    )


def test_clean_case_gets_high_score():
    case = CaseInput(
        applicant_name="Asha Rao",
        applicant_address="12 MG Road, Bengaluru 560001",
        applicant_state="Karnataka",
        selected_jurisdiction="Central",
        description="EPFO PF claim submitted in January 2025 under UAN 100987654321.",
        questions=[
            "Please provide the current status of PF claim under UAN 100987654321 as per official records.",
            "Please provide certified copies of any objection memo or file notings on this claim.",
        ],
        reference_numbers=["100987654321"],
    )
    extracted = _extracted(
        case.description,
        questions=case.questions,
        refs=case.reference_numbers,
        time_period="January 2025",
    )
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)

    assert report.score == 100
    assert report.risk_level == "low"
    assert report.ready_to_file is True
    assert report.issues == []


def test_incorrect_jurisdiction_penalized():
    case = CaseInput(
        applicant_name="Ravi Kumar",
        applicant_address="Hyderabad, Telangana",
        applicant_state="Telangana",
        selected_jurisdiction="State",
        description="My Passport Seva application submitted in February 2025 is pending.",
        questions=["Provide current processing status of passport application ARN-2500123456."],
        reference_numbers=["ARN-2500123456"],
    )
    extracted = _extracted(case.description, case.questions, case.reference_numbers, "February 2025")
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)

    codes = {i.code for i in report.issues}
    assert "INCORRECT_JURISDICTION" in codes
    assert report.ready_to_file is False
    assert report.score < 80


def test_multiple_departments_detected():
    case = CaseInput(
        applicant_name="Meera Nair",
        applicant_address="Bengaluru, Karnataka",
        applicant_state="Karnataka",
        description="Need updates from both EPFO and BBMP for 2025 records.",
        questions=["Please share status of my EPFO PF transfer and BBMP property tax file."],
        reference_numbers=["REF-2025-100"],
    )
    extracted = _extracted(case.description, case.questions, case.reference_numbers, "2025")
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)

    assert "MULTIPLE_DEPARTMENTS" in {i.code for i in report.issues}
    assert report.score <= 80


def test_vague_and_non_record_questions_detected():
    case = CaseInput(
        applicant_name="Suresh Patel",
        applicant_address="Pune, Maharashtra",
        applicant_state="Maharashtra",
        description="Please help with my Income Tax refund from 2025.",
        questions=[
            "Tell me everything about my file.",
            "Why did the officer delay my refund and what is your opinion?",
        ],
        reference_numbers=["ITR-2025-9988"],
    )
    extracted = _extracted(case.description, case.questions, case.reference_numbers, "2025")
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)

    codes = {i.code for i in report.issues}
    assert "VAGUE_QUESTIONS" in codes
    assert "NON_RECORD_QUESTION" in codes
    assert 0 <= report.score <= 100


def test_missing_details_and_unknown_authority():
    case = CaseInput(description="Need status of my pending application.")
    extracted = _extracted(case.description)
    routing = route_case(case, extracted)
    report = score_case(case, extracted, routing)

    codes = {i.code for i in report.issues}
    assert "UNCLEAR_JURISDICTION" in codes
    assert "MISSING_APPLICANT_NAME" in codes
    assert "MISSING_APPLICANT_ADDRESS" in codes
    assert "MISSING_QUESTIONS" in codes
    assert "MISSING_REFERENCE_NUMBER" in codes
    assert "MISSING_TIME_PERIOD" in codes
    assert report.risk_level == "high"
    assert report.ready_to_file is False
