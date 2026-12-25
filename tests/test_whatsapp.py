"""Tests for Phase 2 WhatsApp Cloud API integration and shared orchestrator."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.database import get_case, get_conversation, list_whatsapp_messages
from app.whatsapp import download_whatsapp_media, send_template, send_text_message


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _wa_payload(message: dict) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "123456789",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def _post_signed(client: TestClient, payload: dict, secret: str, signature: str | None = None):
    raw = json.dumps(payload).encode("utf-8")
    sig = signature if signature is not None else _sign(raw, secret)
    return client.post(
        "/webhook",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sig,
        },
    )


@pytest.fixture
def wa_env(monkeypatch, tmp_path):
    db_file = tmp_path / "wa_test.db"
    media_dir = tmp_path / "wa_media"
    monkeypatch.setenv("CASE_GUARDIAN_DB", str(db_file))
    monkeypatch.setenv("WHATSAPP_MEDIA_DIR", str(media_dir))
    monkeypatch.setenv("WHATSAPP_MOCK_MODE", "true")
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-secret-123")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "app-secret-456")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return {"db": db_file, "media_dir": media_dir, "secret": "app-secret-456"}


def test_get_webhook_verification(wa_env):
    client = TestClient(main.app)

    ok = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "verify-secret-123",
            "hub.challenge": "987654321",
        },
    )
    assert ok.status_code == 200
    assert ok.text == "987654321"

    bad_token = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "987654321",
        },
    )
    assert bad_token.status_code == 403

    bad_mode = client.get(
        "/webhook",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": "verify-secret-123",
            "hub.challenge": "987654321",
        },
    )
    assert bad_mode.status_code == 403


def test_post_webhook_rejects_invalid_signature(wa_env):
    client = TestClient(main.app)
    payload = _wa_payload(
        {
            "from": "919900001111",
            "id": "wamid.badsig1",
            "type": "text",
            "text": {"body": "Hello"},
        }
    )
    res = _post_signed(client, payload, wa_env["secret"], signature="sha256=deadbeef")
    assert res.status_code == 403


def test_duplicate_wamid_is_ignored(wa_env):
    client = TestClient(main.app)
    payload = _wa_payload(
        {
            "from": "919900002222",
            "id": "wamid.dup001",
            "type": "text",
            "text": {"body": "My EPFO PF claim from March 2025 is pending."},
        }
    )

    first = _post_signed(client, payload, wa_env["secret"])
    assert first.status_code == 200
    assert first.json()["processed"][0]["status"] == "processed"

    second = _post_signed(client, payload, wa_env["secret"])
    assert second.status_code == 200
    assert second.json()["processed"][0]["status"] == "duplicate"

    inbound = [m for m in list_whatsapp_messages("919900002222") if m["direction"] == "in"]
    assert len(inbound) == 1


def test_supports_image_audio_and_pdf_messages(wa_env):
    client = TestClient(main.app)
    sender = "919900003333"

    media_messages = [
        {
            "from": sender,
            "id": "wamid.img001",
            "type": "image",
            "image": {
                "id": "media_img_1",
                "mime_type": "image/jpeg",
                "caption": "Attached rejection screenshot for my issue.",
            },
        },
        {
            "from": sender,
            "id": "wamid.aud001",
            "type": "audio",
            "audio": {
                "id": "media_aud_1",
                "mime_type": "audio/ogg",
                "voice": True,
            },
        },
        {
            "from": sender,
            "id": "wamid.pdf001",
            "type": "document",
            "document": {
                "id": "media_pdf_1",
                "mime_type": "application/pdf",
                "filename": "claim_receipt.pdf",
                "caption": "EPFO",
            },
        },
    ]

    for msg in media_messages:
        res = _post_signed(client, _wa_payload(msg), wa_env["secret"])
        assert res.status_code == 200
        item = res.json()["processed"][0]
        assert item["status"] == "processed"
        assert item["media_downloaded"] is True

    saved = list_whatsapp_messages(sender)
    inbound = [m for m in saved if m["direction"] == "in"]
    assert len(inbound) == 3
    assert all(m["media_local_path"] for m in inbound)
    assert any(m["media_filename"] == "claim_receipt.pdf" for m in inbound)


def test_media_download_uses_graph_api_two_step_flow(wa_env, monkeypatch):
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "test-bearer-token")
    monkeypatch.setenv("WHATSAPP_MOCK_MODE", "false")
    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("Authorization", "")))
        if request.url.path.endswith("/media_42"):
            return httpx.Response(
                200,
                json={"url": "https://lookaside.fbsbx.com/download/42", "mime_type": "application/pdf"},
            )
        return httpx.Response(200, content=b"%PDF-1.4 sample")

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        info = download_whatsapp_media("media_42", filename="notice.pdf", http_client=mock_client)

    assert info["mock"] is False
    assert info["size_bytes"] == len(b"%PDF-1.4 sample")
    assert len(seen_requests) == 2
    assert seen_requests[0][1] == "Bearer test-bearer-token"
    assert seen_requests[1][0] == "https://lookaside.fbsbx.com/download/42"


def test_outbound_send_text_and_template_mock_and_live(wa_env, monkeypatch):
    mock_text = send_text_message("919900004444", "Test reply")
    assert mock_text["mock"] is True
    mock_tpl = send_template("919900004444", "rti_update", language_code="en_US")
    assert mock_tpl["mock"] is True

    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "live-token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "100200300")
    monkeypatch.setenv("WHATSAPP_MOCK_MODE", "false")
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messaging_product": "whatsapp", "messages": [{"id": "wamid.out1"}]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        live_tpl = send_template(
            "919900004444",
            "rti_ready",
            language_code="en_US",
            components=[{"type": "body", "parameters": [{"type": "text", "text": "Case #1"}]}],
            http_client=mock_client,
        )

    assert live_tpl["messages"][0]["id"] == "wamid.out1"
    assert captured[0]["type"] == "template"
    assert captured[0]["template"]["name"] == "rti_ready"


def test_multi_turn_conversation_issue_dept_state_ref_to_draft(wa_env):
    client = TestClient(main.app)
    sender = "919900005555"

    # Turn 1: Issue without department -> asks for department
    r1 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.turn1",
                "type": "text",
                "text": {"body": "My application has been pending since February 2025."},
            }
        ),
        wa_env["secret"],
    )
    assert r1.status_code == 200
    assert r1.json()["processed"][0]["stage"] == "awaiting_department"
    assert get_conversation(sender)["stage"] == "awaiting_department"

    # Turn 2: Ambiguous state department -> asks for state
    r2 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.turn2",
                "type": "text",
                "text": {"body": "Revenue Department"},
            }
        ),
        wa_env["secret"],
    )
    assert r2.status_code == 200
    assert r2.json()["processed"][0]["stage"] == "awaiting_state"
    assert "Karnataka" in r2.json()["processed"][0]["reply"]

    # Turn 3: Provide state -> asks for reference number
    r3 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.turn3",
                "type": "text",
                "text": {"body": "Karnataka"},
            }
        ),
        wa_env["secret"],
    )
    assert r3.status_code == 200
    assert r3.json()["processed"][0]["stage"] == "awaiting_reference"

    # Turn 4: Provide reference number -> completes and generates draft + score
    r4 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.turn4",
                "type": "text",
                "text": {"body": "RD-2025-4455"},
            }
        ),
        wa_env["secret"],
    )
    assert r4.status_code == 200
    item4 = r4.json()["processed"][0]
    assert item4["stage"] == "completed"
    assert item4["case_id"] is not None
    assert "Karnataka Revenue Department" in item4["reply"]
    assert "Readiness Score:" in item4["reply"]
    assert "RD-2025-4455" in item4["reply"]

    saved_case = get_case(item4["case_id"])
    assert saved_case is not None
    assert saved_case["routing"]["state_or_ut"] == "Karnataka"
    assert "RD-2025-4455" in saved_case["draft"]["reference_numbers_included"]

    # Turn 5: Reset command clears state cleanly
    r5 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.turn5",
                "type": "text",
                "text": {"body": "new"},
            }
        ),
        wa_env["secret"],
    )
    assert r5.status_code == 200
    assert r5.json()["processed"][0]["stage"] == "awaiting_issue"


def test_central_authority_skips_state_prompt_and_allows_skip_ref(wa_env):
    client = TestClient(main.app)
    sender = "919900006666"

    # Turn 1: Mentions EPFO (Central) -> skips department and state, goes straight to reference
    r1 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.c1",
                "type": "text",
                "text": {"body": "My EPFO PF withdrawal claim from January 2025 is delayed."},
            }
        ),
        wa_env["secret"],
    )
    assert r1.status_code == 200
    assert r1.json()["processed"][0]["stage"] == "awaiting_reference"

    # Turn 2: User replies 'skip' -> generates draft without inventing reference numbers
    r2 = _post_signed(
        client,
        _wa_payload(
            {
                "from": sender,
                "id": "wamid.c2",
                "type": "text",
                "text": {"body": "skip"},
            }
        ),
        wa_env["secret"],
    )
    assert r2.status_code == 200
    item2 = r2.json()["processed"][0]
    assert item2["stage"] == "completed"
    saved_case = get_case(item2["case_id"])
    assert saved_case["routing"]["jurisdiction"] == "Central"
    assert saved_case["draft"]["reference_numbers_included"] == []


def test_out_of_order_state_and_ref_do_not_drop_replies(wa_env):
    """Regression test: repeated mock replies keep unique wamids and preserve state/ref slots."""
    client = TestClient(main.app)
    sender = "919900007777"

    r1 = _post_signed(
        client,
        _wa_payload({"from": sender, "id": "wamid.ooo1", "type": "text", "text": {"body": "My application has been pending since February 2025."}}),
        wa_env["secret"],
    )
    assert r1.json()["processed"][0]["stage"] == "awaiting_department"

    r2 = _post_signed(
        client,
        _wa_payload({"from": sender, "id": "wamid.ooo2", "type": "text", "text": {"body": "Maharashtra"}}),
        wa_env["secret"],
    )
    assert r2.json()["processed"][0]["stage"] == "awaiting_department"
    assert "Noted state: Maharashtra." in r2.json()["processed"][0]["reply"]

    r3 = _post_signed(
        client,
        _wa_payload({"from": sender, "id": "wamid.ooo3", "type": "text", "text": {"body": "MH-REV-2025-8821"}}),
        wa_env["secret"],
    )
    assert r3.json()["processed"][0]["stage"] == "awaiting_department"
    assert "Saved reference number: MH-REV-2025-8821." in r3.json()["processed"][0]["reply"]

    r4 = _post_signed(
        client,
        _wa_payload({"from": sender, "id": "wamid.ooo4", "type": "text", "text": {"body": "Revenue Department"}}),
        wa_env["secret"],
    )
    item4 = r4.json()["processed"][0]
    assert item4["stage"] == "completed"
    saved_case = get_case(item4["case_id"])
    assert saved_case["routing"]["state_or_ut"] == "Maharashtra"
    assert "MH-REV-2025-8821" in saved_case["draft"]["reference_numbers_included"]

    outbound = [m for m in list_whatsapp_messages(sender) if m["direction"] == "out"]
    assert len(outbound) == 4


def test_repeated_mock_send_creates_unique_wamids(wa_env):
    first = send_text_message("919900008888", "Same reply text")
    second = send_text_message("919900008888", "Same reply text")
    assert first["messages"][0]["id"] != second["messages"][0]["id"]
    outbound = [m for m in list_whatsapp_messages("919900008888") if m["direction"] == "out"]
    assert len(outbound) == 2
