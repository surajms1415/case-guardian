"""Tests for jurisdiction and authority routing."""

import pytest

from app.router import route_case
from app.schemas import CaseInput


@pytest.mark.parametrize(
    "description,expected_id",
    [
        ("My EPFO PF withdrawal claim is stuck since March 2025.", "epfo"),
        ("Delay in my Passport Seva renewal at RPO Bengaluru.", "passport_seva"),
        ("My Income Tax ITR refund from CBDT is pending.", "income_tax"),
        ("Requesting records from Indian Railways about train cancellation.", "indian_railways"),
        ("My IRCTC e-ticket refund has not been credited.", "irctc"),
        ("Need certified copy of CBSE marksheet revaluation record.", "cbse"),
        ("My UIDAI Aadhaar update request was rejected twice.", "uidai"),
    ],
)
def test_central_authorities_override_user_location(description: str, expected_id: str):
    case = CaseInput(
        applicant_state="Karnataka",
        selected_jurisdiction="State",
        description=description,
    )
    result = route_case(case)
    assert result.jurisdiction == "Central"
    assert result.authority is not None
    assert result.authority.id == expected_id
    assert result.priority_applied is True
    assert result.needs_clarification is False
    assert result.state_or_ut is None


@pytest.mark.parametrize(
    "state,description,expected_id",
    [
        ("Karnataka", "Status of BBMP e-khata mutation application.", "ka_bbmp"),
        ("Telangana", "Copy of GHMC building permission file notings.", "ts_ghmc"),
        ("Maharashtra", "Status of BMC property tax reassessment request.", "mh_bmc"),
        ("Karnataka", "Certified copy of land record RTC from Revenue Department.", "ka_revenue"),
        ("Telangana", "Status of Dharani pattadar passbook in Revenue Department.", "ts_revenue"),
        ("Maharashtra", "Copy of 7/12 extract from Maharashtra Revenue Department.", "mh_revenue"),
    ],
)
def test_state_departments_route_to_correct_state(state: str, description: str, expected_id: str):
    case = CaseInput(applicant_state=state, description=description)
    result = route_case(case)
    assert result.jurisdiction == "State"
    assert result.state_or_ut == state
    assert result.authority is not None
    assert result.authority.id == expected_id
    assert result.needs_clarification is False


def test_ut_authority_routes_to_ut():
    case = CaseInput(description="Need certified copy of Delhi Revenue Department SDM order.")
    result = route_case(case)
    assert result.jurisdiction == "UT"
    assert result.state_or_ut == "Delhi"
    assert result.authority is not None
    assert result.authority.id == "dl_revenue"
    assert result.needs_clarification is False


def test_unknown_authority_requests_clarification():
    case = CaseInput(
        applicant_state="Karnataka",
        description="I want to know about my private club membership fee issue.",
    )
    result = route_case(case)
    assert result.jurisdiction == "Unknown"
    assert result.authority is None
    assert result.needs_clarification is True
    assert result.clarification_question is not None


def test_ambiguous_state_department_without_state_does_not_guess():
    case = CaseInput(description="Please share status of my Revenue Department land record file.")
    result = route_case(case)
    assert result.jurisdiction == "Unknown"
    assert result.authority is None
    assert result.needs_clarification is True
    assert "Karnataka" in (result.clarification_question or "")
    assert "Telangana" in (result.clarification_question or "")
    assert "Maharashtra" in (result.clarification_question or "")


def test_multiple_departments_are_preserved():
    case = CaseInput(
        applicant_state="Karnataka",
        description="I need status of my EPFO PF claim and my BBMP property tax receipt.",
    )
    result = route_case(case)
    ids = {a.id for a in result.matched_authorities}
    assert {"epfo", "ka_bbmp"}.issubset(ids)
    assert result.jurisdiction == "Central"
