"""Meta WhatsApp Cloud API helpers with mock mode support."""

from __future__ import annotations

import hashlib
import hmac
import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import Any

import httpx

from app.database import save_whatsapp_message

SUPPORTED_MEDIA_TYPES = ("image", "audio", "document")


def is_mock_mode() -> bool:
    """Return True when WhatsApp should run locally without calling Meta Graph API."""
    return os.getenv("WHATSAPP_MOCK_MODE", "true").strip().lower() in {"1", "true", "yes"}


def _graph_base_url() -> str:
    version = os.getenv("WHATSAPP_GRAPH_API_VERSION", "v22.0").strip()
    return f"https://graph.facebook.com/{version}"


def _media_dir() -> Path:
    path = Path(os.getenv("WHATSAPP_MEDIA_DIR", "whatsapp_media"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def verify_webhook_token(mode: str | None, verify_token: str | None) -> bool:
    """Verify Meta GET /webhook subscription challenge parameters."""
    expected = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()
    if mode != "subscribe" or not verify_token:
        return False
    if not expected:
        return False
    return hmac.compare_digest(verify_token, expected)


def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """
    Verify Meta POST /webhook `X-Hub-Signature-256` using HMAC SHA256.

    - If `WHATSAPP_APP_SECRET` is configured, signature validation is always enforced.
    - If `WHATSAPP_APP_SECRET` is unset, only mock mode is allowed to proceed.
    """
    app_secret = os.getenv("WHATSAPP_APP_SECRET", "").strip()
    if not app_secret:
        return is_mock_mode()

    if not signature_header or not signature_header.startswith("sha256="):
        return False

    received_hex = signature_header.split("=", 1)[1].strip()
    expected_hex = hmac.new(
        app_secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(received_hex, expected_hex)


def parse_webhook_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized incoming messages from a Meta WhatsApp webhook payload."""
    parsed: list[dict[str, Any]] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for msg in value.get("messages", []):
                msg_type = msg.get("type", "unknown")
                item: dict[str, Any] = {
                    "wamid": msg.get("id"),
                    "sender_id": msg.get("from", ""),
                    "timestamp": msg.get("timestamp"),
                    "type": msg_type,
                    "body": None,
                    "media_id": None,
                    "mime_type": None,
                    "filename": None,
                    "is_voice": False,
                    "raw": msg,
                }
                if msg_type == "text":
                    item["body"] = (msg.get("text") or {}).get("body", "")
                elif msg_type in SUPPORTED_MEDIA_TYPES:
                    media = msg.get(msg_type) or {}
                    item["media_id"] = media.get("id")
                    item["mime_type"] = media.get("mime_type")
                    item["body"] = media.get("caption")
                    if msg_type == "document":
                        item["filename"] = media.get("filename")
                    if msg_type == "audio":
                        item["is_voice"] = bool(media.get("voice", False))
                parsed.append(item)
    return parsed


def _safe_filename(media_id: str, mime_type: str | None, filename: str | None) -> str:
    if filename:
        cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).name)
        return f"{media_id}_{cleaned}"
    ext = mimetypes.guess_extension(mime_type or "") or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    return f"{media_id}{ext}"


def download_whatsapp_media(
    media_id: str,
    mime_type: str | None = None,
    filename: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Download WhatsApp media using Meta Graph API media ID.

    In mock mode (when no `http_client` is passed), writes a small placeholder
    file locally so workflows run end-to-end without Meta credentials.
    """
    target_dir = _media_dir()
    if http_client is None and is_mock_mode():
        out_name = _safe_filename(media_id, mime_type, filename)
        out_path = target_dir / out_name
        mock_bytes = f"MOCK_WHATSAPP_MEDIA:{media_id}:{mime_type or 'unknown'}".encode("utf-8")
        out_path.write_bytes(mock_bytes)
        return {
            "media_id": media_id,
            "mime_type": mime_type or "application/octet-stream",
            "filename": filename or out_name,
            "local_path": str(out_path),
            "size_bytes": len(mock_bytes),
            "mock": True,
        }

    access_token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    if not access_token:
        raise RuntimeError("WHATSAPP_ACCESS_TOKEN is required to download WhatsApp media.")

    headers = {"Authorization": f"Bearer {access_token}"}
    meta_url = f"{_graph_base_url()}/{media_id}"

    def _fetch(client: httpx.Client) -> dict[str, Any]:
        info_res = client.get(meta_url, headers=headers)
        info_res.raise_for_status()
        info = info_res.json()

        download_url = info.get("url")
        resolved_mime = info.get("mime_type") or mime_type or "application/octet-stream"
        if not download_url:
            raise RuntimeError(f"Graph API did not return a download URL for media_id={media_id}")

        file_res = client.get(download_url, headers=headers)
        file_res.raise_for_status()

        out_name = _safe_filename(media_id, resolved_mime, filename)
        out_path = target_dir / out_name
        out_path.write_bytes(file_res.content)
        return {
            "media_id": media_id,
            "mime_type": resolved_mime,
            "filename": filename or out_name,
            "local_path": str(out_path),
            "size_bytes": len(file_res.content),
            "mock": False,
        }

    if http_client is not None:
        return _fetch(http_client)

    with httpx.Client(timeout=30.0) as client:
        return _fetch(client)


def _send_graph_payload(
    to: str,
    payload: dict[str, Any],
    message_type: str,
    summary_body: str,
    http_client: httpx.Client | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    if http_client is None and is_mock_mode():
        mock_wamid = f"mock_{to}_{uuid.uuid4().hex[:16]}"
        response = {
            "messaging_product": "whatsapp",
            "mock": True,
            "contacts": [{"wa_id": to}],
            "messages": [{"id": mock_wamid}],
        }
        save_whatsapp_message(
            sender_id=to,
            direction="out",
            message_type=message_type,
            wamid=mock_wamid,
            body=summary_body,
            raw_payload=response,
            db_path=db_path,
        )
        return response

    access_token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    if not access_token or not phone_number_id:
        raise RuntimeError(
            "WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID are required for live WhatsApp sends."
        )

    url = f"{_graph_base_url()}/{phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    if http_client is not None:
        res = http_client.post(url, headers=headers, json=payload)
        res.raise_for_status()
        data = res.json()
    else:
        with httpx.Client(timeout=20.0) as client:
            res = client.post(url, headers=headers, json=payload)
            res.raise_for_status()
            data = res.json()

    messages = data.get("messages") or []
    out_wamid = messages[0].get("id") if messages else None
    save_whatsapp_message(
        sender_id=to,
        direction="out",
        message_type=message_type,
        wamid=out_wamid,
        body=summary_body,
        raw_payload=data,
        db_path=db_path,
    )
    return data


def send_text_message(
    to: str,
    body: str,
    http_client: httpx.Client | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Send a plain text message via Meta WhatsApp Cloud API (or record it in mock mode)."""
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"body": body},
    }
    return _send_graph_payload(
        to=to,
        payload=payload,
        message_type="text",
        summary_body=body,
        http_client=http_client,
        db_path=db_path,
    )


def send_template(
    to: str,
    template_name: str,
    language_code: str = "en_US",
    components: list[dict[str, Any]] | None = None,
    http_client: httpx.Client | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Send an approved WhatsApp template message via Meta Graph API (or mock mode)."""
    template_obj: dict[str, Any] = {
        "name": template_name,
        "language": {"code": language_code},
    }
    if components:
        template_obj["components"] = components

    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": template_obj,
    }
    return _send_graph_payload(
        to=to,
        payload=payload,
        message_type="template",
        summary_body=f"template:{template_name}",
        http_client=http_client,
        db_path=db_path,
    )
