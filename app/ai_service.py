"""Gemini-powered extraction service for Case Guardian."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from dotenv import load_dotenv

from app.schemas import CaseInput, ExtractedCaseData

load_dotenv()

DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

EXTRACTION_SYSTEM_PROMPT = """
You are Case Guardian's intake extraction assistant for Indian RTI (Right to Information Act, 2005) applications.

Your job:
1. Understand plain-language or regional-language Indian citizen requests (Hindi, Kannada, Telugu, Marathi, Tamil, Malayalam, Bengali, English, or code-mixed text).
2. Translate/normalize the request into clear, factual English in `normalized_description`.
3. Extract ONLY facts explicitly stated in the user input.
4. NEVER invent names, dates, file numbers, claim IDs, PNR numbers, or facts.
5. Extract any specific public authorities mentioned, specific questions asked, explicit reference numbers, time period, location hint, applicant name (if stated in text), and missing details.
6. Return ONLY valid JSON matching the exact schema below:

{
  "detected_language": "en|hi|kn|te|mr|ta|other",
  "normalized_description": "string",
  "mentioned_authorities": ["string"],
  "extracted_questions": ["string"],
  "reference_numbers": ["string"],
  "time_period": "string or null",
  "location_hint": "string or null",
  "applicant_name": "string or null",
  "missing_details": ["string"]
}
""".strip()

# Matches common alphanumeric IDs/reference numbers explicitly written by users (e.g. UAN, ARN, PNR, File No.)
_REF_PATTERN = re.compile(
    r"\b(?:ref|arn|uan|pnr|ack|ticket|claim|file|application|complaint|case|fir|pan|itr|order)"
    r"[\s#:./-]*(?:no\.?|number|id)?[\s#:./-]*([A-Z0-9][A-Z0-9/-]{4,24})\b",
    re.IGNORECASE,
)

_TIME_PATTERN = re.compile(
    r"\b(?:\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{4}"
    r"|(?:20\d{2}|19\d{2})(?:\s*-\s*(?:20\d{2}|\d{2}))?)\b",
    re.IGNORECASE,
)

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_KANNADA_RE = re.compile(r"[\u0C80-\u0CFF]")
_TELUGU_RE = re.compile(r"[\u0C00-\u0C7F]")
_TAMIL_RE = re.compile(r"[\u0B80-\u0BFF]")


def _detect_language(text: str, hint: str | None = None) -> str:
    if hint:
        return hint.strip().lower()
    if _KANNADA_RE.search(text):
        return "kn"
    if _TELUGU_RE.search(text):
        return "te"
    if _TAMIL_RE.search(text):
        return "ta"
    if _DEVANAGARI_RE.search(text):
        return "hi"
    return "en"


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_gemini_json(raw_text: str, fallback_description: str, source: str = "gemini") -> ExtractedCaseData:
    cleaned = _strip_json_fences(raw_text)
    payload = json.loads(cleaned)
    return ExtractedCaseData(
        detected_language=payload.get("detected_language") or "en",
        normalized_description=payload.get("normalized_description") or fallback_description,
        mentioned_authorities=[str(x).strip() for x in payload.get("mentioned_authorities", []) if str(x).strip()],
        extracted_questions=[str(x).strip() for x in payload.get("extracted_questions", []) if str(x).strip()],
        reference_numbers=[str(x).strip() for x in payload.get("reference_numbers", []) if str(x).strip()],
        time_period=payload.get("time_period"),
        location_hint=payload.get("location_hint"),
        applicant_name=payload.get("applicant_name"),
        missing_details=[str(x).strip() for x in payload.get("missing_details", []) if str(x).strip()],
        source=source,  # type: ignore[arg-type]
    )


def _fallback_extract(case_input: CaseInput) -> ExtractedCaseData:
    """Safe rule-based fallback used when GEMINI_API_KEY is absent or unavailable."""
    text = case_input.description.strip()

    refs: list[str] = list(dict.fromkeys(r.strip() for r in case_input.reference_numbers if r.strip()))
    for match in _REF_PATTERN.finditer(text):
        candidate = match.group(1).strip()
        if any(ch.isdigit() for ch in candidate) and candidate not in refs:
            refs.append(candidate)

    questions = [q.strip() for q in case_input.questions if q.strip()]
    if not questions:
        for sentence in re.split(r"(?<=[?.\n])\s+", text):
            s = sentence.strip()
            if s.endswith("?") and len(s) > 4:
                questions.append(s)

    time_match = _TIME_PATTERN.search(text)
    time_period = time_match.group(0) if time_match else None

    mentioned: list[str] = []
    if case_input.department_hint and case_input.department_hint.strip():
        mentioned.append(case_input.department_hint.strip())

    missing: list[str] = []
    if not case_input.applicant_name:
        missing.append("applicant_name")
    if not case_input.applicant_address:
        missing.append("applicant_address")
    if not questions:
        missing.append("specific_questions")
    if not time_period:
        missing.append("time_period")

    return ExtractedCaseData(
        detected_language=_detect_language(text, case_input.language),
        normalized_description=text,
        mentioned_authorities=mentioned,
        extracted_questions=questions,
        reference_numbers=refs,
        time_period=time_period,
        location_hint=case_input.applicant_state or case_input.selected_state_or_ut,
        applicant_name=case_input.applicant_name,
        missing_details=missing,
        source="fallback",
    )


def _call_gemini(prompt: str, api_key: str, model_name: str) -> str:
    """Call Google Gemini using the official google-genai SDK."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=EXTRACTION_SYSTEM_PROMPT,
            response_mime_type="application/json",
            temperature=0.0,
        ),
    )
    return response.text or ""


