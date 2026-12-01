import asyncio
import json
import shutil
import threading
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from ai.cost_tracker import ensure_usage_table
from ai.drawio_parser import read_drawio_script_text
from ai.pipeline import ensure_and_refill_queue_async
from ai.scoring import get_active_script_config, update_active_script_body
from calls.feedback import apply_carbon_proposal, generate_carbon_proposal_async
from calls.transcribe import MIME_BY_EXT, analyze_audio_bytes, transcribe_bytes_raw
from db.connection import get_conn
from scrapers.apify_maps import ensure_settings_table, get_apify_last_limit

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
RECORDINGS_DIR = ROOT_DIR / "recordings"
PROCESSED_DIR = RECORDINGS_DIR / "processed"
DRAWIO_PRIMARY_PATH = BASE_DIR / "call_script.drawio"
DRAWIO_XML_PATH = BASE_DIR / "call_script.drawio.xml"
DRAWIO_EXAMPLE_PATH = BASE_DIR / "call_script.example.drawio"
CARBON_CACHE_PATH = ROOT_DIR / ".cache" / "carbon_last_proposal.json"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_usage_table()
    ensure_settings_table()
    with get_conn() as conn:
        conn.execute("ALTER TABLE call_logs ADD COLUMN IF NOT EXISTS recording_name TEXT")
    yield


app = FastAPI(title="TSL Cold Calling engine — CRM", lifespan=lifespan)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_carbon_lock = threading.Lock()
_carbon_state: dict = {
    "status": "idle",
    "started_at": None,
    "bundle": None,
    "error": None,
}
_carbon_task: asyncio.Task | None = None

_refill_lock = threading.Lock()
_refill_state: dict = {
    "status": "idle",
    "message": "",
    "summary": None,
    "error": None,
}
_refill_task: asyncio.Task | None = None


def _load_carbon_cache() -> None:
    if CARBON_CACHE_PATH.exists():
        try:
            data = json.loads(CARBON_CACHE_PATH.read_text(encoding="utf-8"))
            with _carbon_lock:
                _carbon_state["status"] = "ready"
                _carbon_state["bundle"] = data
                _carbon_state["error"] = None
        except Exception:
            pass


def _save_carbon_cache(bundle: dict | None) -> None:
    if bundle is None:
        if CARBON_CACHE_PATH.exists():
            CARBON_CACHE_PATH.unlink(missing_ok=True)
        return
    CARBON_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CARBON_CACHE_PATH.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")


_load_carbon_cache()


class CommitCallPayload(BaseModel):
    company_id: int
    outcome: Literal["NO_ANSWER", "GATEKEEPER", "REJECTED", "OPEN_DEAL", "CALLBACK", "BAD_TIMING"]
    crm_status: Literal["NEW", "ATTEMPTED", "IN_PROGRESS", "OPEN_DEAL", "UNQUALIFIED", "BAD_TIMING"]
    contact_persona: Literal["OWNER_CLEVEL", "MANAGER", "DISPATCHER", "OTHER"]
    anonymized_transcript: str = ""
    voice_summary: str = ""
    ai_feedback: str = ""
    user_notes: str = ""
    snooze_hours: int = 0
    create_task: bool = False
    task_title: str = ""
    task_days: int = 0
    used_recording_name: str | None = None


class StatusPatchPayload(BaseModel):
    crm_status: Literal["NEW", "ATTEMPTED", "IN_PROGRESS", "OPEN_DEAL", "UNQUALIFIED", "BAD_TIMING"]


class SaveDrawioPayload(BaseModel):
    xml: str


def _resolve_drawio_path() -> Path | None:
    for p in (DRAWIO_PRIMARY_PATH, DRAWIO_XML_PATH, DRAWIO_EXAMPLE_PATH):
        if p.exists():
            return p
    return None


