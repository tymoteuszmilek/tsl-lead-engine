import argparse
import asyncio
import re
from google.genai import types
from google.genai.errors import APIError
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, ValidationError

from ai.client import get_genai_client, parse_structured_response
from ai.cost_tracker import cost_tracker
from ai.prompts import CARBON_SYSTEM_INSTRUCTION, build_carbon_user_prompt
from ai.scoring import get_active_script_config, recalculate_all_scores
from db.connection import get_conn


class IcpWeightsPatch(BaseModel):
    unknown_baseline: float
    dispatcher_target: int = Field(ge=1)
    dispatcher_log_weight: float = Field(ge=0)
    employees_target: int = Field(ge=1)
    employees_log_weight: float = Field(ge=0)
    llm_intent_weight: float = Field(ge=0, le=0.5)
    hiring_dispatcher: float
    hiring_other: float
    hiring_driver_only: float
    no_signal: float
    dispatcher_openings_extra_weight: float = Field(ge=0)
    dispatcher_openings_extra_target: int = Field(ge=1)
    min_employees_soft: int = Field(ge=1)
    micro_if_dispatchers_lt: int = Field(ge=0)
    micro_penalty: float = Field(le=0)
    enterprise_threshold_employees: int = Field(ge=50)
    enterprise_penalty: float = Field(le=0)


class CarbonAnalysisResult(BaseModel):
    executive_summary_pl: str = Field(
        description="3–5 crisp Polish bullet points summarizing conversion patterns across transcripts, voice_summary, and ICP."
    )
    drawio_changes_pl: list[str] = Field(
        default_factory=list,
        description="Concrete Polish suggestions of which Draw.io script block to tweak (empty list if performing well).",
    )
    new_hook_guidelines: str = Field(
        description="Updated hook_guidelines for Step 2, written strictly in Polish."
    )
    proposed_weights: IcpWeightsPatch
    change_reason_pl: str = Field(
        description="1 short Polish sentence summarizing why this version is proposed."
    )


def _weights_to_patch_dict(w: dict) -> dict:
    hw = w.get("hiring_weights", {})
    return {
        "unknown_baseline": float(w.get("unknown_baseline", 50.0)),
        "dispatcher_target": int(w.get("dispatcher_target", 12)),
        "dispatcher_log_weight": float(w.get("dispatcher_log_weight", 35.0)),
        "employees_target": int(w.get("employees_target", 80)),
        "employees_log_weight": float(w.get("employees_log_weight", 20.0)),
        "llm_intent_weight": float(w.get("llm_intent_weight", 0.10)),
        "hiring_dispatcher": float(hw.get("HIRING_DISPATCHER", 24.0)),
        "hiring_other": float(hw.get("HIRING_OTHER", 10.0)),
        "hiring_driver_only": float(hw.get("HIRING_DRIVER_ONLY", -15.0)),
        "no_signal": float(hw.get("NO_SIGNAL", 0.0)),
        "dispatcher_openings_extra_weight": float(w.get("dispatcher_openings_extra_weight", 11.0)),
        "dispatcher_openings_extra_target": int(w.get("dispatcher_openings_extra_target", 3)),
        "min_employees_soft": int(w.get("min_employees_soft", 15)),
        "micro_if_dispatchers_lt": int(w.get("micro_if_dispatchers_lt", 3)),
        "micro_penalty": float(w.get("micro_penalty", -25.0)),
        "enterprise_threshold_employees": int(w.get("enterprise_threshold_employees", 500)),
        "enterprise_penalty": float(w.get("enterprise_penalty", -20.0)),
    }


def _patch_to_weights_json(patch: IcpWeightsPatch, hook_guidelines: str) -> dict:
    return {
        "unknown_baseline": patch.unknown_baseline,
        "dispatcher_target": patch.dispatcher_target,
        "dispatcher_log_weight": patch.dispatcher_log_weight,
        "employees_target": patch.employees_target,
        "employees_log_weight": patch.employees_log_weight,
        "llm_intent_weight": patch.llm_intent_weight,
        "hiring_weights": {
            "HIRING_DISPATCHER": patch.hiring_dispatcher,
            "HIRING_OTHER": patch.hiring_other,
            "HIRING_DRIVER_ONLY": patch.hiring_driver_only,
            "NO_SIGNAL": patch.no_signal,
        },
        "dispatcher_openings_extra_weight": patch.dispatcher_openings_extra_weight,
        "dispatcher_openings_extra_target": patch.dispatcher_openings_extra_target,
        "min_employees_soft": patch.min_employees_soft,
        "micro_if_dispatchers_lt": patch.micro_if_dispatchers_lt,
        "micro_penalty": patch.micro_penalty,
        "enterprise_threshold_employees": patch.enterprise_threshold_employees,
        "enterprise_penalty": patch.enterprise_penalty,
        "hook_guidelines": hook_guidelines,
    }


