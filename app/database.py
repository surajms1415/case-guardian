"""Lightweight SQLite storage for Case Guardian."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.schemas import CaseInput, ExtractedCaseData, RiskReport, RoutingResult, RTIDraft

DEFAULT_DB_PATH = os.getenv("CASE_GUARDIAN_DB", "case_guardian.db")


@contextmanager
def _connect(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    path = Path(db_path or os.getenv("CASE_GUARDIAN_DB", DEFAULT_DB_PATH))
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db(db_path: str | Path | None = None) -> None:
    """Create Case Guardian tables if they do not already exist."""
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id INTEGER,
                user_id TEXT,
                authority TEXT,
                filing_date TEXT,
                due_date TEXT,
                status TEXT NOT NULL DEFAULT 'drafted',
                channel TEXT NOT NULL DEFAULT 'web',
                created_at TEXT NOT NULL,
                input_json TEXT NOT NULL,
                extracted_json TEXT NOT NULL,
                routing_json TEXT NOT NULL,
                risk_report_json TEXT NOT NULL,
                draft_json TEXT NOT NULL,
                day_15_date TEXT,
                appeal_eligible_date TEXT,
                appeal_deadline_date TEXT,
                response_days INTEGER,
                statutory_basis TEXT,
                tracking_enabled INTEGER NOT NULL DEFAULT 0,
                reply_date TEXT,
                reply_text TEXT,
                reply_analysis_json TEXT,
                first_appeal_json TEXT
            )
            """
        )
        # Non-destructive migration for existing Phase 1/2 SQLite databases.
        migrations = [
            ("case_id", "INTEGER"),
            ("user_id", "TEXT"),
            ("authority", "TEXT"),
            ("filing_date", "TEXT"),
            ("due_date", "TEXT"),
            ("status", "TEXT NOT NULL DEFAULT 'drafted'"),
            ("channel", "TEXT NOT NULL DEFAULT 'web'"),
            ("day_15_date", "TEXT"),
            ("appeal_eligible_date", "TEXT"),
            ("appeal_deadline_date", "TEXT"),
            ("response_days", "INTEGER"),
            ("statutory_basis", "TEXT"),
            ("tracking_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("reply_date", "TEXT"),
            ("reply_text", "TEXT"),
            ("reply_analysis_json", "TEXT"),
            ("first_appeal_json", "TEXT"),
        ]
        for col, ddl in migrations:
            _ensure_column(conn, "cases", col, ddl)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id INTEGER NOT NULL,
                reminder_type TEXT NOT NULL,
                scheduled_date TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                message TEXT NOT NULL,
                UNIQUE(case_id, reminder_type)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS whatsapp_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                wamid TEXT UNIQUE,
                sender_id TEXT NOT NULL,
                direction TEXT NOT NULL,
                message_type TEXT NOT NULL,
                body TEXT,
                media_id TEXT,
                media_mime_type TEXT,
                media_filename TEXT,
                media_local_path TEXT,
                raw_json TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                sender_id TEXT PRIMARY KEY,
                stage TEXT NOT NULL,
                issue_text TEXT,
                department_hint TEXT,
                state_hint TEXT,
                reference_numbers_json TEXT NOT NULL,
                media_notes_json TEXT NOT NULL,
                last_case_id INTEGER,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def save_case(
    case_input: CaseInput,
    extracted: ExtractedCaseData,
    routing: RoutingResult,
    risk_report: RiskReport,
    draft: RTIDraft,
    db_path: str | Path | None = None,
    user_id: str | None = None,
    channel: str = "web",
) -> int:
    """Persist a processed case and return its row ID (`case_id`)."""
    init_db(db_path)
    created_at = datetime.now(timezone.utc).isoformat()
    authority = routing.authority.name if routing.authority else "To be confirmed"
    resolved_user_id = user_id or case_input.applicant_name or "anonymous"
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO cases (
                user_id,
                authority,
                status,
                channel,
                created_at,
                input_json,
                extracted_json,
                routing_json,
                risk_report_json,
                draft_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                resolved_user_id,
                authority,
                "drafted",
                channel,
                created_at,
                case_input.model_dump_json(),
                extracted.model_dump_json(),
                routing.model_dump_json(),
                risk_report.model_dump_json(),
                draft.model_dump_json(),
            ),
        )
        case_id = int(cursor.lastrowid)
        conn.execute("UPDATE cases SET case_id = ? WHERE id = ?", (case_id, case_id))
        conn.commit()
        return case_id


