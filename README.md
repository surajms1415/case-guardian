# Case Guardian (FileMyRTI.com)

A simple Python + FastAPI backend that takes plain-language (or regional-language) RTI requests, extracts structured facts with Gemini, routes jurisdiction, scores filing readiness (0–100), and generates a grounded RTI application draft.

## Project Structure

```text
case_guardian/
  app/
    main.py
    schemas.py
    database.py
    router.py
    scorer.py
    ai_service.py
    drafting.py
    whatsapp.py
    orchestrator.py
    tracking.py
    scheduler.py
    appeals.py
    rules/
      rti_authorities.json
  tests/
    test_router.py
    test_scorer.py
    test_drafting.py
    test_api.py
    test_whatsapp.py
    test_phase3.py
  streamlit_app.py
  demo_e2e.py
  .env.example
  requirements.txt
  README.md
```

## Setup

```bash
cd case_guardian
python -m pip install -r requirements.txt
copy .env.example .env
```

Set `GEMINI_API_KEY` in `.env` to enable live Gemini extraction. Without an API key, `ai_service.py` safely falls back to deterministic extraction without inventing facts or reference numbers.

## Run Locally

### 1. Run FastAPI Backend

```bash
uvicorn app.main:app --reload
```

Interactive API docs: `http://127.0.0.1:8000/docs`

### 2. Run Streamlit Web Interface (Phase 4)

```bash
streamlit run streamlit_app.py
```

Includes 4 tabs reusing the shared backend modules:
1. **New RTI** — issue description, department, state, file upload, jurisdiction, risk score, missing details, draft.
2. **Track RTI** — case ID, filing date, statutory response deadline, demo reminder check (`outbox.jsonl`).
3. **Check Government Reply** — case ID, uploaded PDF/TXT reply or text, question-wise analysis, First Appeal grounds & draft.
4. **WhatsApp Demo** — mock conversation & file attachments using `orchestrator.handle_whatsapp_message()`.

### 3. Run End-to-End Demo (All 5 Scenarios)

```bash
python demo_e2e.py
```

## Run Tests

```bash
python -m pytest -v
```

## Items Requiring Real Credentials

The full product runs locally in mock/fallback mode without external accounts. Live production integration still requires:

- **Gemini API (`GEMINI_API_KEY`)**: Required for live AI extraction (including regional-language translation), AI-assisted reply classification, and Gemini-authored First Appeal prose. Without it, deterministic fallbacks are used.
- **Meta WhatsApp Cloud API (`WHATSAPP_MOCK_MODE=false`)**:
  - `WHATSAPP_VERIFY_TOKEN` — webhook challenge verification (`GET /webhook`)
  - `WHATSAPP_APP_SECRET` — `X-Hub-Signature-256` HMAC validation (`POST /webhook`)
  - `WHATSAPP_ACCESS_TOKEN` — downloading WhatsApp media and sending outbound text/template messages
  - `WHATSAPP_PHONE_NUMBER_ID` — sending outbound messages via Graph API
  - Public HTTPS webhook URL pointing to `/webhook`
- **Live WhatsApp Reminder Delivery (`CASE_GUARDIAN_REMINDER_MODE=live`)**: Requires the Meta WhatsApp credentials above; otherwise reminders are written safely to `outbox.jsonl`.

## Main Endpoint

`POST /intake-and-score`

Pipeline:
`Input → AI extraction → Jurisdiction routing → Risk scoring → Draft generation → SQLite persistence → JSON response`

### Example Request

```json
{
  "applicant_name": "Asha Rao",
  "applicant_address": "12 MG Road, Bengaluru, Karnataka 560001",
  "applicant_state": "Karnataka",
  "selected_jurisdiction": "Central",
  "description": "My EPFO PF claim submitted in January 2025 under UAN 100987654321 is still pending.",
  "questions": [
    "Please provide the current status of my PF claim submitted in January 2025 as per official records.",
    "Please provide certified copies of any objection memo or file notings recorded on this claim."
  ],
  "reference_numbers": ["100987654321"]
}
```

## WhatsApp Cloud API (Phase 2)

Both Web (`POST /intake-and-score`) and WhatsApp (`POST /webhook`) share `app/orchestrator.py` and reuse the exact same Phase 1 AI extraction, jurisdiction routing, risk scoring, and drafting functions.

### Webhook Endpoints

- `GET /webhook`: Verifies `hub.mode=subscribe` and `hub.verify_token` against `WHATSAPP_VERIFY_TOKEN`, then returns `hub.challenge`.
- `POST /webhook`: Verifies `X-Hub-Signature-256` (HMAC SHA256 using `WHATSAPP_APP_SECRET`), extracts sender ID and `wamid`, deduplicates via SQLite, downloads `image`/`audio`/`document` (PDF) media via Graph API media ID, advances the persisted multi-turn conversation, and sends a reply via `send_text_message()`.
- `GET /whatsapp/messages`: Inspect saved inbound/outbound WhatsApp messages.

### Mock Mode

`WHATSAPP_MOCK_MODE=true` is enabled by default in `.env.example`, so webhook processing, media downloads, multi-turn conversations, and outbound `send_text_message()` / `send_template()` work locally without Meta credentials.

## Tracking, Reminders & First Appeals (Phase 3)

- `POST /track-30d`: Accepts `case_id` and `filing_date` (`YYYY-MM-DD`), computes statutory response deadlines under the RTI Act, 2005 (30 days standard Section 7(1), 48 hours life/liberty proviso, 35 days with Section 6(3) transfer, 40 days third-party Section 11(3)), saves tracking columns (`case_id`, `user_id`, `authority`, `filing_date`, `due_date`, `status`, `channel`), and enables reminders.
- `scheduler.py` (APScheduler): Generates idempotent reminders for:
  - Day-15 status check
  - Statutory response deadline reminder
  - First Appeal eligibility reminder
  In demo mode (`CASE_GUARDIAN_REMINDER_MODE=demo`), reminders are appended to `outbox.jsonl`. Trigger manually via `POST /reminders/run` and inspect with `GET /outbox`.
- `POST /check-reply`: Accepts JSON (`case_id`, `reply_text`, optional `reply_date`) or multipart form upload (`reply_file` PDF/TXT). Classifies each original RTI question as `ANSWERED`, `PARTIALLY_ANSWERED`, `UNANSWERED`, or `DENIED` with evidence and explanation.
- **First Appeal Draft**: Automatically generated when a reply is incomplete, denied, unanswered, or late. Uses Gemini for prose (with safe offline fallback) while validating dates and statutory provisions deterministically. Never submits an appeal automatically (`auto_submitted: false`).