def _latest_recording_file() -> Path | None:
    if not RECORDINGS_DIR.exists():
        return None
    files = [p for p in RECORDINGS_DIR.iterdir() if p.is_file() and p.suffix.lower() in MIME_BY_EXT]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def _guess_audio_ext(filename: str | None, content_type: str | None) -> str:
    if filename and Path(filename).suffix.lower() in MIME_BY_EXT:
        return Path(filename).suffix.lower()
    ct = (content_type or "").split(";")[0].strip().lower()
    if "mp4" in ct or "m4a" in ct:
        return ".m4a"
    if "ogg" in ct:
        return ".ogg"
    if "wav" in ct:
        return ".wav"
    if "mpeg" in ct or "mp3" in ct:
        return ".mp3"
    return ".webm"


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/api/state")
def api_state():
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM call_logs WHERE analyzed_in_version_id IS NULL AND outcome <> 'NO_ANSWER') AS pending_carbon,
                (SELECT COUNT(*) FROM tasks WHERE status = 'OPEN') AS open_tasks,
                (SELECT version_tag FROM script_versions WHERE is_active = TRUE ORDER BY id DESC LIMIT 1) AS version_tag,
                (SELECT COALESCE(SUM(cost_usd), 0) FROM usage_logs WHERE created_at >= date_trunc('day', NOW())) AS today_cost_usd,
                (SELECT COALESCE(SUM(cost_usd), 0) FROM usage_logs WHERE created_at >= date_trunc('month', NOW())) AS month_cost_usd,
                (SELECT COUNT(*) FROM companies
                 WHERE pipeline_status = 'ENRICHED_2'
                   AND crm_status IN ('NEW', 'ATTEMPTED', 'IN_PROGRESS', 'BAD_TIMING')
                   AND (next_call_at IS NULL OR next_call_at <= NOW())
                   AND (crm_status = 'IN_PROGRESS' OR intent_expires_at IS NULL OR intent_expires_at >= NOW())
                ) AS queue_ready_count,
                (SELECT COUNT(*) FROM companies WHERE pipeline_status = 'PASSED_1A') AS warehouse_1a_count
            """
        ).fetchone()
    latest_rec = _latest_recording_file()
    apify_last = get_apify_last_limit()
    with _carbon_lock:
        carbon_status = _carbon_state["status"]
        carbon_error = _carbon_state["error"]
    with _refill_lock:
        refill_status = _refill_state["status"]
        refill_message = _refill_state["message"]
        refill_error = _refill_state["error"]

    return {
        "pending_carbon_count": row["pending_carbon"],
        "open_tasks_count": row["open_tasks"],
        "script_version": row["version_tag"] or "v1.0",
        "today_cost_usd": float(row["today_cost_usd"] or 0),
        "month_cost_usd": float(row["month_cost_usd"] or 0),
        "queue_ready_count": row["queue_ready_count"],
        "warehouse_1a_count": row["warehouse_1a_count"],
        "apify_last_limit": apify_last,
        "latest_recording": latest_rec.name if latest_rec else None,
        "carbon_status": carbon_status,
        "carbon_error": carbon_error,
        "refill_status": refill_status,
        "refill_message": refill_message,
        "refill_error": refill_error,
    }


@app.get("/api/costs")
def api_costs(period: str = "month"):
    if period == "today":
        where = "u.created_at >= date_trunc('day', NOW())"
    elif period == "all":
        where = "TRUE"
    else:
        where = "u.created_at >= date_trunc('month', NOW())"

    with get_conn() as conn:
        summary = conn.execute(
            """
            SELECT
                COALESCE(SUM(cost_usd) FILTER (WHERE created_at >= date_trunc('day', NOW())), 0) AS today_usd,
                COALESCE(SUM(cost_usd) FILTER (WHERE created_at >= date_trunc('month', NOW())), 0) AS month_usd,
                COALESCE(SUM(cost_usd), 0) AS all_usd,
                COALESCE(SUM(search_queries) FILTER (WHERE created_at >= date_trunc('month', NOW())), 0) AS month_search_queries,
                COALESCE(SUM(search_queries) FILTER (WHERE created_at >= date_trunc('day', NOW())), 0) AS today_search_queries
            FROM usage_logs
            """
        ).fetchone()

        by_source = conn.execute(
            f"""
            SELECT u.source, u.model,
                   COUNT(*) AS calls,
                   COALESCE(SUM(u.input_tokens), 0) AS input_tokens,
                   COALESCE(SUM(u.cached_tokens), 0) AS cached_tokens,
                   COALESCE(SUM(u.output_tokens), 0) AS output_tokens,
                   COALESCE(SUM(u.search_queries), 0) AS search_queries,
                   COALESCE(SUM(u.audio_seconds), 0) AS audio_seconds,
                   COALESCE(SUM(u.cost_usd), 0) AS cost_usd
            FROM usage_logs u
            WHERE {where}
            GROUP BY u.source, u.model
            ORDER BY cost_usd DESC, calls DESC
            """
        ).fetchall()

        recent = conn.execute(
            f"""
            SELECT u.id, u.created_at, u.source, u.model, u.company_id,
                   u.input_tokens, u.cached_tokens, u.output_tokens,
                   u.search_queries, u.audio_seconds, u.cost_usd,
                   c.title AS company_title
            FROM usage_logs u
            LEFT JOIN companies c ON c.id = u.company_id
            WHERE {where}
            ORDER BY u.created_at DESC, u.id DESC
            LIMIT 40
            """
        ).fetchall()

    return {"summary": summary, "by_source": by_source, "recent": recent, "period": period}


@app.get("/api/queue/next")
def api_queue_next(company_id: int | None = None, exclude_id: int | None = None):
    with get_conn() as conn:
        queue_rows = conn.execute(
            """
            SELECT id
            FROM companies
            WHERE pipeline_status = 'ENRICHED_2'
              AND crm_status IN ('NEW', 'ATTEMPTED', 'IN_PROGRESS', 'BAD_TIMING')
              AND (next_call_at IS NULL OR next_call_at <= NOW())
              AND (
                  crm_status = 'IN_PROGRESS'
                  OR intent_expires_at IS NULL
                  OR intent_expires_at >= NOW()
              )
            ORDER BY
                (next_call_at IS NOT NULL AND next_call_at <= NOW()) DESC,
                total_score DESC NULLS LAST,
                id ASC
            """
        ).fetchall()
        queue_ids = [r["id"] for r in queue_rows]

        if company_id is not None:
            target_id = company_id
        else:
            candidates = [qid for qid in queue_ids if qid != exclude_id] if exclude_id is not None else queue_ids
            target_id = candidates[0] if candidates else None

        if target_id is None:
            return {
                "company": None,
                "recent_calls": [],
                "open_tasks": [],
                "prev_id": None,
                "next_id": None,
                "queue_remaining": len(queue_ids),
            }

        company = conn.execute("SELECT * FROM companies WHERE id = %s", (target_id,)).fetchone()
        if not company:
            return {
                "company": None,
                "recent_calls": [],
                "open_tasks": [],
                "prev_id": None,
                "next_id": None,
                "queue_remaining": len(queue_ids),
            }

        prev_id, next_id = None, None
        if target_id in queue_ids:
            idx = queue_ids.index(target_id)
            if idx > 0:
                prev_id = queue_ids[idx - 1]
            if idx + 1 < len(queue_ids):
                next_id = queue_ids[idx + 1]

        recent_calls = conn.execute(
            """
            SELECT id, called_at, outcome, contact_persona,
                   anonymized_transcript, voice_summary, ai_feedback, recording_name
            FROM call_logs
            WHERE company_id = %s
            ORDER BY called_at DESC
            LIMIT 5
            """,
            (company["id"],),
        ).fetchall()
        open_tasks = conn.execute(
            "SELECT id, title, due_at, status FROM tasks WHERE company_id = %s AND status = 'OPEN' ORDER BY due_at ASC NULLS LAST",
            (company["id"],),
        ).fetchall()

    return {
        "company": company,
        "recent_calls": recent_calls,
        "open_tasks": open_tasks,
        "prev_id": prev_id,
        "next_id": next_id,
        "queue_remaining": len(queue_ids),
    }


async def _run_refill_job(batch_size: int, allow_apify: bool) -> None:
    try:
        summary = await ensure_and_refill_queue_async(batch_size=batch_size, allow_apify=allow_apify)
        s2 = summary.get("step_2") or {}
        msg = f"Dodano +{s2.get('enriched', 0)} firm do kolejki (Magazyn 1a: {summary.get('warehouse_1a', 0)})"
        with _refill_lock:
            _refill_state["status"] = "ready"
            _refill_state["message"] = msg
            _refill_state["summary"] = summary
            _refill_state["error"] = None
    except Exception as e:
        traceback.print_exc()
        with _refill_lock:
            _refill_state["status"] = "error"
            _refill_state["message"] = ""
            _refill_state["summary"] = None
            _refill_state["error"] = str(e)


@app.post("/api/queue/refill")
async def api_queue_refill(batch_size: int = 30, allow_apify: bool = True):
    global _refill_task
    with _refill_lock:
        if _refill_state["status"] == "running":
            return dict(_refill_state)
        _refill_state["status"] = "running"
        _refill_state["message"] = f"Pobieram w tle +{batch_size} firm (Apify 2x w razie potrzeby -> 1a -> Step 2)..."
        _refill_state["summary"] = None
        _refill_state["error"] = None

    _refill_task = asyncio.create_task(_run_refill_job(batch_size, allow_apify))
    return dict(_refill_state)


@app.get("/api/queue/refill/status")
def api_queue_refill_status():
    with _refill_lock:
        return dict(_refill_state)


@app.post("/api/calls/upload-audio")
async def api_calls_upload_audio(
    company_id: int = Form(...),
    audio: UploadFile = File(...),
):
    audio_bytes = await audio.read()
    if len(audio_bytes) < 500:
        raise HTTPException(status_code=400, detail="Nagranie jest puste (< 500 B).")

    RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    ext = _guess_audio_ext(audio.filename, audio.content_type)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"call_c{company_id}_{ts}{ext}"
    target_path = RECORDINGS_DIR / filename
    target_path.write_bytes(audio_bytes)
    return {"ok": True, "recording_name": filename, "size_bytes": len(audio_bytes)}


@app.post("/api/calls/analyze")
async def api_calls_analyze(
    company_id: int = Form(...),
    voice_summary: str = Form(""),
    recording_name: str = Form(""),
    use_latest_recording: bool = Form(False),
    audio: UploadFile | None = File(None),
):
    used_recording_name: str | None = None

    if recording_name.strip():
        safe_name = Path(recording_name.strip()).name
        rec = RECORDINGS_DIR / safe_name
        if not rec.exists():
            raise HTTPException(status_code=404, detail=f"Nie znaleziono zapisanego nagrania: {safe_name}")
        audio_bytes = rec.read_bytes()
        mime_type = MIME_BY_EXT.get(rec.suffix.lower(), "audio/wav")
        used_recording_name = rec.name
    elif audio is not None and audio.filename:
        audio_bytes = await audio.read()
        RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        ext = _guess_audio_ext(audio.filename, audio.content_type)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        rec = RECORDINGS_DIR / f"call_c{company_id}_{ts}{ext}"
        rec.write_bytes(audio_bytes)
        mime_type = audio.content_type or MIME_BY_EXT.get(ext, "audio/wav")
        used_recording_name = rec.name
    elif use_latest_recording:
        rec = _latest_recording_file()
        if not rec:
            raise HTTPException(status_code=400, detail="Brak plików audio w folderze recordings/.")
        audio_bytes = rec.read_bytes()
        mime_type = MIME_BY_EXT.get(rec.suffix.lower(), "audio/wav")
        used_recording_name = rec.name
    else:
        raise HTTPException(status_code=400, detail="Nie przesłano nagrania audio.")

    try:
        res = await asyncio.to_thread(analyze_audio_bytes, audio_bytes, mime_type, voice_summary, company_id)
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=502, detail=f"{type(e).__name__}: {e}")

    return {**res.model_dump(), "used_recording_name": used_recording_name}


@app.get("/api/calls/recording/{filename}")
def api_get_recording(filename: str):
    safe_name = Path(filename).name
    for folder in (RECORDINGS_DIR, PROCESSED_DIR):
        candidate = folder / safe_name
        if candidate.exists() and candidate.is_file():
            mime = MIME_BY_EXT.get(candidate.suffix.lower(), "audio/wav")
            return FileResponse(candidate, media_type=mime)
    raise HTTPException(status_code=404, detail="Nie znaleziono nagrania.")


@app.post("/api/calls/transcribe-note")
async def api_transcribe_note(audio: UploadFile = File(...)):
    audio_bytes = await audio.read()
    if len(audio_bytes) < 2000:
        return {"text": ""}
    ext = Path(audio.filename or "").suffix.lower()
    mime_type = audio.content_type or MIME_BY_EXT.get(ext, "audio/wav")
    if mime_type == "application/octet-stream":
        mime_type = MIME_BY_EXT.get(ext, "audio/wav")
    try:
        txt = await asyncio.to_thread(
            transcribe_bytes_raw, audio_bytes, mime_type, False, None, None, "transcribe_note"
        )
        return {"text": txt}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=502, detail=f"{type(e).__name__}: {e}")


@app.post("/api/calls/commit")
def api_calls_commit(payload: CommitCallPayload):
    rec_name = Path(payload.used_recording_name).name if payload.used_recording_name else None
    with get_conn() as conn:
        sv = conn.execute("SELECT id FROM script_versions WHERE is_active = TRUE ORDER BY id DESC LIMIT 1").fetchone()
        sv_id = sv["id"] if sv else None

        conn.execute(
            """
            INSERT INTO call_logs (
                company_id, script_version_id, outcome, contact_persona,
                anonymized_transcript, voice_summary, ai_feedback, recording_name
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                payload.company_id,
                sv_id,
                payload.outcome,
                payload.contact_persona,
                payload.anonymized_transcript or None,
                payload.voice_summary or None,
                payload.ai_feedback or None,
                rec_name,
            ),
        )

        if payload.snooze_hours > 0 and payload.crm_status not in ("UNQUALIFIED", "OPEN_DEAL"):
            conn.execute(
                """
                UPDATE companies
                SET crm_status = %s,
                    user_notes = %s,
                    next_call_at = NOW() + make_interval(hours => %s),
                    updated_at = NOW()
                WHERE id = %s
                """,
                (payload.crm_status, payload.user_notes or None, payload.snooze_hours, payload.company_id),
            )
        else:
            conn.execute(
                """
                UPDATE companies
                SET crm_status = %s,
                    user_notes = %s,
                    next_call_at = NULL,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (payload.crm_status, payload.user_notes or None, payload.company_id),
            )

        if payload.create_task and payload.task_title.strip():
            due_days = max(0, payload.task_days)
            conn.execute(
                """
                INSERT INTO tasks (company_id, title, due_at, status)
                VALUES (%s, %s, NOW() + make_interval(days => %s), 'OPEN')
                """,
                (payload.company_id, payload.task_title.strip(), due_days),
            )

        pending_carbon = conn.execute(
            "SELECT COUNT(*) AS cnt FROM call_logs WHERE analyzed_in_version_id IS NULL AND outcome <> 'NO_ANSWER'"
        ).fetchone()["cnt"]

    if rec_name:
        src = RECORDINGS_DIR / rec_name
        if src.exists():
            PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(PROCESSED_DIR / src.name))

    return {"ok": True, "pending_carbon_count": pending_carbon}


@app.get("/api/calls")
def api_calls(limit: int = 100):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT cl.id, cl.company_id, cl.called_at, cl.outcome, cl.contact_persona,
                   cl.anonymized_transcript, cl.voice_summary, cl.ai_feedback,
                   cl.recording_name, cl.analyzed_in_version_id,
                   c.title AS company_title, c.domain,
                   sv.version_tag AS analyzed_version
            FROM call_logs cl
            JOIN companies c ON c.id = cl.company_id
            LEFT JOIN script_versions sv ON sv.id = cl.analyzed_in_version_id
            ORDER BY cl.called_at DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
    return {"calls": rows}


@app.post("/api/companies/{company_id}/skip")
def api_company_skip(company_id: int, hours: int = 4):
    with get_conn() as conn:
        conn.execute(
            "UPDATE companies SET next_call_at = NOW() + make_interval(hours => %s), updated_at = NOW() WHERE id = %s",
            (hours, company_id),
        )
    return {"ok": True}


@app.get("/api/script/drawio-config")
def api_drawio_config():
    path = _resolve_drawio_path()
    get_active_script_config()
    with get_conn() as conn:
        ver = conn.execute(
            "SELECT version_tag FROM script_versions WHERE is_active = TRUE ORDER BY id DESC LIMIT 1"
        ).fetchone()
    version_tag = ver["version_tag"] if ver else "v1.0"

    if not path:
        return {"exists": False, "mxgraph": None, "raw_xml": None, "version_tag": version_tag}

    xml_text = path.read_text(encoding="utf-8")
    cfg = json.dumps(
        {
            "highlight": "#3b82f6",
            "nav": True,
            "resize": True,
            "toolbar": "zoom layers lightbox",
            "xml": xml_text,
        }
    )
    return {
        "exists": True,
        "mxgraph": cfg,
        "raw_xml": xml_text,
        "version_tag": version_tag,
    }


@app.post("/api/script/save-drawio")
def api_save_drawio(payload: SaveDrawioPayload):
    xml_clean = payload.xml.strip()
    if "<mxfile" not in xml_clean and "<mxGraphModel" not in xml_clean:
        raise HTTPException(status_code=400, detail="Nieprawidłowy XML diagramu Draw.io.")
    DRAWIO_PRIMARY_PATH.write_text(xml_clean, encoding="utf-8")
    parsed_text = read_drawio_script_text() or ""
    if not parsed_text.strip():
        raise HTTPException(status_code=400, detail="Nie udało się wyekstrahować bloków tekstu z diagramu Draw.io.")
    updated = update_active_script_body(parsed_text, sync_drawio_hash=True)
    return {
        "ok": True,
        "version_tag": updated["version_tag"],
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/api/script/upload-drawio")
async def api_upload_drawio(file: UploadFile = File(...)):
    raw = (await file.read()).decode("utf-8", errors="replace").strip()
    if "<mxfile" not in raw and "<mxGraphModel" not in raw and not raw.startswith("%3C"):
        raise HTTPException(status_code=400, detail="Plik nie wygląda na poprawny diagram .drawio.")
    DRAWIO_PRIMARY_PATH.write_text(raw, encoding="utf-8")
    parsed_text = read_drawio_script_text() or ""
    if not parsed_text.strip():
        raise HTTPException(status_code=400, detail="Nie udało się wyekstrahować bloków tekstu z pliku .drawio.")
    updated = update_active_script_body(parsed_text, sync_drawio_hash=True)
    return {"ok": True, "version_tag": updated["version_tag"]}


@app.get("/api/script/download-drawio")
def api_download_drawio():
    path = _resolve_drawio_path()
    if not path:
        raise HTTPException(status_code=404, detail="Brak pliku web/call_script.drawio")
    return FileResponse(path, filename="tsl_skrypt.drawio", media_type="application/xml")


@app.get("/api/companies")
def api_companies(crm_status: str = "ALL", q: str = ""):
    where = ["pipeline_status = 'ENRICHED_2'"]
    params: list = []
    if crm_status and crm_status != "ALL":
        where.append("crm_status = %s")
        params.append(crm_status)
    if q.strip():
        where.append("(title ILIKE %s OR domain ILIKE %s)")
        like = f"%{q.strip()}%"
        params.extend([like, like])

    sql = f"""
        SELECT id, title, domain, phone_maps, contacts_json, total_score,
               estimated_dispatchers, estimated_employees, hiring_signal,
               dispatcher_openings_count, crm_status, next_call_at
        FROM companies
        WHERE {' AND '.join(where)}
        ORDER BY total_score DESC NULLS LAST, id ASC
        LIMIT 200
    """
    with get_conn() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return {"companies": rows}


@app.patch("/api/companies/{company_id}/status")
def api_company_status(company_id: int, payload: StatusPatchPayload):
    with get_conn() as conn:
        conn.execute(
            "UPDATE companies SET crm_status = %s, updated_at = NOW() WHERE id = %s",
            (payload.crm_status, company_id),
        )
    return {"ok": True}


@app.get("/api/tasks")
def api_tasks():
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT t.id, t.company_id, t.title, t.due_at, t.status, t.created_at,
                   c.title AS company_title, c.phone_maps, c.contacts_json
            FROM tasks t
            JOIN companies c ON c.id = t.company_id
            ORDER BY (t.status = 'OPEN') DESC, t.due_at ASC NULLS LAST, t.id DESC
            LIMIT 200
            """
        ).fetchall()
    return {"tasks": rows}


