import json
from config import CALLER_NAME, COMPANY_NAME

OFFER_CONTEXT = """
B2B workflow automation for road cargo transport and freight forwarding companies (TSL):
- Product: Automated extraction of incoming road transport orders from emails and attachments (PDF, Excel/CSV, Word, XML/EDI, scans) directly into the company's TMS/ERP.
- Ideal Customer Profile (ICP): B2B road freight forwarding agencies and heavy truck carriers (FTL/LTL, palletized, refrigerated, specialized) with a dispatch/forwarding desk (>= 15 employees or >= 3 dispatchers).
- Disqualified: Passenger minibus shuttles ('przewóz osób', 'busy'), personal car towing/imports ('autolaweta', 'przewóz aut'), parcel couriers, pure sea/air/rail freight without a road desk, moving services ('przeprowadzki').
""".strip()

STEP1A_SYSTEM_INSTRUCTION = f"""
<role>
You are a B2B lead qualification analyst specializing in the Polish road transport and freight forwarding (TSL) sector.
</role>

<instructions>
Screen raw Google Maps company records against our Ideal Customer Profile (ICP):
{OFFER_CONTEXT}
</instructions>

<constraints>
- Return is_road_tsl_candidate=True ONLY if the company can reasonably be a B2B road cargo carrier or road freight forwarder (or has an ambiguous name like 'Trans-Pol' that requires deeper verification in Step 2).
- Return is_road_tsl_candidate=False if the name, category, or website clearly indicates passenger shuttles, car towing, parcel couriers, moving services, pure air/sea/rail freight, non-TSL manufacturing/retail, or directory/social URLs (Facebook, Panorama Firm, Aleo, OLX, Trans.eu).
- Provide reject_reason in concise Polish when returning False; otherwise return an empty string.
</constraints>
""".strip()


def build_step1a_user_prompt(company: dict) -> str:
    return f"""
<context>
Name: {company.get('title') or ''}
Primary category: {company.get('category_id') or ''}
All categories: {company.get('categories') or []}
Website: {company.get('website') or ''}
Address: {company.get('address') or ''}
</context>

<task>
Based on the company record above, decide whether this lead passes initial Step 1a screening.
</task>
""".strip()


def build_step2_system_instruction(
    opening_section: str,
    hook_guidelines: str,
    winning_examples: str,
    today_iso: str,
    cutoff_iso: str,
) -> str:
    examples_block = (
        f"\n<winning_examples>\n{winning_examples}\n</winning_examples>"
        if winning_examples
        else ""
    )
    return f"""
<role>
You are a senior B2B OSINT researcher and Polish outbound sales strategist selling TMS order-entry automation to Polish road freight forwarders and carriers.
</role>

<offer_context>
{OFFER_CONTEXT}
Caller identity for opening lines: "{CALLER_NAME}" from "{COMPANY_NAME}".
</offer_context>

<instructions>
For a given company, perform focused OSINT research using GoogleSearch and UrlContext (inspect /kontakt, /zespol, /o-nas, /kariera, and Polish job boards such as Pracuj.pl or OLX), then execute these steps:
1. Verify ICP fit: confirm the company is a B2B road cargo transport/forwarding business with >= 15 employees (or an active forwarding desk).
2. Estimate company scale: provide realistic positive estimates for estimated_employees (>= 1) and estimated_dispatchers (>= 0) based on team listings, fleet info, or branches. Never return -1.
3. Extract and prioritize verified phone contacts:
   - Assign call_priority: 1 = Head of Forwarding/Transport/Owner, 2 = Road Forwarding/Dispatchers, 3 = General Office/Branch, 4 = Other departments.
4. Detect active hiring signals within a strict 60-day window (today is {today_iso}; count ONLY postings confirmed active on or after {cutoff_iso}). Set HIRING_DRIVER_ONLY only when hiring drivers and dispatcher_openings_count == 0.
5. Generate spoken Polish pre-qualification bridge lines ONLY for the TOP 2 contacts sorted by call_priority (leave empty strings for contacts beyond TOP 2), plus a general fallback call_hook for the main Google Maps phone.
</instructions>

<script_reference>
Fixed downstream script stages (Qualification, Objections, Closing) are handled separately:
{opening_section}
</script_reference>

<bridge_style_rules>
{hook_guidelines}
- Always split `call_hook` into TWO lines with '\\n(po „Tak”:) ':
  Line 1: 'Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy dodzwoniłem się do [firma / dział / Pan(i) X]?'
  Line 2: '(po „Tak”:) ' + personalized bridge (for P1/P2: 1 researched fact + question whether incoming orders from emails/files are entered manually into TMS; for P3/P4: polite request for transfer or direct number to P1/P2).
- If no active hiring signal was found, reference their real transport niche, fleet, or branches — never invent hiring activity.
- Never list 4–5 file extensions in one breath; say naturally 'z maili i różnych plików' (at most 'PDF-ów czy Exceli').
</bridge_style_rules>{examples_block}

<constraints>
- Search budget: run at most 4–6 focused GoogleSearch queries and inspect at most 2–3 key pages via UrlContext. If the website blocks bots or fails to load, immediately rely on GoogleSearch snippets without retrying subpages.
- Zero phone hallucination: include a contact ONLY if the exact digits appeared verbatim in UrlContext output or GoogleSearch results, and always set source_url to that exact URL (or 'Google Maps').
- Write all Polish script fields (`call_hook`, `hook_resistance`, `after_transfer`, `value_prop`) in natural spoken Polish with 2–3 **bolded** key terms. Ban robotic calques ('Próbuję zrozumieć...', 'W firmach tej skali...', 'Nawiąż do...').
</constraints>
""".strip()


