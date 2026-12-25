"""End-to-end demonstration executing all 5 Case Guardian scenarios."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _wa_webhook_payload(sender_id: str, wamid: str, text: str) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "demo-business-id",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [
                                {
                                    "from": sender_id,
                                    "id": wamid,
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _print_scenario(title: str, data: dict) -> None:
    print(f"\n{'=' * 72}")
    print(title)
    print("=" * 72)
    print(json.dumps(data, indent=2, ensure_ascii=False))


def run_demo() -> None:
    with tempfile.TemporaryDirectory(prefix="case_guardian_demo_") as tmp:
        tmp_dir = Path(tmp)
        os.environ["CASE_GUARDIAN_DB"] = str(tmp_dir / "demo.db")
        os.environ["CASE_GUARDIAN_OUTBOX"] = str(tmp_dir / "outbox.jsonl")
        os.environ["WHATSAPP_MEDIA_DIR"] = str(tmp_dir / "wa_media")
        os.environ["WHATSAPP_MOCK_MODE"] = "true"
        os.environ["WHATSAPP_VERIFY_TOKEN"] = "demo-verify-token"
        os.environ["WHATSAPP_APP_SECRET"] = "demo-app-secret"
        os.environ["CASE_GUARDIAN_REMINDER_MODE"] = "demo"
        os.environ["CASE_GUARDIAN_DISABLE_SCHEDULER"] = "true"

        from app import main
        from app.scheduler import read_outbox, run_due_reminders

        secret = os.environ["WHATSAPP_APP_SECRET"]

        with TestClient(main.app) as client:
            # ------------------------------------------------------------------
            # SCENARIO 1: Karnataka user submits an EPFO pension issue via Web API
            # ------------------------------------------------------------------
            s1_res = client.post(
                "/intake-and-score",
                json={
                    "applicant_name": "Kiran Shetty",
                    "applicant_address": "44 Indiranagar, Bengaluru, Karnataka 560038",
                    "applicant_state": "Karnataka",
                    "selected_jurisdiction": "State",  # intentionally wrong to show detection
                    "description": (
                        "My EPFO EPS-95 pension application submitted in January 2025 "
                        "under UAN 100998877665 is still pending."
                    ),
                    "questions": [
                        "Please provide the current processing status of my EPS-95 pension claim under UAN 100998877665.",
                        "Please provide certified copies of objection memos or file notings on this pension claim.",
                        "Please provide the dispatch date of any sanction order issued.",
                        "Please provide the name and designation of the dealing officer.",
                    ],
                    "reference_numbers": ["100998877665"],
                },
            )
            assert s1_res.status_code == 200, s1_res.text
            s1_data = s1_res.json()
            epfo_case_id = s1_data["case_id"]
            _print_scenario(
                "SCENARIO 1: Karnataka User Submits EPFO Pension Issue (Web API)",
                {
                    "case_id": epfo_case_id,
                    "selected_jurisdiction": "State",
                    "routed_jurisdiction": s1_data["routing"]["jurisdiction"],
                    "authority": s1_data["routing"]["authority"]["name"],
                    "central_priority_applied": s1_data["routing"]["priority_applied"],
                    "score": s1_data["risk_report"]["score"],
                    "risk_level": s1_data["risk_report"]["risk_level"],
                    "issues": [i["code"] for i in s1_data["risk_report"]["issues"]],
                    "draft_summary": s1_data["draft"]["simple_summary"],
                },
            )

            # ------------------------------------------------------------------
            # SCENARIO 2: User starts an RTI conversation through mock WhatsApp
            # ------------------------------------------------------------------
            sender = "919876543210"
            wa_turns = []
            messages = [
                ("wamid.demo.1", "My application has been pending since February 2025."),
                ("wamid.demo.2", "Revenue Department"),
                ("wamid.demo.3", "Maharashtra"),
                ("wamid.demo.4", "MH-REV-2025-8821"),
            ]
            for wamid, text in messages:
                payload = _wa_webhook_payload(sender, wamid, text)
                raw = json.dumps(payload).encode("utf-8")
                res = client.post(
                    "/webhook",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Signature-256": _sign(raw, secret),
                    },
                )
                assert res.status_code == 200, res.text
                item = res.json()["processed"][0]
                wa_turns.append(
                    {
                        "user_message": text,
                        "stage": item["stage"],
                        "case_id": item["case_id"],
                        "agent_reply": item["reply"],
                    }
                )
            _print_scenario(
                "SCENARIO 2: Multi-Turn RTI Conversation via Mock WhatsApp",
                {"sender_id": sender, "turns": wa_turns},
            )

            # ------------------------------------------------------------------
            # SCENARIO 3: Enable tracking and scheduler generates reminders
            # ------------------------------------------------------------------
            track_res = client.post(
                "/track-30d",
                json={
                    "case_id": epfo_case_id,
                    "filing_date": "2025-01-01",
                    "user_id": "kiran-shetty",
                    "channel": "web",
                },
            )
            assert track_res.status_code == 200, track_res.text
            track_data = track_res.json()

            # Simulate scheduler ticks on Day 15, Day 30, and Day 31.
            run_due_reminders(as_of_date="2025-01-16")
            run_due_reminders(as_of_date="2025-01-31")
            run_due_reminders(as_of_date="2025-02-01")
            outbox_entries = read_outbox()
            _print_scenario(
                "SCENARIO 3: Tracking Enabled & Reminder Generation (outbox.jsonl)",
                {
                    "tracking": track_data,
                    "reminders_generated": outbox_entries,
                },
            )

            # ------------------------------------------------------------------
            # SCENARIO 4: Upload government reply & identify partial/missing answers
            # ------------------------------------------------------------------
            reply_doc_bytes = (
                "1. Your EPS-95 pension claim under UAN 100998877665 is currently recorded as received.\n"
                "2. Certified copies of objection memos are still under process and will be provided later.\n"
                "4. Name and designation of the dealing officer is denied under Section 8(1)(j).\n"
            ).encode("utf-8")

            check_res = client.post(
                "/check-reply",
                data={"case_id": str(epfo_case_id), "reply_date": "2025-02-04"},
                files={"reply_file": ("epfo_reply.txt", reply_doc_bytes, "text/plain")},
            )
            assert check_res.status_code == 200, check_res.text
            check_data = check_res.json()
            _print_scenario(
                "SCENARIO 4: Government Reply Upload & Question-wise Analysis",
                {
                    "case_id": check_data["case_id"],
                    "status": check_data["status"],
                    "reply_date": check_data["reply_date"],
                    "analysis": check_data["analysis"],
                },
            )

            # ------------------------------------------------------------------
            # SCENARIO 5: First Appeal draft generated (never auto-submitted)
            # ------------------------------------------------------------------
            _print_scenario(
                "SCENARIO 5: First Appeal Draft Generated",
                check_data["first_appeal"],
            )


if __name__ == "__main__":
    run_demo()