def _load_carbon_inputs() -> dict:
    script_body, active_weights = get_active_script_config()

    with get_conn() as conn:
        calls = conn.execute(
            """
            SELECT cl.id, cl.outcome, cl.contact_persona,
                   cl.anonymized_transcript AS transcript,
                   cl.voice_summary, cl.ai_feedback,
                   c.category_id, c.estimated_employees, c.estimated_dispatchers,
                   c.transport_type, c.hiring_signal, c.dispatcher_openings_count,
                   c.total_score, c.crm_status
            FROM call_logs cl
            JOIN companies c ON c.id = cl.company_id
            WHERE cl.analyzed_in_version_id IS NULL
              AND cl.outcome <> 'NO_ANSWER'
            ORDER BY cl.called_at ASC
            """
        ).fetchall()

        history = conn.execute(
            """
            SELECT version_tag, change_reason, is_active, created_at
            FROM script_versions
            ORDER BY id DESC
            LIMIT 5
            """
        ).fetchall()

        version_stats = conn.execute(
            """
            SELECT COALESCE(sv.version_tag, 'brak') AS version_tag,
                   COUNT(*) AS calls,
                   COUNT(*) FILTER (WHERE cl.outcome = 'OPEN_DEAL') AS open_deal,
                   COUNT(*) FILTER (WHERE cl.outcome = 'CALLBACK') AS callback,
                   COUNT(*) FILTER (WHERE cl.outcome = 'GATEKEEPER') AS gatekeeper,
                   COUNT(*) FILTER (WHERE cl.outcome = 'BAD_TIMING') AS bad_timing,
                   COUNT(*) FILTER (WHERE cl.outcome = 'REJECTED') AS rejected
            FROM call_logs cl
            LEFT JOIN script_versions sv ON sv.id = cl.script_version_id
            WHERE cl.outcome <> 'NO_ANSWER'
            GROUP BY sv.version_tag, sv.id
            ORDER BY sv.id DESC NULLS LAST
            LIMIT 6
            """
        ).fetchall()

        persona_stats = conn.execute(
            """
            SELECT cl.contact_persona,
                   COUNT(*) AS calls,
                   COUNT(*) FILTER (WHERE cl.outcome = 'OPEN_DEAL') AS open_deal,
                   COUNT(*) FILTER (WHERE cl.outcome = 'CALLBACK') AS callback,
                   COUNT(*) FILTER (WHERE cl.outcome = 'REJECTED') AS rejected
            FROM call_logs cl
            WHERE cl.outcome <> 'NO_ANSWER'
            GROUP BY cl.contact_persona
            ORDER BY calls DESC
            """
        ).fetchall()

    if not calls:
        raise ValueError("Brak nowych odebranych rozmów w call_logs do analizy przez Carbona.")

    return {
        "script_body": script_body,
        "active_weights": active_weights,
        "calls": calls,
        "history": history,
        "version_stats": version_stats,
        "persona_stats": persona_stats,
    }