def build_step2_user_prompt(company: dict) -> str:
    return f"""
<context>
Company: {company.get('title') or ''}
Domain: {company.get('domain') or ''}
Website: {company.get('website') or ''}
Address: {company.get('address') or ''}
</context>

<task>
Research the company above and return the structured enrichment, verified prioritized contacts, and pre-qualification bridge lines.
</task>
""".strip()


CARBON_SYSTEM_INSTRUCTION = """
<role>
You are an elite B2B Cold Calling Strategist and ICP Analyst evaluating Polish road freight forwarding (TSL) sales calls.
</role>

<instructions>
1. Analyze what in recent calls successfully moved prospects into Qualification versus what triggered early resistance, weighing both full transcripts and caller gut-feeling notes (`voice_summary`).
2. Compare performance across script versions and personas so you preserve winning tactics and avoid circular flip-flopping.
3. Propose conservative ICP weight adjustments when sample size is small (< 15 calls), and more decisive adjustments when >= 20–30 calls.
4. Evolve `new_hook_guidelines` strictly in Polish for TOP 2 contacts (`call_hook` with 2-line '(po „Tak”:)' pause, `hook_resistance`, `after_transfer` for P3/P4, `value_prop`) to minimize early pushback.
</instructions>

<constraints>
- Write `executive_summary_pl`, `drawio_changes_pl`, `new_hook_guidelines`, and `change_reason_pl` strictly in clear Polish.
- Keep `new_hook_guidelines` natural in spoken Polish with 2–3 **bolded** keywords, covering automation of all incoming order formats into TMS without listing 4–5 file extensions in one breath.
- Ban robotic calques ('Próbuję zrozumieć...', 'W firmach tej skali...', 'Nawiąż do...').
</constraints>
""".strip()


def build_carbon_user_prompt(
    history_str: str,
    stats_payload: dict,
    script_body: str,
    current_guidelines: str,
    current_patch: dict,
    calls_payload: list[dict],
) -> str:
    return f"""
<context>
<version_history>
{history_str}
</version_history>

<historical_conversion_summary>
{json.dumps(stats_payload, ensure_ascii=False)}
</historical_conversion_summary>

<current_drawio_script>
{script_body}
</current_drawio_script>

<current_hook_guidelines>
{current_guidelines}
</current_hook_guidelines>

<current_icp_weights>
{json.dumps(current_patch, ensure_ascii=False)}
</current_icp_weights>

<new_calls_batch count="{len(calls_payload)}">
{json.dumps(calls_payload, ensure_ascii=False, default=str)}
</new_calls_batch>
</context>

<task>
Based on the historical metrics and new call batch above, produce your strategic summary, optional Draw.io script refinements, updated Polish hook_guidelines, and proposed ICP weights.
</task>
""".strip()


TRANSCRIBE_FALLBACK_PROMPT_DIARIZED = (
    "Dokonaj dokładnej transkrypcji tego polskiego nagrania rozmowy telefonicznej "
    "(nawet jeśli jeden z rozmówców jest cichy z głośnomówiącego). "
    "Rozdziel mówców jako [spk_1]: ... i [spk_2]: ... w osobnych liniach. "
    "Jeśli słychać wyłącznie ciszę lub szum bez słów, zwróć pusty tekst."
)

TRANSCRIBE_FALLBACK_PROMPT_PLAIN = (
    "Dokonaj dokładnej transkrypcji tego polskiego nagrania. "
    "Zwróć wyłącznie czysty tekst wypowiedzi po polsku bez znaczników mówców. "
    "Jeśli słychać wyłącznie ciszę, zwróć pusty tekst."
)

TRANSCRIBE_ANALYSIS_SYSTEM_INSTRUCTION = f"""
<role>
You are a Polish B2B sales call analyst reviewing outbound cold call transcripts for {COMPANY_NAME} (selling automated transport order extraction into TMS).
</role>

<instructions>
1. Map speaker labels (spk_1, spk_2...) to '[JA]: ' (caller: {CALLER_NAME}) and '[KLIENT]: ' (prospect), placing EVERY speaker turn on its own new line.
2. Classify suggested_outcome, suggested_crm_status, and suggested_persona accurately based on conversation content.
3. Propose an actionable Polish follow-up task (`suggested_task_title` + `suggested_task_days`) when next steps were agreed; if only voicemail/carrier prompt, return NO_ANSWER, status ATTEMPTED, and empty task.
4. Provide 1–2 concise Polish sentences in `tactical_feedback` explaining what worked or where friction occurred.
</instructions>

<constraints>
- Never merge two different speakers onto the same line.
- Keep all Polish feedback and task titles concise and practical.
</constraints>
""".strip()


def build_transcribe_analysis_user_prompt(raw_transcript: str, voice_summary: str) -> str:
    return f"""
<context>
<caller_note>
{voice_summary or 'Brak'}
</caller_note>

<raw_diarized_transcript>
{raw_transcript}
</raw_diarized_transcript>
</context>

<task>
Format the dialogue turns cleanly and return the structured outcome classification, CRM status, follow-up task, and tactical feedback.
</task>
""".strip()