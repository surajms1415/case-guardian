"""Pydantic schemas for Case Guardian."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

JurisdictionType = Literal["Central", "State", "UT"]
RoutingJurisdiction = Literal["Central", "State", "UT", "Unknown"]


class CaseInput(BaseModel):
    """Raw RTI intake request submitted by a citizen or partner."""

    applicant_name: str | None = None
    applicant_address: str | None = None
    applicant_state: str | None = None
    applicant_contact: str | None = None
    department_hint: str | None = None
    selected_jurisdiction: JurisdictionType | None = None
    selected_state_or_ut: str | None = None
    description: str = Field(..., min_length=1, description="Plain-language or regional-language RTI request.")
    questions: list[str] = Field(default_factory=list)
    reference_numbers: list[str] = Field(default_factory=list)
    language: str | None = None


class ExtractedCaseData(BaseModel):
    """Structured information extracted from the user's description."""

    detected_language: str = "en"
    normalized_description: str
    mentioned_authorities: list[str] = Field(default_factory=list)
    extracted_questions: list[str] = Field(default_factory=list)
    reference_numbers: list[str] = Field(default_factory=list)
    time_period: str | None = None
    location_hint: str | None = None
    applicant_name: str | None = None
    missing_details: list[str] = Field(default_factory=list)
    source: Literal["gemini", "mock", "fallback"] = "fallback"


class AuthorityMatch(BaseModel):
    """A matched RTI public authority from the rules catalog."""

    id: str
    name: str
    jurisdiction: JurisdictionType
    state_or_ut: str | None = None
    parent_ministry_or_dept: str | None = None
    public_information_officer: str
    portal_name: str | None = None
    portal_url: str | None = None


class RoutingResult(BaseModel):
    """Outcome of jurisdiction and public-authority routing."""

    jurisdiction: RoutingJurisdiction
    authority: AuthorityMatch | None = None
    matched_authorities: list[AuthorityMatch] = Field(default_factory=list)
    state_or_ut: str | None = None
    needs_clarification: bool = False
    clarification_question: str | None = None
    priority_applied: bool = False
    reason: str


class RiskIssue(BaseModel):
    """A single risk or quality issue detected in the RTI case."""

    code: str
    severity: Literal["low", "medium", "high"]
    penalty: int
    message: str
    suggestion: str


class RiskReport(BaseModel):
    """0-100 readiness/risk assessment for an RTI application."""

    score: int = Field(..., ge=0, le=100)
    risk_level: Literal["low", "medium", "high"]
    ready_to_file: bool
    issues: list[RiskIssue] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
    summary: str


class RTIDraft(BaseModel):
    """Generated RTI application draft and plain-language summary."""

    title: str
    to_authority: str
    jurisdiction: str
    subject: str
    application_text: str
    questions: list[str]
    applicant_name: str
    reference_numbers_included: list[str] = Field(default_factory=list)
    simple_summary: str
    placeholders_needed: list[str] = Field(default_factory=list)
    filing_note: str


class IntakeAndScoreResponse(BaseModel):
    """Combined response returned by POST /intake-and-score."""

    case_id: int
    input: CaseInput
    extracted: ExtractedCaseData
    routing: RoutingResult
    risk_report: RiskReport
    draft: RTIDraft


class TrackRequest(BaseModel):
    """Request body for POST /track-30d."""

    case_id: int
    filing_date: str = Field(..., description="Filing/receipt date in YYYY-MM-DD format.")
    user_id: str | None = None
    authority: str | None = None
    channel: Literal["web", "whatsapp"] | None = None
    life_or_liberty: bool = False
    transferred_under_6_3: bool = False
    involves_third_party: bool = False


class TrackResponse(BaseModel):
    """Statutory deadline tracking response returned by POST /track-30d."""

    case_id: int
    user_id: str | None = None
    authority: str
    channel: str
    status: str
    filing_date: str
    day_15_date: str
    due_date: str
    first_appeal_eligible_date: str
    first_appeal_deadline_date: str
    response_days: int
    statutory_basis: str
    tracking_enabled: bool = True


ReplyClassification = Literal["ANSWERED", "PARTIALLY_ANSWERED", "UNANSWERED", "DENIED"]


class ReplyQuestionAssessment(BaseModel):
    """Comparison of a single original RTI question against the government reply."""

    question_number: int
    question: str
    classification: ReplyClassification
    evidence: str
    explanation: str


class ReplyAnalysisResult(BaseModel):
    """Full comparison result for a government RTI reply."""

    case_id: int
    overall_status: Literal["fully_answered", "incomplete", "denied", "unanswered"]
    appeal_recommended: bool
    is_late_reply: bool = False
    days_overdue: int = 0
    assessments: list[ReplyQuestionAssessment] = Field(default_factory=list)
    summary: str
    source: Literal["gemini", "mock", "fallback"] = "fallback"


class FirstAppealDraft(BaseModel):
    """First Appeal draft under Section 19(1) of the RTI Act, 2005 (never auto-submitted)."""

    case_id: int
    title: str
    original_authority: str
    filing_date: str | None = None
    due_date: str | None = None
    reply_date: str | None = None
    first_appeal_deadline_date: str | None = None
    within_appeal_window: bool | None = None
    is_deemed_refusal: bool = False
    original_questions: list[str] = Field(default_factory=list)
    missing_answers: list[str] = Field(default_factory=list)
    grounds_for_appeal: list[str] = Field(default_factory=list)
    statutory_provisions: list[str] = Field(default_factory=list)
    requested_relief: list[str] = Field(default_factory=list)
    supporting_document_checklist: list[str] = Field(default_factory=list)
    appeal_text: str
    auto_submitted: bool = False
    submission_notice: str = (
        "Review and submit this First Appeal manually to the First Appellate Authority (FAA). "
        "Case Guardian does not submit appeals automatically."
    )
    source: Literal["gemini", "mock", "fallback"] = "fallback"


class CheckReplyResponse(BaseModel):
    """Response returned by POST /check-reply."""

    case_id: int
    status: str
    reply_date: str | None = None
    analysis: ReplyAnalysisResult
    first_appeal: FirstAppealDraft | None = None
