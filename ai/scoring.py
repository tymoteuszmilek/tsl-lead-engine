import hashlib
import math
from psycopg.types.json import Jsonb

from ai.drawio_parser import read_drawio_script_text
from db.connection import get_conn

DEFAULT_WEIGHTS = {
    "unknown_baseline": 50.0,
    "dispatcher_target": 12,
    "dispatcher_log_weight": 35.0,
    "employees_target": 80,
    "employees_log_weight": 20.0,
    "llm_intent_weight": 0.10,
    "hiring_weights": {
        "HIRING_DISPATCHER": 24.0,
        "HIRING_OTHER": 10.0,
        "HIRING_DRIVER_ONLY": -15.0,
        "NO_SIGNAL": 0.0,
    },
    "dispatcher_openings_extra_weight": 11.0,
    "dispatcher_openings_extra_target": 3,
    "min_employees_soft": 15,
    "micro_if_dispatchers_lt": 3,
    "micro_penalty": -25.0,
    "enterprise_threshold_employees": 500,
    "enterprise_penalty": -20.0,
    "hook_guidelines": (
        "Pisz po polsku, naturalnym językiem mówionym (1. osoba). ZAKAZ kalek ('Próbuję zrozumieć...', 'W firmach tej skali...', 'Nawiąż do...'). "
        "ZAKAZ wyliczania długiej listy formatów na jednym wdechu — mów naturalnie 'z maili i różnych plików' (ew. max 2 przykłady: 'PDF-ów czy Exceli'). "
        "Pogrubiaj **2-3 najważniejsze słowa** w każdym klocku. Generuj TYLKO dla TOP 2 kontaktów:\n"
        "1) `call_hook` (Start): 2 osobne linie z pauzą '(po „Tak”:)' na potwierdzenie rozmówcy.\n"
        "2) `hook_resistance` (Gdy opór): 1-2 bezpośrednie zdania na 'O co chodzi? / sprzedaż?' (lub dla P3 na 'W jakiej sprawie?' / odmowę numeru).\n"
        "3) `after_transfer` (Po przełączeniu — TYLKO dla P3/P4): 1-2 naturalne zdania po przełączeniu do kierownika/właściciela.\n"
        "4) `value_prop` (Value): 1 konkretna korzyść pod rolę (Właściciel -> skala/przepustowość bez etatów; Kierownik -> brak błędów i szybsze wdrożenia; Spedytor -> czas na auta zamiast klepania)."
    ),
}


def _compute_drawio_hash(text: str | None) -> str | None:
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def get_active_script_config() -> tuple[str, dict]:
    live_drawio = read_drawio_script_text()
    live_hash = _compute_drawio_hash(live_drawio)

    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, script_body, icp_weights_json FROM script_versions WHERE is_active = TRUE ORDER BY id DESC LIMIT 1"
        ).fetchone()

        if row and row["icp_weights_json"]:
            weights = dict(row["icp_weights_json"])
            stored_hash = weights.get("_drawio_hash")

            if live_drawio and live_hash != stored_hash:
                weights["_drawio_hash"] = live_hash
                conn.execute(
                    "UPDATE script_versions SET script_body = %s, icp_weights_json = %s WHERE id = %s",
                    (live_drawio, Jsonb(weights), row["id"]),
                )
                return live_drawio, weights

            return (row["script_body"] or live_drawio or ""), weights

        script_to_save = live_drawio or ""
        weights = dict(DEFAULT_WEIGHTS)
        if live_hash:
            weights["_drawio_hash"] = live_hash
        conn.execute(
            """
            INSERT INTO script_versions (version_tag, script_body, icp_weights_json, change_reason, is_active)
            VALUES ('v1.0', %s, %s, 'Skrypt z Draw.io + wagi logarytmiczne', TRUE)
            ON CONFLICT (version_tag) DO UPDATE SET
                script_body = EXCLUDED.script_body,
                icp_weights_json = EXCLUDED.icp_weights_json,
                is_active = TRUE
            """,
            (script_to_save, Jsonb(weights)),
        )
        return script_to_save, weights


def update_active_script_body(new_body: str, sync_drawio_hash: bool = False) -> dict:
    _, weights = get_active_script_config()
    weights = dict(weights)
    if sync_drawio_hash:
        h = _compute_drawio_hash(new_body)
        if h:
            weights["_drawio_hash"] = h

    with get_conn() as conn:
        row = conn.execute(
            """
            UPDATE script_versions
            SET script_body = %s, icp_weights_json = %s
            WHERE is_active = TRUE
            RETURNING version_tag, script_body
            """,
            (new_body, Jsonb(weights)),
        ).fetchone()
    return dict(row) if row else {"version_tag": "v1.0", "script_body": new_body}


