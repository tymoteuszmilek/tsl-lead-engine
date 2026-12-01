import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from psycopg.types.json import Jsonb

from ai.client import call_gemini_structured_async
from ai.cost_tracker import BudgetExceededError, cost_tracker, get_today_spend_usd
from ai.prompts import (
    STEP1A_SYSTEM_INSTRUCTION,
    build_step1a_user_prompt,
    build_step2_system_instruction,
    build_step2_user_prompt,
)
from ai.schemas import PhoneContact, Step1aResult, Step2IntentResult
from ai.scoring import (
    compute_total_score,
    get_active_script_config,
    get_winning_call_examples,
)
from db.connection import get_conn
from scrapers.apify_maps import run_apify_scrape_doubled


def _merge_contacts(existing: list[dict], new_items: list[PhoneContact]) -> tuple[list[dict], list[str]]:
    by_phone: dict[str, dict] = {}
    for item in existing:
        p = item.get("phone")
        if p:
            by_phone[p] = dict(item)
            by_phone[p].setdefault("call_priority", 3)
            by_phone[p].setdefault("hook_resistance", "")
            by_phone[p].setdefault("after_transfer", "")
            by_phone[p].setdefault("value_prop", "")
    for item in new_items:
        d = item.model_dump()
        p = d["phone"]
        if p not in by_phone:
            by_phone[p] = d
        else:
            if d["contact_name"] and not by_phone[p].get("contact_name"):
                by_phone[p]["contact_name"] = d["contact_name"]
            if d["role"] and by_phone[p].get("role", "") in ("", "Biuro", "Centrala"):
                by_phone[p]["role"] = d["role"]
            if d.get("source_url") and not by_phone[p].get("source_url"):
                by_phone[p]["source_url"] = d["source_url"]
            if d.get("call_hook"):
                by_phone[p]["call_hook"] = d["call_hook"]
            if d.get("hook_resistance"):
                by_phone[p]["hook_resistance"] = d["hook_resistance"]
            if d.get("after_transfer"):
                by_phone[p]["after_transfer"] = d["after_transfer"]
            if d.get("value_prop"):
                by_phone[p]["value_prop"] = d["value_prop"]
            by_phone[p]["call_priority"] = min(by_phone[p].get("call_priority", 4), d["call_priority"])

    merged = sorted(by_phone.values(), key=lambda x: (x.get("call_priority", 4), x.get("contact_name", "") == ""))
    return merged, [c["phone"] for c in merged]


def _db_execute(sql: str, params: tuple) -> None:
    with get_conn() as conn:
        conn.execute(sql, params)


async def run_step_1a(limit: int = 100, concurrency: int = 15) -> dict:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, title, category_id, categories, website, address
            FROM companies
            WHERE pipeline_status = 'RAW'
               OR (pipeline_status IN ('PASSED_1A', 'REJECTED_1A') AND updated_at < NOW() - INTERVAL '360 days')
            ORDER BY (pipeline_status = 'RAW') DESC, id ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()

    if not rows:
        print("Step 1a: no RAW companies.")
        return {"passed": 0, "rejected": 0, "errors": 0}

    print(f"Step 1a (gemini-3.5-flash-lite, concurrency={concurrency}): screening {len(rows)} companies...")
    sem = asyncio.Semaphore(concurrency)
    passed, rejected, errors = 0, 0, 0

    async def process_one(c: dict) -> None:
        nonlocal passed, rejected, errors
        prompt = build_step1a_user_prompt(c)
        async with sem:
            try:
                res, _ = await call_gemini_structured_async(
                    prompt=prompt,
                    schema_model=Step1aResult,
                    step_name="step_1a",
                    model="gemini-3.5-flash-lite",
                    thinking_level="LOW",
                    system_instruction=STEP1A_SYSTEM_INSTRUCTION,
                    timeout_seconds=35.0,
                    company_id=c["id"],
                )
            except BudgetExceededError:
                raise
            except Exception as e:
                errors += 1
                print(f"  [ERROR_1A] {c['title']}: {type(e).__name__}: {e!r}")
                return

        new_status = "PASSED_1A" if res.is_road_tsl_candidate else "REJECTED_1A"
        if res.is_road_tsl_candidate:
            passed += 1
        else:
            rejected += 1

        await asyncio.to_thread(
            _db_execute,
            "UPDATE companies SET pipeline_status = %s, reject_reason = %s, updated_at = NOW() WHERE id = %s",
            (new_status, res.reject_reason or None, c["id"]),
        )
        print(f"  [{new_status}] {c['title']} ({res.reject_reason or 'OK'})")

    results = await asyncio.gather(*(process_one(c) for c in rows), return_exceptions=True)
    for r in results:
        if isinstance(r, BudgetExceededError):
            raise r
    print(f"Step 1a done: passed={passed}, rejected={rejected}, errors={errors}.")
    return {"passed": passed, "rejected": rejected, "errors": errors}


