"""APScheduler reminder engine for tracked RTI applications."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler

from app.database import list_tracked_cases, record_reminder_sent
from app.tracking import parse_iso_date

DEFAULT_OUTBOX_PATH = os.getenv("CASE_GUARDIAN_OUTBOX", "outbox.jsonl")


def _outbox_file(outbox_path: str | Path | None = None) -> Path:
    path = Path(outbox_path or os.getenv("CASE_GUARDIAN_OUTBOX", DEFAULT_OUTBOX_PATH))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _reminder_mode() -> str:
    return os.getenv("CASE_GUARDIAN_REMINDER_MODE", "demo").strip().lower()


def _write_outbox_entry(entry: dict[str, Any], outbox_path: str | Path | None = None) -> None:
    target = _outbox_file(outbox_path)
    with target.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_outbox(outbox_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Read all reminder records written to outbox.jsonl."""
    target = _outbox_file(outbox_path)
    if not target.exists():
        return []
    entries: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped:
                entries.append(json.loads(stripped))
    return entries


def build_case_reminders(case_record: dict[str, Any], as_of: date) -> list[dict[str, str]]:
    """Determine which reminders are due for a tracked case on `as_of`."""
    if not case_record.get("tracking_enabled"):
        return []
    # Skip reminders once a reply has already been logged and processed.
    if case_record.get("reply_date") or case_record.get("status") in ("answered", "closed"):
        return []

    case_id = case_record["case_id"]
    authority = case_record.get("authority") or "the Public Authority"
    due_date_str = case_record.get("due_date")
    day_15_str = case_record.get("day_15_date")
    appeal_eligible_str = case_record.get("appeal_eligible_date")
    appeal_deadline_str = case_record.get("appeal_deadline_date")

    if not due_date_str or not day_15_str or not appeal_eligible_str:
        return []

    day_15_date = parse_iso_date(day_15_str)
    due_date = parse_iso_date(due_date_str)
    appeal_eligible = parse_iso_date(appeal_eligible_str)

    due_reminders: list[dict[str, str]] = []

    if as_of >= day_15_date and day_15_date < due_date:
        due_reminders.append(
            {
                "reminder_type": "DAY_15_STATUS_CHECK",
                "scheduled_date": day_15_date.isoformat(),
                "message": (
                    f"Day-15 status check for RTI Case #{case_id} ({authority}): "
                    f"No reply is logged yet. Statutory response deadline is {due_date_str}."
                ),
            }
        )

    if as_of >= due_date:
        due_reminders.append(
            {
                "reminder_type": "RESPONSE_DEADLINE",
                "scheduled_date": due_date.isoformat(),
                "message": (
                    f"Response deadline reminder for RTI Case #{case_id} ({authority}): "
                    f"The statutory deadline ({due_date_str}) has been reached. Check if a reply was received."
                ),
            }
        )

    if as_of >= appeal_eligible:
        deadline_hint = (
            f" File before {appeal_deadline_str}." if appeal_deadline_str else ""
        )
        due_reminders.append(
            {
                "reminder_type": "FIRST_APPEAL_ELIGIBILITY",
                "scheduled_date": appeal_eligible.isoformat(),
                "message": (
                    f"First Appeal eligibility reminder for RTI Case #{case_id} ({authority}): "
                    f"Since no reply was logged by {due_date_str}, you may be eligible to file a "
                    f"First Appeal under Section 19(1) (deemed refusal, Section 7(2)).{deadline_hint}"
                ),
            }
        )

    return due_reminders


def run_due_reminders(
    as_of_date: date | str | None = None,
    db_path: str | Path | None = None,
    outbox_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Evaluate all tracked cases and emit due reminders idempotently.

    In demo mode (default), appends reminder messages to `outbox.jsonl`
    instead of sending real WhatsApp messages.
    """
    if as_of_date is None:
        as_of = date.today()
    elif isinstance(as_of_date, str):
        as_of = parse_iso_date(as_of_date)
    else:
        as_of = as_of_date

    mode = _reminder_mode()
    emitted: list[dict[str, Any]] = []

    for case_record in list_tracked_cases(db_path=db_path):
        for reminder in build_case_reminders(case_record, as_of):
            is_new = record_reminder_sent(
                case_id=case_record["case_id"],
                reminder_type=reminder["reminder_type"],
                scheduled_date=reminder["scheduled_date"],
                message=reminder["message"],
                db_path=db_path,
            )
            if not is_new:
                continue

            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "mode": mode,
                "case_id": case_record["case_id"],
                "user_id": case_record.get("user_id"),
                "channel": case_record.get("channel"),
                "authority": case_record.get("authority"),
                "due_date": case_record.get("due_date"),
                "reminder_type": reminder["reminder_type"],
                "scheduled_date": reminder["scheduled_date"],
                "message": reminder["message"],
            }

            if mode == "demo":
                _write_outbox_entry(entry, outbox_path=outbox_path)
            else:
                # Hook for live outbound WhatsApp delivery when enabled.
                from app.whatsapp import send_text_message

                if case_record.get("channel") == "whatsapp" and case_record.get("user_id"):
                    send_text_message(
                        to=str(case_record["user_id"]),
                        body=reminder["message"],
                        db_path=db_path,
                    )
                else:
                    _write_outbox_entry(entry, outbox_path=outbox_path)

            emitted.append(entry)

    return emitted


def create_scheduler(
    db_path: str | Path | None = None,
    outbox_path: str | Path | None = None,
    interval_hours: int = 24,
) -> BackgroundScheduler:
    """Create an APScheduler BackgroundScheduler running RTI reminder checks."""
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        run_due_reminders,
        trigger="interval",
        hours=interval_hours,
        id="rti_reminder_check",
        replace_existing=True,
        kwargs={"db_path": db_path, "outbox_path": outbox_path},
    )
    return scheduler