def get_active_weights() -> dict:
    _, weights = get_active_script_config()
    return weights


def _log_ratio(value: int, target: int) -> float:
    if value <= 0 or target <= 0:
        return 0.0
    return min(1.0, math.log1p(value) / math.log1p(target))


def _size_penalties(employees: int | None, dispatchers: int | None, w: dict) -> float:
    penalty = 0.0
    min_emp = w.get("min_employees_soft", 15)
    min_disp = w.get("micro_if_dispatchers_lt", 3)
    if employees is not None and employees < min_emp:
        if dispatchers is None or dispatchers < min_disp:
            penalty += float(w.get("micro_penalty", -25.0))
    ent_thresh = w.get("enterprise_threshold_employees", 500)
    if employees is not None and employees > ent_thresh:
        penalty += float(w.get("enterprise_penalty", -20.0))
    return penalty


def compute_total_score(
    employees: int,
    dispatchers: int,
    hiring_signal: str,
    dispatcher_openings_count: int,
    llm_intent_score: float,
    w: dict,
) -> float:
    disp_pts = float(w.get("dispatcher_log_weight", 35.0)) * _log_ratio(
        dispatchers, int(w.get("dispatcher_target", 12))
    )
    emp_pts = float(w.get("employees_log_weight", 20.0)) * _log_ratio(
        employees, int(w.get("employees_target", 80))
    )
    hiring_pts = float(w.get("hiring_weights", {}).get(hiring_signal, 0.0))
    if hiring_signal == "HIRING_DISPATCHER" and dispatcher_openings_count > 1:
        extra_w = float(w.get("dispatcher_openings_extra_weight", 11.0))
        extra_t = int(w.get("dispatcher_openings_extra_target", 3))
        hiring_pts += extra_w * _log_ratio(dispatcher_openings_count - 1, extra_t)

    intent_pts = float(w.get("llm_intent_weight", 0.10)) * float(llm_intent_score)
    penalties = _size_penalties(employees, dispatchers, w)

    total = disp_pts + emp_pts + hiring_pts + intent_pts + penalties
    return round(max(0.0, min(100.0, total)), 2)


def recalculate_all_scores() -> int:
    _, w = get_active_script_config()
    with get_conn() as conn:
        rows_2 = conn.execute(
            """
            SELECT id, estimated_employees, estimated_dispatchers,
                   hiring_signal, dispatcher_openings_count, intent_score
            FROM companies
            WHERE pipeline_status = 'ENRICHED_2'
            """
        ).fetchall()
        updates_2 = [
            (
                compute_total_score(
                    employees=r["estimated_employees"] if r["estimated_employees"] is not None else 15,
                    dispatchers=r["estimated_dispatchers"] if r["estimated_dispatchers"] is not None else 0,
                    hiring_signal=r["hiring_signal"] or "NO_SIGNAL",
                    dispatcher_openings_count=r["dispatcher_openings_count"] or 0,
                    llm_intent_score=float(r["intent_score"] if r["intent_score"] is not None else 50.0),
                    w=w,
                ),
                r["id"],
            )
            for r in rows_2
        ]
        if updates_2:
            with conn.cursor() as cur:
                cur.executemany(
                    "UPDATE companies SET total_score = %s, updated_at = NOW() WHERE id = %s",
                    updates_2,
                )
    return len(updates_2)


def get_winning_call_examples(limit: int = 3) -> str:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT cl.outcome, cl.contact_persona, cl.anonymized_transcript, cl.voice_summary
            FROM call_logs cl
            WHERE cl.outcome IN ('OPEN_DEAL', 'CALLBACK')
              AND cl.anonymized_transcript IS NOT NULL
              AND LENGTH(cl.anonymized_transcript) > 20
            ORDER BY cl.called_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()

    if not rows:
        return ""

    blocks = []
    for idx, r in enumerate(rows, start=1):
        snippet = r["anonymized_transcript"][:420].replace("\n", " | ")
        note = r["voice_summary"] or ""
        blocks.append(f"Example #{idx} ({r['outcome']}, persona={r['contact_persona']}): {snippet} [Note: {note}]")
    return "\n".join(blocks)