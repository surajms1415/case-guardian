"""Deterministic jurisdiction and authority routing for Case Guardian."""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.schemas import AuthorityMatch, CaseInput, ExtractedCaseData, RoutingResult

RULES_PATH = Path(__file__).parent / "rules" / "rti_authorities.json"


def load_rules(rules_path: Path | None = None) -> tuple[list[dict], dict[str, list[str]]]:
    """Load RTI authorities and state/UT aliases from JSON."""
    path = rules_path or RULES_PATH
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return data["authorities"], data.get("state_aliases", {})


def _to_authority_match(entry: dict) -> AuthorityMatch:
    return AuthorityMatch(
        id=entry["id"],
        name=entry["name"],
        jurisdiction=entry["jurisdiction"],
        state_or_ut=entry.get("state_or_ut"),
        parent_ministry_or_dept=entry.get("parent_ministry_or_dept"),
        public_information_officer=entry["public_information_officer"],
        portal_name=entry.get("portal_name"),
        portal_url=entry.get("portal_url"),
    )


def _contains_phrase(text: str, phrase: str) -> bool:
    """Case-insensitive word-boundary match so short keywords like 'pf' avoid false hits."""
    escaped = re.escape(phrase.strip().lower())
    pattern = rf"(?<![a-z0-9]){escaped}(?![a-z0-9])"
    return re.search(pattern, text) is not None


def _find_keyword_spans(text: str, phrase: str) -> list[tuple[int, int]]:
    """Return all word-boundary match spans for `phrase` in `text`."""
    escaped = re.escape(phrase.strip().lower())
    pattern = rf"(?<![a-z0-9]){escaped}(?![a-z0-9])"
    return [(m.start(), m.end()) for m in re.finditer(pattern, text)]


def _detect_states_in_text(text: str, state_aliases: dict[str, list[str]]) -> list[str]:
    found: list[str] = []
    for canonical, aliases in state_aliases.items():
        if any(_contains_phrase(text, alias) for alias in aliases):
            found.append(canonical)
    return found


def _match_canonical_state(value: str | None, state_aliases: dict[str, list[str]]) -> str | None:
    if not value:
        return None
    normalized = value.strip().lower()
    for canonical, aliases in state_aliases.items():
        if normalized == canonical.lower() or any(_contains_phrase(normalized, alias) for alias in aliases):
            return canonical
    return value.strip()


def _dedupe_entries(entries: list[dict]) -> list[dict]:
    seen: set[str] = set()
    result: list[dict] = []
    for entry in entries:
        if entry["id"] not in seen:
            seen.add(entry["id"])
            result.append(entry)
    return result