def _row_to_case_dict(row: sqlite3.Row) -> dict:
    return {
        "case_id": row["id"],
        "user_id": row["user_id"],
        "authority": row["authority"],
        "filing_date": row["filing_date"],
        "due_date": row["due_date"],
        "day_15_date": row["day_15_date"],
        "appeal_eligible_date": row["appeal_eligible_date"],
        "appeal_deadline_date": row["appeal_deadline_date"],
        "response_days": row["response_days"],
        "statutory_basis": row["statutory_basis"],
        "status": row["status"],
        "channel": row["channel"],
        "tracking_enabled": bool(row["tracking_enabled"]),
        "reply_date": row["reply_date"],
        "reply_text": row["reply_text"],
        "reply_analysis": json.loads(row["reply_analysis_json"]) if row["reply_analysis_json"] else None,
        "first_appeal": json.loads(row["first_appeal_json"]) if row["first_appeal_json"] else None,
        "created_at": row["created_at"],
        "input": json.loads(row["input_json"]),
        "extracted": json.loads(row["extracted_json"]),
        "routing": json.loads(row["routing_json"]),
        "risk_report": json.loads(row["risk_report_json"]),
        "draft": json.loads(row["draft_json"]),
    }


def get_case(case_id: int, db_path: str | Path | None = None) -> dict | None:
    """Fetch a single saved case by ID."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        return None
    return _row_to_case_dict(row)


def update_case_tracking(
    case_id: int,
    filing_date: str,
    due_date: str,
    day_15_date: str,
    appeal_eligible_date: str,
    appeal_deadline_date: str,
    response_days: int,
    statutory_basis: str,
    user_id: str | None = None,
    authority: str | None = None,
    channel: str | None = None,
    status: str = "tracking",
    db_path: str | Path | None = None,
) -> dict | None:
    """Enable statutory deadline tracking on an existing case."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            UPDATE cases SET
                case_id = ?,
                user_id = ?,
                authority = ?,
                filing_date = ?,
                due_date = ?,
                day_15_date = ?,
                appeal_eligible_date = ?,
                appeal_deadline_date = ?,
                response_days = ?,
                statutory_basis = ?,
                status = ?,
                channel = ?,
                tracking_enabled = 1
            WHERE id = ?
            """,
            (
                case_id,
                user_id if user_id is not None else row["user_id"],
                authority if authority is not None else row["authority"],
                filing_date,
                due_date,
                day_15_date,
                appeal_eligible_date,
                appeal_deadline_date,
                response_days,
                statutory_basis,
                status,
                channel if channel is not None else row["channel"],
                case_id,
            ),
        )
        conn.commit()
    return get_case(case_id, db_path=db_path)


def list_tracked_cases(db_path: str | Path | None = None) -> list[dict]:
    """Return all cases with tracking enabled."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM cases WHERE tracking_enabled = 1 ORDER BY id ASC"
        ).fetchall()
    return [_row_to_case_dict(row) for row in rows]


def save_reply_check(
    case_id: int,
    status: str,
    reply_date: str | None,
    reply_text: str,
    analysis_dict: dict,
    first_appeal_dict: dict | None,
    db_path: str | Path | None = None,
) -> dict | None:
    """Persist reply analysis and optional First Appeal draft on a case."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT id FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            return None
        conn.execute(
            """
            UPDATE cases SET
                status = ?,
                reply_date = ?,
                reply_text = ?,
                reply_analysis_json = ?,
                first_appeal_json = ?
            WHERE id = ?
            """,
            (
                status,
                reply_date,
                reply_text,
                json.dumps(analysis_dict, ensure_ascii=False),
                json.dumps(first_appeal_dict, ensure_ascii=False) if first_appeal_dict else None,
                case_id,
            ),
        )
        conn.commit()
    return get_case(case_id, db_path=db_path)


def record_reminder_sent(
    case_id: int,
    reminder_type: str,
    scheduled_date: str,
    message: str,
    db_path: str | Path | None = None,
) -> bool:
    """Record a reminder atomically; returns False if it was already generated."""
    init_db(db_path)
    sent_at = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        try:
            conn.execute(
                """
                INSERT INTO reminders (case_id, reminder_type, scheduled_date, sent_at, message)
                VALUES (?, ?, ?, ?, ?)
                """,
                (case_id, reminder_type, scheduled_date, sent_at, message),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


def list_reminders(case_id: int | None = None, db_path: str | Path | None = None) -> list[dict]:
    """Return recorded reminders, optionally filtered by case ID."""
    init_db(db_path)
    with _connect(db_path) as conn:
        if case_id is not None:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE case_id = ? ORDER BY id ASC",
                (case_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM reminders ORDER BY id ASC").fetchall()
    return [dict(row) for row in rows]


def list_cases(limit: int = 50, db_path: str | Path | None = None) -> list[dict]:
    """Return recent saved case summaries."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, created_at, routing_json, risk_report_json FROM cases ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {
            "case_id": row["id"],
            "created_at": row["created_at"],
            "routing": json.loads(row["routing_json"]),
            "risk_report": json.loads(row["risk_report_json"]),
        }
        for row in rows
    ]


