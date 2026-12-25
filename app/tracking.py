"""Deterministic statutory deadline rules for RTI Act, 2005 tracking."""

from __future__ import annotations

from datetime import date, timedelta


def parse_iso_date(value: str) -> date:
    """Parse a strict YYYY-MM-DD date string."""
    return date.fromisoformat(value.strip())


def calculate_rti_deadlines(
    filing_date_str: str,
    life_or_liberty: bool = False,
    transferred_under_6_3: bool = False,
    involves_third_party: bool = False,
) -> dict[str, str | int]:
    """
    Calculate RTI statutory dates deterministically under the RTI Act, 2005.

    Rules:
    - Life or liberty proviso (Section 7(1)): 48 hours (2 days).
    - Third-party information (Section 11(3)): 40 days.
    - Transfer under Section 6(3): 30 + 5 = 35 days (or 35 days max total).
    - Standard RTI response (Section 7(1)): 30 days.
    - First Appeal window (Section 19(1)): 30 days after response deadline (deemed refusal) or reply receipt.
    """
    filing = parse_iso_date(filing_date_str)

    if life_or_liberty:
        response_days = 2
        basis = "RTI Act, 2005 — Section 7(1) proviso (48 hours for life or liberty)"
    elif involves_third_party:
        response_days = 40
        basis = "RTI Act, 2005 — Section 11(3) (40 days for third-party information)"
    elif transferred_under_6_3:
        response_days = 35
        basis = "RTI Act, 2005 — Section 7(1) + Section 6(3) transfer (30 + 5 days)"
    else:
        response_days = 30
        basis = "RTI Act, 2005 — Section 7(1) (30 days standard response period)"

    due = filing + timedelta(days=response_days)
    day_15 = filing + timedelta(days=15)
    if day_15 > due:
        day_15 = due

    appeal_eligible = due + timedelta(days=1)
    appeal_deadline = due + timedelta(days=30)

    return {
        "filing_date": filing.isoformat(),
        "day_15_date": day_15.isoformat(),
        "due_date": due.isoformat(),
        "first_appeal_eligible_date": appeal_eligible.isoformat(),
        "first_appeal_deadline_date": appeal_deadline.isoformat(),
        "response_days": response_days,
        "statutory_basis": basis,
    }