async def generate_carbon_proposal_async() -> dict:
    data = await asyncio.to_thread(_load_carbon_inputs)
    script_body = data["script_body"]
    active_weights = data["active_weights"]
    calls = data["calls"]
    history = data["history"]
    version_stats = data["version_stats"]
    persona_stats = data["persona_stats"]

    history_str = "\n".join(
        f"- {h['version_tag']} (active={h['is_active']}): {h['change_reason']}" for h in history
    )
    stats_payload = {
        "by_script_version": [dict(r) for r in version_stats],
        "by_persona": [dict(r) for r in persona_stats],
    }
    calls_payload = [dict(r) for r in calls]
    current_patch = _weights_to_patch_dict(active_weights)
    current_guidelines = active_weights.get("hook_guidelines", "")

    print(f"[CARBON] Analizuję {len(calls_payload)} rozmów | skrypt ({len(script_body)} zn.)")
    prompt = build_carbon_user_prompt(
        history_str=history_str,
        stats_payload=stats_payload,
        script_body=script_body,
        current_guidelines=current_guidelines,
        current_patch=current_patch,
        calls_payload=calls_payload,
    )

    client = get_genai_client()
    attempts = [
        ("gemini-4-carbon", types.ThinkingLevel.MEDIUM, 80.0),
        ("gemini-4-hydrogen", types.ThinkingLevel.MEDIUM, 60.0),
        ("gemini-4-hydrogen", types.ThinkingLevel.LOW, 45.0),
    ]

    parsed: CarbonAnalysisResult | None = None
    model_used = "gemini-4-carbon"
    last_err: Exception | None = None

    for idx, (model_name, level, req_timeout) in enumerate(attempts):
        try:
            print(f"[CARBON] Próba {idx + 1}/{len(attempts)}: {model_name} (thinking={level.name}, timeout={req_timeout}s)...")
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=CARBON_SYSTEM_INSTRUCTION,
                        thinking_config=types.ThinkingConfig(thinking_level=level),
                        response_mime_type="application/json",
                        response_schema=CarbonAnalysisResult,
                    ),
                ),
                timeout=req_timeout,
            )
            model_used = model_name
            await asyncio.to_thread(cost_tracker.track_sync, "carbon", model_used, response)
            parsed = parse_structured_response(response, CarbonAnalysisResult)
            print(f"[CARBON] Sukces przez {model_used}!")
            break
        except (TimeoutError, ValidationError, APIError) as e:
            last_err = e
            print(f"[CARBON_WARN] {model_name} nie odpowiedział ({type(e).__name__}: {e})")
            is_retryable = isinstance(e, (TimeoutError, ValidationError)) or getattr(e, "code", None) in {
                403, 404, 429, 500, 502, 503, 504
            }
            if not is_retryable or idx + 1 >= len(attempts):
                raise
            await asyncio.sleep(1.0)

    if parsed is None:
        raise last_err or RuntimeError("Nie udało się wygenerować analizy Carbona.")

    return {
        "model_used": model_used,
        "calls_count": len(calls_payload),
        "call_ids": [r["id"] for r in calls],
        "old_weights": current_patch,
        "proposal": parsed.model_dump(),
    }


def generate_carbon_proposal() -> dict:
    return asyncio.run(generate_carbon_proposal_async())


def apply_carbon_proposal(proposal_payload: dict) -> dict:
    p = CarbonAnalysisResult.model_validate(proposal_payload["proposal"])
    call_ids: list[int] = proposal_payload["call_ids"]
    current_script, current_weights = get_active_script_config()
    new_weights = _patch_to_weights_json(p.proposed_weights, p.new_hook_guidelines)
    if "_drawio_hash" in current_weights:
        new_weights["_drawio_hash"] = current_weights["_drawio_hash"]
    script_to_store = current_script or ""

    with get_conn() as conn:
        tags = conn.execute("SELECT version_tag FROM script_versions").fetchall()
        max_minor = 0
        for row in tags:
            m = re.match(r"v1\.(\d+)$", row["version_tag"] or "")
            if m:
                max_minor = max(max_minor, int(m.group(1)))
        next_tag = f"v1.{max_minor + 1}"

        conn.execute("UPDATE script_versions SET is_active = FALSE WHERE is_active = TRUE")
        new_row = conn.execute(
            """
            INSERT INTO script_versions (version_tag, script_body, icp_weights_json, change_reason, is_active)
            VALUES (%s, %s, %s, %s, TRUE)
            RETURNING id
            """,
            (next_tag, script_to_store, Jsonb(new_weights), p.change_reason_pl),
        ).fetchone()
        new_ver_id = new_row["id"]

        if call_ids:
            conn.execute(
                "UPDATE call_logs SET analyzed_in_version_id = %s WHERE id = ANY(%s)",
                (new_ver_id, call_ids),
            )

    recalculated = recalculate_all_scores()
    return {"new_version": next_tag, "recalculated_companies": recalculated}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Zastosuj od razu bez pytania")
    args = parser.parse_args()

    bundle = generate_carbon_proposal()
    prop = bundle["proposal"]
    print(f"\n=== ANALIZA ({bundle['model_used']}, na bazie {bundle['calls_count']} rozmów) ===")
    print(prop["executive_summary_pl"])
    print("\n--- SUGEROWANE ZMIANY W DRAW.IO ---")
    for ch in prop["drawio_changes_pl"]:
        print(f"  * {ch}")
    print("\n--- ZMIANY WAG (stare -> nowe) ---")
    for k, old_v in bundle["old_weights"].items():
        new_v = prop["proposed_weights"][k]
        if old_v != new_v:
            print(f"  {k}: {old_v} -> {new_v}")

    if args.apply or input("\nZatwierdzić nową wersję i przeliczyć kolejkę? [t/N]: ").strip().lower() in ("t", "tak", "y"):
        res = apply_carbon_proposal(bundle)
        print(f"Zapisano {res['new_version']} i przeliczono {res['recalculated_companies']} firm w PostgreSQL.")