def save_whatsapp_message(
    sender_id: str,
    direction: str,
    message_type: str,
    wamid: str | None = None,
    body: str | None = None,
    media_id: str | None = None,
    media_mime_type: str | None = None,
    media_filename: str | None = None,
    media_local_path: str | None = None,
    raw_payload: dict | None = None,
    db_path: str | Path | None = None,
) -> tuple[int | None, bool]:
    """
    Save an inbound or outbound WhatsApp message.

    Returns `(row_id, is_duplicate)`. Duplicate inbound `wamid` values are
    rejected atomically via the SQLite UNIQUE constraint.
    """
    init_db(db_path)
    created_at = datetime.now(timezone.utc).isoformat()
    raw_json = json.dumps(raw_payload, ensure_ascii=False) if raw_payload is not None else None
    with _connect(db_path) as conn:
        try:
            cursor = conn.execute(
                """
                INSERT INTO whatsapp_messages (
                    wamid,
                    sender_id,
                    direction,
                    message_type,
                    body,
                    media_id,
                    media_mime_type,
                    media_filename,
                    media_local_path,
                    raw_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wamid,
                    sender_id,
                    direction,
                    message_type,
                    body,
                    media_id,
                    media_mime_type,
                    media_filename,
                    media_local_path,
                    raw_json,
                    created_at,
                ),
            )
            conn.commit()
            return int(cursor.lastrowid), False
        except sqlite3.IntegrityError:
            return None, True


def get_whatsapp_message_by_wamid(wamid: str, db_path: str | Path | None = None) -> dict | None:
    """Return a saved WhatsApp message by Meta message ID (`wamid`)."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM whatsapp_messages WHERE wamid = ?", (wamid,)).fetchone()
    if row is None:
        return None
    return dict(row)


def list_whatsapp_messages(
    sender_id: str | None = None,
    limit: int = 50,
    db_path: str | Path | None = None,
) -> list[dict]:
    """List saved WhatsApp messages, optionally filtered by sender ID."""
    init_db(db_path)
    with _connect(db_path) as conn:
        if sender_id:
            rows = conn.execute(
                "SELECT * FROM whatsapp_messages WHERE sender_id = ? ORDER BY id DESC LIMIT ?",
                (sender_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM whatsapp_messages ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(row) for row in rows]


def get_conversation(sender_id: str, db_path: str | Path | None = None) -> dict | None:
    """Fetch persisted multi-turn conversation state for a WhatsApp sender."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE sender_id = ?",
            (sender_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "sender_id": row["sender_id"],
        "stage": row["stage"],
        "issue_text": row["issue_text"],
        "department_hint": row["department_hint"],
        "state_hint": row["state_hint"],
        "reference_numbers": json.loads(row["reference_numbers_json"]),
        "media_notes": json.loads(row["media_notes_json"]),
        "last_case_id": row["last_case_id"],
        "updated_at": row["updated_at"],
    }


def upsert_conversation(
    sender_id: str,
    stage: str,
    issue_text: str | None = None,
    department_hint: str | None = None,
    state_hint: str | None = None,
    reference_numbers: list[str] | None = None,
    media_notes: list[str] | None = None,
    last_case_id: int | None = None,
    db_path: str | Path | None = None,
) -> dict:
    """Insert or update a WhatsApp sender's conversation state in SQLite."""
    init_db(db_path)
    updated_at = datetime.now(timezone.utc).isoformat()
    refs = reference_numbers if reference_numbers is not None else []
    notes = media_notes if media_notes is not None else []
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO conversations (
                sender_id,
                stage,
                issue_text,
                department_hint,
                state_hint,
                reference_numbers_json,
                media_notes_json,
                last_case_id,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sender_id) DO UPDATE SET
                stage = excluded.stage,
                issue_text = excluded.issue_text,
                department_hint = excluded.department_hint,
                state_hint = excluded.state_hint,
                reference_numbers_json = excluded.reference_numbers_json,
                media_notes_json = excluded.media_notes_json,
                last_case_id = excluded.last_case_id,
                updated_at = excluded.updated_at
            """,
            (
                sender_id,
                stage,
                issue_text,
                department_hint,
                state_hint,
                json.dumps(refs, ensure_ascii=False),
                json.dumps(notes, ensure_ascii=False),
                last_case_id,
                updated_at,
            ),
        )
        conn.commit()
    return {
        "sender_id": sender_id,
        "stage": stage,
        "issue_text": issue_text,
        "department_hint": department_hint,
        "state_hint": state_hint,
        "reference_numbers": refs,
        "media_notes": notes,
        "last_case_id": last_case_id,
        "updated_at": updated_at,
    }


def reset_conversation(sender_id: str, db_path: str | Path | None = None) -> None:
    """Clear a sender's conversation state."""
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM conversations WHERE sender_id = ?", (sender_id,))
        conn.commit()