def route_case(
    case_input: CaseInput,
    extracted: ExtractedCaseData | None = None,
    rules_path: Path | None = None,
) -> RoutingResult:
    """
    Route an RTI case to Central, State, UT, or Unknown jurisdiction.

    Rules:
    1. Central authorities always take priority over user location.
    2. Never guess jurisdiction when an authority is unknown or state-ambiguous.
    3. Preserve multiple matched authorities so the scorer can warn the user to split filings.
    """
    authorities, state_aliases = load_rules(rules_path)

    text_parts = [case_input.department_hint or "", case_input.description]
    text_parts.extend(case_input.questions)
    if extracted:
        text_parts.append(extracted.normalized_description)
        text_parts.extend(extracted.mentioned_authorities)
        text_parts.extend(extracted.extracted_questions)
        if extracted.location_hint:
            text_parts.append(extracted.location_hint)

    combined_text = " ".join(part for part in text_parts if part).lower()

    # Track specific state/UT clues separately from user's home location.
    explicit_states = _detect_states_in_text(combined_text, state_aliases)
    user_state = _match_canonical_state(
        case_input.applicant_state or case_input.selected_state_or_ut,
        state_aliases,
    )

    # Match authorities by keyword/name while dropping shorter substring matches
    # strictly contained inside a longer match (e.g., "khata" inside "e-khata").
    hits: list[tuple[dict, int, int, str]] = []
    for entry in authorities:
        phrases = [entry["name"].lower(), *(kw.lower() for kw in entry.get("keywords", []))]
        for phrase in phrases:
            for start, end in _find_keyword_spans(combined_text, phrase):
                hits.append((entry, start, end, phrase))

    surviving_hits = [
        (entry, s, e, phrase)
        for entry, s, e, phrase in hits
        if not any(s2 <= s and e <= e2 and (s2, e2) != (s, e) for _, s2, e2, _ in hits)
    ]
    surviving_phrases_by_id: dict[str, set[str]] = {}
    for entry, _, _, phrase in surviving_hits:
        surviving_phrases_by_id.setdefault(entry["id"], set()).add(phrase)
    raw_matches = _dedupe_entries([entry for entry, _, _, _ in surviving_hits])

    if not raw_matches:
        return RoutingResult(
            jurisdiction="Unknown",
            authority=None,
            matched_authorities=[],
            state_or_ut=None,
            needs_clarification=True,
            clarification_question=(
                "Could you please specify the exact government department or public authority "
                "holding the records (for example: EPFO, Passport Seva, Income Tax, Indian Railways, "
                "CBSE, UIDAI, or a specific state department and state/UT)?"
            ),
            priority_applied=False,
            reason="No known RTI authority matched the description. Clarification requested instead of guessing.",
        )

    central_matches = [m for m in raw_matches if m["jurisdiction"] == "Central"]
    regional_matches = [m for m in raw_matches if m["jurisdiction"] in ("State", "UT")]

    # Disambiguate State/UT matches using explicitly mentioned states first, then applicant location.
    disambiguated_regional: list[dict] = []
    if regional_matches:
        if explicit_states:
            state_filtered = [m for m in regional_matches if m.get("state_or_ut") in explicit_states]
            disambiguated_regional = state_filtered or regional_matches
        elif user_state:
            state_filtered = [m for m in regional_matches if m.get("state_or_ut") == user_state]
            disambiguated_regional = state_filtered or regional_matches
        else:
            # Avoid silently collapsing generic terms like "revenue department" across multiple states.
            disambiguated_regional = regional_matches

    # Rule 1: Central authority ALWAYS takes priority over user location.
    if central_matches:
        # Keep any genuinely unambiguous regional authority alongside Central so multi-dept scorer catches it.
        extra_regional: list[dict] = []
        if regional_matches:
            # Only treat regional matches as real co-authorities if explicitly narrowed to <= 1 state per dept.
            # If user explicitly named a regional body (e.g. BBMP, GHMC, BMC), include it.
            for rm in disambiguated_regional:
                if _is_specific_authority_match(rm, surviving_phrases_by_id.get(rm["id"], set())):
                    extra_regional.append(rm)

        all_matched = _dedupe_entries(central_matches + extra_regional)
        primary = central_matches[0]
        priority_applied = bool(user_state or explicit_states)

        if len(all_matched) > 1:
            names = ", ".join(m["name"] for m in all_matched)
            reason = (
                f"Central authority '{primary['name']}' takes priority over user location. "
                f"Multiple authorities detected ({names}); separate RTI applications are recommended."
            )
        elif priority_applied:
            loc = ", ".join(explicit_states) if explicit_states else user_state
            reason = (
                f"Matched Central authority '{primary['name']}'. "
                f"Central jurisdiction takes priority over applicant/reference location ({loc})."
            )
        else:
            reason = f"Matched Central authority '{primary['name']}'."

        return RoutingResult(
            jurisdiction="Central",
            authority=_to_authority_match(primary),
            matched_authorities=[_to_authority_match(m) for m in all_matched],
            state_or_ut=None,
            needs_clarification=False,
            clarification_question=None,
            priority_applied=priority_applied,
            reason=reason,
        )

    # Only State / UT authorities matched.
    # If one or more regional authorities were matched via specific names/keywords,
    # drop purely generic-keyword overlaps (e.g., "mutation" when "BBMP e-khata" is explicit).
    specific_regional = [
        m for m in disambiguated_regional
        if _is_specific_authority_match(m, surviving_phrases_by_id.get(m["id"], set()))
    ]
    if specific_regional:
        disambiguated_regional = specific_regional

    unique_states = sorted({m["state_or_ut"] for m in disambiguated_regional if m.get("state_or_ut")})

    if len(unique_states) > 1:
        options = ", ".join(unique_states)
        return RoutingResult(
            jurisdiction="Unknown",
            authority=None,
            matched_authorities=[_to_authority_match(m) for m in disambiguated_regional],
            state_or_ut=None,
            needs_clarification=True,
            clarification_question=(
                f"This department exists in multiple states/UTs ({options}). "
                "Which specific state or Union Territory holds your records?"
            ),
            priority_applied=False,
            reason=(
                f"Matched state/UT department across multiple regions ({options}) without a clear state/UT. "
                "Clarification requested instead of guessing."
            ),
        )

    primary = disambiguated_regional[0]
    matched_models = [_to_authority_match(m) for m in disambiguated_regional]
    jurisdiction = primary["jurisdiction"]
    state_or_ut = primary.get("state_or_ut")

    if len(disambiguated_regional) > 1:
        names = ", ".join(m["name"] for m in disambiguated_regional)
        reason = (
            f"Matched multiple {jurisdiction} authorities in {state_or_ut} ({names}). "
            "Separate RTI applications are recommended."
        )
    else:
        reason = f"Matched {jurisdiction} authority '{primary['name']}' ({state_or_ut})."

    return RoutingResult(
        jurisdiction=jurisdiction,
        authority=matched_models[0],
        matched_authorities=matched_models,
        state_or_ut=state_or_ut,
        needs_clarification=False,
        clarification_question=None,
        priority_applied=False,
        reason=reason,
    )


def _is_specific_authority_match(entry: dict, matched_phrases: set[str]) -> bool:
    """Return True when a regional authority was matched via a state-specific keyword or name."""
    if entry["name"].lower() in matched_phrases:
        return True
    generic_keywords = {
        "revenue department",
        "land record",
        "mutation",
        "tahsildar",
        "property tax",
        "ward office",
        "building plan",
        "trade license",
        "state police",
        "police station",
        "fir",
        "rto",
        "driving license",
        "vehicle registration",
        "rc card",
    }
    return any(phrase not in generic_keywords for phrase in matched_phrases)