@app.post("/api/tasks/{task_id}/toggle")
def api_task_toggle(task_id: int):
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE tasks
            SET status = CASE WHEN status = 'OPEN' THEN 'DONE' ELSE 'OPEN' END
            WHERE id = %s
            """,
            (task_id,),
        )
    return {"ok": True}


async def _run_carbon_job() -> None:
    try:
        bundle = await asyncio.wait_for(generate_carbon_proposal_async(), timeout=200.0)
        _save_carbon_cache(bundle)
        with _carbon_lock:
            _carbon_state["status"] = "ready"
            _carbon_state["bundle"] = bundle
            _carbon_state["error"] = None
    except TimeoutError:
        with _carbon_lock:
            _carbon_state["status"] = "error"
            _carbon_state["bundle"] = None
            _carbon_state["error"] = "Timeout (200s) podczas analizy Carbon/Hydrogen. Spróbuj ponownie."
    except Exception as e:
        traceback.print_exc()
        with _carbon_lock:
            _carbon_state["status"] = "error"
            _carbon_state["bundle"] = None
            _carbon_state["error"] = str(e)


@app.post("/api/feedback/analyze")
async def api_feedback_analyze(force: bool = False):
    global _carbon_task
    with _carbon_lock:
        if _carbon_state["status"] == "running":
            return dict(_carbon_state)
        if _carbon_state["status"] == "ready" and not force:
            return dict(_carbon_state)
        _carbon_state["status"] = "running"
        _carbon_state["started_at"] = datetime.now(timezone.utc).isoformat()
        _carbon_state["bundle"] = None
        _carbon_state["error"] = None

    _carbon_task = asyncio.create_task(_run_carbon_job())
    return {"status": "running", "bundle": None, "error": None}


@app.get("/api/feedback/status")
def api_feedback_status():
    with _carbon_lock:
        return dict(_carbon_state)


@app.post("/api/feedback/discard")
def api_feedback_discard():
    _save_carbon_cache(None)
    with _carbon_lock:
        _carbon_state["status"] = "idle"
        _carbon_state["bundle"] = None
        _carbon_state["error"] = None
    return {"ok": True}


@app.post("/api/feedback/apply")
def api_feedback_apply(payload: dict):
    out = apply_carbon_proposal(payload)
    _save_carbon_cache(None)
    with _carbon_lock:
        _carbon_state["status"] = "idle"
        _carbon_state["bundle"] = None
        _carbon_state["error"] = None
    return out