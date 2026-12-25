"""End-to-end tests for FastAPI endpoints using mocked Gemini and temp SQLite."""

from fastapi.testclient import TestClient

from app import main, orchestrator
from app.schemas import ExtractedCaseData


def test_health_endpoint():
    client = TestClient(main.app)
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_intake_and_score_pipeline(monkeypatch, tmp_path):
    db_file = tmp_path / "test_cases.db"
    monkeypatch.setenv("CASE_GUARDIAN_DB", str(db_file))

    def fake_extract(case_input, **_kwargs):
        return ExtractedCaseData(
            detected_language="en",
            normalized_description="EPFO PF claim submitted in January 2025 under UAN 100987654321 is pending.",
            mentioned_authorities=["EPFO"],
            extracted_questions=[
                "Please provide the current status of PF claim under UAN 100987654321 as per official records.",
                "Please provide certified copies of any objection memo recorded on this claim.",
            ],
            reference_numbers=["100987654321"],
            time_period="January 2025",
            location_hint="Karnataka",
            applicant_name=case_input.applicant_name,
            missing_details=[],
            source="mock",
        )

    monkeypatch.setattr(orchestrator, "extract_case_info", fake_extract)

    client = TestClient(main.app)
    payload = {
        "applicant_name": "Asha Rao",
        "applicant_address": "12 MG Road, Bengaluru, Karnataka 560001",
        "applicant_state": "Karnataka",
        "selected_jurisdiction": "State",
        "description": "My EPFO PF claim from January 2025 is still pending.",
    }
    res = client.post("/intake-and-score", json=payload)
    assert res.status_code == 200

    data = res.json()
    assert data["case_id"] >= 1
    assert data["extracted"]["source"] == "mock"
    assert data["routing"]["jurisdiction"] == "Central"
    assert data["routing"]["authority"]["id"] == "epfo"
    assert data["routing"]["priority_applied"] is True
    assert any(i["code"] == "INCORRECT_JURISDICTION" for i in data["risk_report"]["issues"])
    assert "100987654321" in data["draft"]["reference_numbers_included"]
    assert len(data["draft"]["questions"]) == 2

    # Confirm case was saved in SQLite and can be fetched back.
    get_res = client.get(f"/cases/{data['case_id']}")
    assert get_res.status_code == 200
    assert get_res.json()["routing"]["authority"]["id"] == "epfo"
