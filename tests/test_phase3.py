"""Tests for Phase 3: tracking, statutory deadlines, APScheduler reminders, reply analysis, and First Appeals."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import main
from app.appeals import analyze_reply, generate_first_appeal
from app.database import get_case
from app.scheduler import create_scheduler, read_outbox, run_due_reminders
from app.tracking import calculate_rti_deadlines


@pytest.fixture
def phase3_env(monkeypatch, tmp_path):
    db_file = tmp_path / "phase3.db"
    outbox_file = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("CASE_GUARDIAN_DB", str(db_file))
    monkeypatch.setenv("CASE_GUARDIAN_OUTBOX", str(outbox_file))
    monkeypatch.setenv("CASE_GUARDIAN_REMINDER_MODE", "demo")
    monkeypatch.setenv("CASE_GUARDIAN_DISABLE_SCHEDULER", "true")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return {"db": db_file, "outbox": outbox_file}


def _create_sample_case(client: TestClient) -> int:
    res = client.post(
        "/intake-and-score",
        json={
            "applicant_name": "Asha Rao",
            "applicant_address": "12 MG Road, Bengaluru, Karnataka 560001",
            "applicant_state": "Karnataka",
            "selected_jurisdiction": "Central",
            "description": "My EPFO PF claim from January 2025 under UAN 100987654321 is still pending.",
            "questions": [
                "Please provide the current status of PF claim under UAN 100987654321.",
                "Please provide certified copies of objection memos recorded on this claim.",
                "Please provide the dispatch date of any payment order.",
                "Please provide the name and designation of the dealing officer.",
            ],
            "reference_numbers": ["100987654321"],
        },
    )
    assert res.status_code == 200
    return res.json()["case_id"]


def test_statutory_deadline_calculation():
    std = calculate_rti_deadlines("2025-01-01")
    assert std["response_days"] == 30
    assert std["day_15_date"] == "2025-01-16"
    assert std["due_date"] == "2025-01-31"
    assert std["first_appeal_eligible_date"] == "2025-02-01"
    assert std["first_appeal_deadline_date"] == "2025-03-02"

    life = calculate_rti_deadlines("2025-01-01", life_or_liberty=True)
    assert life["response_days"] == 2
    assert life["due_date"] == "2025-01-03"
    assert life["day_15_date"] == "2025-01-03"

    transfer = calculate_rti_deadlines("2025-01-01", transferred_under_6_3=True)
    assert transfer["response_days"] == 35
    assert transfer["due_date"] == "2025-02-05"

    third_party = calculate_rti_deadlines("2025-01-01", involves_third_party=True)
    assert third_party["response_days"] == 40
    assert third_party["due_date"] == "2025-02-10"


def test_case_creation_and_track_30d_endpoint(phase3_env):
    client = TestClient(main.app)
    case_id = _create_sample_case(client)

    bad_case = client.post("/track-30d", json={"case_id": 99999, "filing_date": "2025-01-01"})
    assert bad_case.status_code == 404

    bad_date = client.post("/track-30d", json={"case_id": case_id, "filing_date": "01-01-2025"})
    assert bad_date.status_code == 400

    res = client.post(
        "/track-30d",
        json={
            "case_id": case_id,
            "filing_date": "2025-01-01",
            "user_id": "user-asha-1",
            "channel": "web",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["case_id"] == case_id
    assert data["user_id"] == "user-asha-1"
    assert data["channel"] == "web"
    assert data["status"] == "tracking"
    assert data["due_date"] == "2025-01-31"
    assert data["day_15_date"] == "2025-01-16"
    assert data["tracking_enabled"] is True

    saved = get_case(case_id)
    assert saved["user_id"] == "user-asha-1"
    assert saved["authority"] == "Employees' Provident Fund Organisation (EPFO)"
    assert saved["filing_date"] == "2025-01-01"
    assert saved["due_date"] == "2025-01-31"
    assert saved["status"] == "tracking"
    assert saved["channel"] == "web"


def test_scheduler_and_outbox_reminders_are_idempotent(phase3_env):
    client = TestClient(main.app)
    case_id = _create_sample_case(client)
    client.post("/track-30d", json={"case_id": case_id, "filing_date": "2025-01-01"})

    # APScheduler registers job properly
    scheduler = create_scheduler(db_path=phase3_env["db"], outbox_path=phase3_env["outbox"])
    assert scheduler.get_job("rti_reminder_check") is not None

    # Day 15 check
    emitted_15 = run_due_reminders(as_of_date="2025-01-16")
    assert [e["reminder_type"] for e in emitted_15] == ["DAY_15_STATUS_CHECK"]

    # Re-running on same date produces no duplicates
    assert run_due_reminders(as_of_date="2025-01-16") == []

    # Response deadline (Day 30)
    emitted_30 = run_due_reminders(as_of_date="2025-01-31")
    assert [e["reminder_type"] for e in emitted_30] == ["RESPONSE_DEADLINE"]

    # First Appeal eligibility (Day 31)
    emitted_31 = run_due_reminders(as_of_date="2025-02-01")
    assert [e["reminder_type"] for e in emitted_31] == ["FIRST_APPEAL_ELIGIBILITY"]

    outbox = read_outbox()
    assert len(outbox) == 3
    assert [o["reminder_type"] for o in outbox] == [
        "DAY_15_STATUS_CHECK",
        "RESPONSE_DEADLINE",
        "FIRST_APPEAL_ELIGIBILITY",
    ]
    assert client.get("/outbox").json() == outbox


def test_reply_analysis_all_four_classifications_and_appeal_generation(phase3_env):
    client = TestClient(main.app)
    case_id = _create_sample_case(client)
    client.post("/track-30d", json={"case_id": case_id, "filing_date": "2025-01-01"})

    reply_text = (
        "1. Your PF claim under UAN 100987654321 was processed on 2025-01-10.\n"
        "2. Certified copies of objection memos are under process and will be provided later.\n"
        "4. The dealing officer name is denied under Section 8(1)(j) as personal information."
    )
    res = client.post(
        "/check-reply",
        json={
            "case_id": case_id,
            "reply_date": "2025-02-05",  # 5 days late past 2025-01-31
            "reply_text": reply_text,
        },
    )
    assert res.status_code == 200
    body = res.json()

    assessments = {a["question_number"]: a for a in body["analysis"]["assessments"]}
    assert assessments[1]["classification"] == "ANSWERED"
    assert assessments[2]["classification"] == "PARTIALLY_ANSWERED"
    assert assessments[3]["classification"] == "UNANSWERED"
    assert assessments[4]["classification"] == "DENIED"
    assert body["analysis"]["is_late_reply"] is True
    assert body["analysis"]["days_overdue"] == 5
    assert body["analysis"]["appeal_recommended"] is True

    appeal = body["first_appeal"]
    assert appeal is not None
    assert appeal["auto_submitted"] is False
    assert appeal["filing_date"] == "2025-01-01"
    assert appeal["due_date"] == "2025-01-31"
    assert appeal["reply_date"] == "2025-02-05"
    assert appeal["first_appeal_deadline_date"] == "2025-03-07"
    assert len(appeal["missing_answers"]) == 3
    assert any("Section 19(1)" in p for p in appeal["statutory_provisions"])
    assert any("Section 19(5)" in p for p in appeal["statutory_provisions"])
    assert len(appeal["requested_relief"]) >= 1
    assert len(appeal["supporting_document_checklist"]) >= 1


def test_check_reply_accepts_uploaded_text_document(phase3_env):
    client = TestClient(main.app)
    case_id = _create_sample_case(client)
    client.post("/track-30d", json={"case_id": case_id, "filing_date": "2025-01-01"})

    file_content = (
        "1. Claim status is closed and approved.\n"
        "2. Objection memo copy attached herewith.\n"
        "3. Payment order dispatched on 2025-01-12.\n"
        "4. Dealing officer is Accounts Officer, Bengaluru."
    ).encode("utf-8")

    res = client.post(
        "/check-reply",
        data={"case_id": str(case_id), "reply_date": "2025-01-20"},
        files={"reply_file": ("pio_reply.txt", file_content, "text/plain")},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["analysis"]["overall_status"] == "fully_answered"
    assert body["analysis"]["appeal_recommended"] is False
    assert body["first_appeal"] is None
    assert body["status"] == "answered"


def test_mock_gemini_appeal_keeps_deterministic_dates_and_provisions(phase3_env):
    client = TestClient(main.app)
    case_id = _create_sample_case(client)
    client.post("/track-30d", json={"case_id": case_id, "filing_date": "2025-01-01"})
    case_record = get_case(case_id)

    mock_reply_ai = {
        "assessments": [
            {"question_number": 1, "classification": "UNANSWERED", "evidence": "No match", "explanation": "Omitted."},
            {"question_number": 2, "classification": "DENIED", "evidence": "Exempt", "explanation": "No reason cited."},
            {"question_number": 3, "classification": "UNANSWERED", "evidence": "No match", "explanation": "Omitted."},
            {"question_number": 4, "classification": "UNANSWERED", "evidence": "No match", "explanation": "Omitted."},
        ]
    }
    analysis = analyze_reply(case_record, "Exempt", reply_date=date(2025, 1, 25), mock_response=mock_reply_ai)
    assert analysis.source == "mock"

    mock_appeal_ai = {
        "grounds_for_appeal": ["The PIO failed to address questions 1, 3, and 4 and cited no specific exemption."],
        "appeal_text": "Formal mocked First Appeal letter body.",
    }
    appeal = generate_first_appeal(
        case_record,
        analysis,
        reply_date=date(2025, 1, 25),
        today=date(2025, 2, 1),
        mock_response=mock_appeal_ai,
    )
    assert appeal.source == "mock"
    assert appeal.auto_submitted is False
    assert appeal.filing_date == "2025-01-01"
    assert appeal.due_date == "2025-01-31"
    assert appeal.first_appeal_deadline_date == "2025-02-24"
    assert appeal.within_appeal_window is True
    assert any("Section 19(1)" in p for p in appeal.statutory_provisions)
    assert appeal.appeal_text == "Formal mocked First Appeal letter body."