def extract_case_info(
    case_input: CaseInput,
    gemini_client: Any | None = None,
    mock_response: dict[str, Any] | str | None = None,
) -> ExtractedCaseData:
    """
    Extract structured RTI data using Gemini.

    - Pass `mock_response` (dict or JSON string) for tests/offline simulation.
    - Pass `gemini_client` with `.models.generate_content(...)` to inject a fake client.
    - If `GEMINI_API_KEY` is missing or the API call fails, falls back safely without inventing facts.
    """
    if mock_response is not None:
        raw = json.dumps(mock_response) if isinstance(mock_response, dict) else mock_response
        return _merge_explicit_inputs(
            _parse_gemini_json(raw, case_input.description, source="mock"),
            case_input,
        )

    user_payload = {
        "description": case_input.description,
        "language_hint": case_input.language,
        "department_hint": case_input.department_hint,
        "applicant_name": case_input.applicant_name,
        "applicant_state": case_input.applicant_state,
        "questions": case_input.questions,
        "reference_numbers": case_input.reference_numbers,
    }
    prompt = f"Extract structured RTI case facts from this JSON input:\n{json.dumps(user_payload, ensure_ascii=False)}"

    if gemini_client is not None:
        try:
            response = gemini_client.models.generate_content(
                model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
                contents=prompt,
            )
            extracted = _parse_gemini_json(response.text or "", case_input.description, source="gemini")
            return _merge_explicit_inputs(extracted, case_input)
        except Exception:
            return _fallback_extract(case_input)

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        return _fallback_extract(case_input)

    try:
        model_name = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        raw_text = _call_gemini(prompt, api_key=api_key, model_name=model_name)
        extracted = _parse_gemini_json(raw_text, case_input.description, source="gemini")
        return _merge_explicit_inputs(extracted, case_input)
    except Exception:
        return _fallback_extract(case_input)


def _merge_explicit_inputs(extracted: ExtractedCaseData, case_input: CaseInput) -> ExtractedCaseData:
    """Ensure explicit user-supplied fields are never dropped after AI extraction."""
    refs = list(dict.fromkeys([*case_input.reference_numbers, *extracted.reference_numbers]))
    questions = list(dict.fromkeys([*(q.strip() for q in case_input.questions if q.strip()), *extracted.extracted_questions]))
    authorities = list(extracted.mentioned_authorities)
    if case_input.department_hint and case_input.department_hint.strip() not in authorities:
        authorities.append(case_input.department_hint.strip())

    return extracted.model_copy(
        update={
            "reference_numbers": [r for r in refs if r],
            "extracted_questions": [q for q in questions if q],
            "mentioned_authorities": authorities,
            "applicant_name": case_input.applicant_name or extracted.applicant_name,
            "location_hint": extracted.location_hint or case_input.applicant_state or case_input.selected_state_or_ut,
        }
    )
