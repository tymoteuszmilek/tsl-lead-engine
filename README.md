# TSL Lead Engine — AI Enrichment, Scoring & Voice CRM

End-to-end B2B lead generation, OSINT enrichment, and outbound voice CRM pipeline built for Polish road transport and freight forwarding (TSL) operations.  
Combines multi-stage Gemini workflows, deterministic logarithmic ICP scoring, browser audio capture with dynamic gain control (AGC), custom FastAPI CRM, and a closed-loop feedback system that evolves call scripts over time.

## UI Preview (Synthetic Demo Data)

![Dialer & AI Call Prep](docs/dialer-preview.png)
*Dialer workspace (`Baltic Cargo Demo Sp. z o.o.` synthetic dataset) displaying deterministic ICP scoring, verified prioritized contacts (`P1`/`P2`), structured Polish pre-qualification hooks, and browser WAV recording controls.*

![Qualified Companies & Follow-up Tasks](docs/crm-preview.png)
*Pipeline overview & follow-up task board backed by PostgreSQL, live daily/monthly API cost tracking, and active script version control.*

## Architecture & Engineering Highlights

1. **Multi-Stage Cost-Controlled AI Pipeline (`ai/pipeline.py`, `ai/prompts.py`, `ai/cost_tracker.py`)**
   - **Rule Pre-Filter (`scrapers/apify_maps.py`):** Ingests Google Maps business records via Apify, deduplicates domains, and filters out non-website entries and parcel courier networks before invoking LLMs.
   - **Stage 1a Screening (`gemini-3.5-flash-lite`):** High-concurrency (`asyncio.Semaphore`) screening against B2B cargo ICP rules.
   - **Stage 2 OSINT Enrichment (`gemini-4-hydrogen` + `GoogleSearch` + `UrlContext`):** Extracts verified phone numbers (strict provenance rule — no unverified digits), counts active dispatcher job postings (60-day window), and generates role-specific spoken Polish bridges.
   - **Rate Limiting & Cost Guardrails:** Custom `AsyncTokenBucket` limiters per model/tool tier, exponential backoff, per-call token/search/audio persistence in PostgreSQL (`usage_logs`), and hard session/daily budget caps (`BudgetExceededError`).
2. **Prompt Engineering (`ai/prompts.py`)**
   - Strictly separated `system_instruction` (`<role>`, `<instructions>`, `<constraints>`) and `<context>`/`<task>` user prompts paired with Pydantic v2 `response_schema` Structured Outputs.
3. **Deterministic Scoring vs. LLM Signals (`ai/scoring.py`)**
   - Combines logarithmic scaling for dispatchers/headcount, hiring signals, micro/enterprise penalties, and bounded LLM intent weighting into a reproducible `0–100` `total_score`.
4. **Audio Pipeline & Custom AGC (`calls/transcribe.py`)**
   - Browser records `16 kHz` mono WAV directly to `recordings/` before processing to prevent data loss.
   - Frame-based Automatic Gain Control (`_enhance_wav_dynamics`) boosts quiet speakerphone audio while skipping digital silence (`raw_peak < 40`) before calling `gemini-3.5-transcribe` (with `gemini-4-hydrogen` fallback).
5. **Closed-Loop Script Evolution (`calls/feedback.py`, `ai/drawio_parser.py`)**
   - Parses editable `.drawio` call-flow diagrams (synced via SHA-256 hash) and feeds call transcripts + caller notes + per-version conversion metrics to `gemini-4-carbon` to propose new ICP weights and prompt guidelines (`v1.x`).

## Quick Start (Safe Demo Mode)

> `scripts/seed_demo.py` includes a remote-host safeguard to prevent accidental writes to production databases. Use a local PostgreSQL instance (or an isolated demo database with `--allow-remote`).

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 1. Start a temporary PostgreSQL instance (example via Docker)
docker run --name tsl-demo-pg -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=tsl_lead_engine -p 5433:5432 -d postgres:16

# 2. Initialize schema and seed synthetic TSL demo data
export DATABASE_URL="postgresql://postgres:postgres@127.0.0.1:5433/tsl_lead_engine"
python -m scripts.seed_demo

# 3. Launch the web cockpit
uvicorn web.app:app --reload
```

Open `http://127.0.0.1:8000` to inspect the Dialer, Companies & Tasks board, Call History, Demo Draw.io diagram (`web/call_script.example.drawio`), and Live Costs dashboard.

## Running Tests (Offline — no DB or API keys required)

```bash
pytest -v
```

## Full Mode Configuration

1. Copy `.env.example` to `.env` (or `secrets/.env`) and set `DATABASE_URL`, `APIFY_API_TOKEN`, `CALLER_NAME`, `COMPANY_NAME`, and either `GEMINI_API_KEY` or `USE_VERTEXAI=true` with GCP credentials.
2. Initialize database tables: `python -m db.connection`.
3. Run pipeline steps manually via CLI (`python -m ai.pipeline --step all --limit 20`) or trigger queue refills directly from the UI (`⚡ +30`).

## Tech Stack
- **Backend & UI:** Python 3.12+, FastAPI, Jinja2, Tailwind CSS, Pydantic v2, asyncio
- **Database:** PostgreSQL (`psycopg` v3 with custom LIFO connection pool)
- **AI & Audio:** Google GenAI SDK (`gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-4-carbon`, `gemini-3.5-transcribe`), Google Search & UrlContext grounding, custom WAV AGC
- **Scraping & Testing:** Apify (`apify-client`), `pytest`, `httpx`