async def run_step_2(limit: int = 5, concurrency: int = 8) -> dict:
    script_body, weights = get_active_script_config()
    hook_guidelines = weights.get("hook_guidelines", "")
    opening_section = script_body[:2200]
    winning_examples = get_winning_call_examples(limit=3)

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, title, website, domain, address, contacts_json
            FROM companies
            WHERE pipeline_status = 'PASSED_1A'
               OR (
                   pipeline_status = 'ENRICHED_2'
                   AND crm_status IN ('NEW', 'ATTEMPTED', 'BAD_TIMING')
                   AND intent_expires_at < NOW()
               )
            ORDER BY (pipeline_status = 'PASSED_1A') DESC, id ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()

    if not rows:
        print("Step 2: no PASSED_1A or expired (>60d) companies.")
        return {"enriched": 0, "rejected": 0, "errors": 0}

    print(
        f"Step 2 (gemini-4-hydrogen + GoogleSearch + UrlContext, TTL=60d, concurrency={concurrency}): "
        f"enriching TOP {len(rows)}..."
    )
    sem = asyncio.Semaphore(concurrency)
    enriched, rejected, errors = 0, 0, 0

    today_iso = datetime.now(timezone.utc).date().isoformat()
    cutoff_iso = (datetime.now(timezone.utc).date() - timedelta(days=60)).isoformat()
    system_instruction = build_step2_system_instruction(
        opening_section=opening_section,
        hook_guidelines=hook_guidelines,
        winning_examples=winning_examples,
        today_iso=today_iso,
        cutoff_iso=cutoff_iso,
    )

    async def process_one(c: dict) -> None:
        nonlocal enriched, rejected, errors
        prompt = build_step2_user_prompt(c)
        async with sem:
            try:
                res, sources = await call_gemini_structured_async(
                    prompt=prompt,
                    schema_model=Step2IntentResult,
                    step_name="step_2",
                    model="gemini-4-hydrogen",
                    thinking_level="MEDIUM",
                    system_instruction=system_instruction,
                    use_url_context=True,
                    use_google_search=True,
                    timeout_seconds=120.0,
                    company_id=c["id"],
                )
            except BudgetExceededError:
                raise
            except Exception as e:
                errors += 1
                print(f"  [ERROR_2] {c['title']}: {type(e).__name__}: {e!r}")
                return

        merged_contacts, merged_phones = _merge_contacts(c["contacts_json"] or [], res.contacts_found)

        if not res.is_road_tsl:
            rejected += 1
            await asyncio.to_thread(
                _db_execute,
                """
                UPDATE companies
                SET pipeline_status = 'REJECTED_2',
                    is_road_tsl = FALSE,
                    reject_reason = %s,
                    estimated_employees = %s,
                    estimated_dispatchers = %s,
                    phones_website = %s,
                    contacts_json = %s,
                    intent_sources = %s,
                    intent_checked_at = NOW(),
                    intent_expires_at = NOW() + INTERVAL '60 days',
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    res.reject_reason or "Odrzucono w Kroku 2",
                    res.estimated_employees,
                    res.estimated_dispatchers,
                    merged_phones,
                    Jsonb(merged_contacts),
                    sources,
                    c["id"],
                ),
            )
            print(f"  [REJECTED_2] {c['title']} ({res.reject_reason})")
            return

        enriched += 1
        total_score = compute_total_score(
            employees=res.estimated_employees,
            dispatchers=res.estimated_dispatchers,
            hiring_signal=res.hiring_signal,
            dispatcher_openings_count=res.dispatcher_openings_count,
            llm_intent_score=res.intent_score,
            w=weights,
        )
        ai_notes = (
            f"Skala: {res.scale_reasoning}\n"
            f"Rekrutacja ({res.hiring_signal}, oferty_sped={res.dispatcher_openings_count}): {res.hiring_details}\n"
            f"Notatki: {res.summary_notes}"
        )

        await asyncio.to_thread(
            _db_execute,
            """
            UPDATE companies
            SET pipeline_status = 'ENRICHED_2',
                is_road_tsl = TRUE,
                estimated_employees = %s,
                estimated_dispatchers = %s,
                transport_type = %s,
                phones_website = %s,
                contacts_json = %s,
                hiring_signal = %s,
                dispatcher_openings_count = %s,
                intent_score = %s,
                total_score = %s,
                call_hook = %s,
                ai_notes = %s,
                intent_sources = %s,
                intent_checked_at = NOW(),
                intent_expires_at = NOW() + INTERVAL '60 days',
                updated_at = NOW()
            WHERE id = %s
            """,
            (
                res.estimated_employees,
                res.estimated_dispatchers,
                res.transport_type,
                merged_phones,
                Jsonb(merged_contacts),
                res.hiring_signal,
                res.dispatcher_openings_count,
                res.intent_score,
                total_score,
                res.call_hook,
                ai_notes,
                sources,
                c["id"],
            ),
        )
        top_contact = merged_contacts[0] if merged_contacts else None
        print(
            f"  [ENRICHED_2] {c['title']} | total={total_score} | emp={res.estimated_employees} "
            f"| disp={res.estimated_dispatchers} | hiring={res.hiring_signal}({res.dispatcher_openings_count}) "
            f"| sources={len(sources)}\n"
            f"     TOP #1 kontakt: {top_contact}"
        )

    results = await asyncio.gather(*(process_one(c) for c in rows), return_exceptions=True)
    for r in results:
        if isinstance(r, BudgetExceededError):
            raise r
        if isinstance(r, Exception):
            errors += 1
    print(f"Step 2 done: enriched={enriched}, rejected={rejected}, errors={errors}.")
    return {"enriched": enriched, "rejected": rejected, "errors": errors}


async def ensure_and_refill_queue_async(
    batch_size: int = 30,
    allow_apify: bool = True,
    daily_limit_usd: float = 10.0,
) -> dict:
    today_usd = await asyncio.to_thread(get_today_spend_usd)
    if today_usd >= daily_limit_usd:
        raise RuntimeError(
            f"Osiągnięto dzienny bezpiecznik kosztów (${today_usd:.2f} / ${daily_limit_usd:.2f} USD)."
        )

    with get_conn() as conn:
        wh_cnt = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM companies
            WHERE pipeline_status = 'PASSED_1A'
               OR (
                   pipeline_status = 'ENRICHED_2'
                   AND crm_status IN ('NEW', 'ATTEMPTED', 'BAD_TIMING')
                   AND intent_expires_at < NOW()
               )
            """
        ).fetchone()["cnt"]

    apify_info = None
    step1a_info = None

    if wh_cnt < batch_size and allow_apify:
        cost_tracker.reset_session(max_usd=5.0, max_search=350)
        apify_info = await asyncio.to_thread(run_apify_scrape_doubled)
        step1a_info = await run_step_1a(limit=5000)

    cost_tracker.reset_session(max_usd=6.0, max_search=350)
    step2_info = await run_step_2(limit=batch_size)

    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM companies
                 WHERE pipeline_status = 'ENRICHED_2'
                   AND crm_status IN ('NEW', 'ATTEMPTED', 'IN_PROGRESS', 'BAD_TIMING')
                   AND (next_call_at IS NULL OR next_call_at <= NOW())
                   AND (crm_status = 'IN_PROGRESS' OR intent_expires_at IS NULL OR intent_expires_at >= NOW())
                ) AS queue_ready,
                (SELECT COUNT(*) FROM companies WHERE pipeline_status = 'PASSED_1A') AS warehouse_1a
            """
        ).fetchone()

    return {
        "apify": apify_info,
        "step_1a": step1a_info,
        "step_2": step2_info,
        "queue_ready": row["queue_ready"],
        "warehouse_1a": row["warehouse_1a"],
    }


async def main_async(step: str, limit: int, max_usd: float, max_search: int) -> None:
    cost_tracker.reset_session(max_usd=max_usd, max_search=max_search)
    try:
        if step in ("1a", "all"):
            await run_step_1a(limit=limit)
        if step in ("2", "all"):
            await run_step_2(limit=limit)
    except BudgetExceededError as e:
        print(f"\nZATRZYMANO PRZEZ LIMIT BUDŻETU: {e}")
    finally:
        cost_tracker.print_summary()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--step", choices=["1a", "2", "all"], required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--max-usd", type=float, default=2.0)
    parser.add_argument("--max-search", type=int, default=150)
    args = parser.parse_args()
    asyncio.run(main_async(args.step, args.limit, args.max_usd, args.max_search))