import argparse
import array
import io
import math
import wave
from pathlib import Path
from typing import Literal

from google.genai import types
from pydantic import BaseModel, Field

from ai.client import get_genai_client, parse_structured_response
from ai.cost_tracker import cost_tracker
from ai.prompts import (
    TRANSCRIBE_ANALYSIS_SYSTEM_INSTRUCTION,
    TRANSCRIBE_FALLBACK_PROMPT_DIARIZED,
    TRANSCRIBE_FALLBACK_PROMPT_PLAIN,
    build_transcribe_analysis_user_prompt,
)

MIME_BY_EXT = {
    ".m4a": "audio/mp4",
    ".mp3": "audio/mp3",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".mp4": "audio/mp4",
    ".webm": "audio/webm",
}


class CallTranscriptResult(BaseModel):
    anonymized_transcript: str = Field(
        description="Polish dialogue formatted with each speaker turn on a new line starting with '[JA]: ' or '[KLIENT]: '."
    )
    suggested_outcome: Literal["NO_ANSWER", "GATEKEEPER", "REJECTED", "OPEN_DEAL", "CALLBACK", "BAD_TIMING"] = Field(
        description="Suggested call outcome classification."
    )
    suggested_crm_status: Literal["NEW", "ATTEMPTED", "IN_PROGRESS", "OPEN_DEAL", "UNQUALIFIED", "BAD_TIMING"] = Field(
        description="Recommended CRM company status after this call."
    )
    suggested_persona: Literal["OWNER_CLEVEL", "MANAGER", "DISPATCHER", "OTHER"] = Field(
        description="Detected role of the prospect spoken to on the call."
    )
    suggested_task_title: str = Field(
        description="Short Polish follow-up action item or '' if no task is needed."
    )
    suggested_task_days: int = Field(
        ge=-1,
        description="Days from today when the task is due (0=today, 1=tomorrow), or -1 if no task.",
    )
    tactical_feedback: str = Field(
        description="1–2 concise Polish sentences evaluating what worked or where friction happened."
    )


def _normalize_audio_mime(mime_type: str) -> str:
    clean = (mime_type or "audio/webm").split(";")[0].strip().lower()
    if clean == "video/webm":
        return "audio/webm"
    if clean in ("video/mp4", "audio/m4a", "audio/x-m4a"):
        return "audio/mp4"
    return clean or "audio/webm"


def _enhance_wav_dynamics(audio_bytes: bytes) -> tuple[bytes, dict]:
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as w:
            nch = w.getnchannels()
            sw = w.getsampwidth()
            sr = w.getframerate()
            nf = w.getnframes()
            raw_frames = w.readframes(nf)
    except Exception:
        return audio_bytes, {"duration": 0.0, "raw_peak": 0, "boosted": False}

    if sw != 2 or nch not in (1, 2) or nf == 0 or sr <= 0:
        return audio_bytes, {"duration": 0.0, "raw_peak": 0, "boosted": False}

    samples = array.array("h", raw_frames)
    if nch == 2:
        mono = array.array("h", ((samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)))
    else:
        mono = samples

    duration = len(mono) / sr
    raw_peak = max((abs(s) for s in mono), default=0)
    raw_rms = math.sqrt(sum(s * s for s in mono) / len(mono)) if mono else 0.0

    if raw_peak < 40:
        return audio_bytes, {
            "duration": round(duration, 1),
            "raw_peak": raw_peak,
            "raw_peak_pct": round(raw_peak / 32767 * 100, 1),
            "out_peak_pct": round(raw_peak / 32767 * 100, 1),
            "boosted": False,
        }

    frame_len = max(1, int(sr * 0.02))
    gate_rms = max(25.0, min(90.0, raw_rms * 0.18))
    out = array.array("h")
    g = 1.0

    for idx in range(0, len(mono), frame_len):
        chunk = mono[idx : idx + frame_len]
        f_rms = math.sqrt(sum(s * s for s in chunk) / len(chunk))
        f_peak = max((abs(s) for s in chunk), default=0)

        if f_rms > gate_rms and f_peak > 0:
            target_g = min(28.0, 7000.0 / f_rms, 29000.0 / f_peak)
            target_g = max(0.6, target_g)
        else:
            target_g = 1.0

        alpha = 0.55 if target_g < g else 0.15
        g = alpha * target_g + (1.0 - alpha) * g

        safe_g = min(g, 31000.0 / f_peak) if f_peak > 0 else 1.0
        for s in chunk:
            val = int(s * safe_g)
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            out.append(val)

    out_peak = max((abs(s) for s in out), default=0)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w_out:
        w_out.setnchannels(1)
        w_out.setsampwidth(2)
        w_out.setframerate(sr)
        w_out.writeframes(out.tobytes())

    return buf.getvalue(), {
        "duration": round(duration, 1),
        "raw_peak": raw_peak,
        "raw_peak_pct": round(raw_peak / 32767 * 100, 1),
        "out_peak_pct": round(out_peak / 32767 * 100, 1),
        "boosted": True,
    }


def _transcribe_with_hydrogen(
    client,
    audio_bytes: bytes,
    clean_mime: str,
    diarize: bool,
    company_id: int | None = None,
    step_name: str = "transcribe_stt",
    audio_seconds: float = 0.0,
) -> str:
    fallback_prompt = TRANSCRIBE_FALLBACK_PROMPT_DIARIZED if diarize else TRANSCRIBE_FALLBACK_PROMPT_PLAIN
    fb_resp = client.models.generate_content(
        model="gemini-4-hydrogen",
        contents=[
            types.Part.from_bytes(data=audio_bytes, mime_type=clean_mime),
            fallback_prompt,
        ],
        config=types.GenerateContentConfig(
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
        ),
    )
    cost_tracker.track_sync(
        step_name, "gemini-4-hydrogen", fb_resp, company_id=company_id, audio_seconds=audio_seconds
    )
    return (fb_resp.text or "").strip()


def transcribe_bytes_raw(
    audio_bytes: bytes,
    mime_type: str,
    diarize: bool = True,
    stats: dict | None = None,
    company_id: int | None = None,
    step_name: str = "transcribe_stt",
) -> str:
    clean_mime = _normalize_audio_mime(mime_type)
    if clean_mime == "audio/wav" and stats is None:
        audio_bytes, stats = _enhance_wav_dynamics(audio_bytes)
    stats = stats or {}
    audio_sec = float(stats.get("duration", 0.0) or 0.0)
    client = get_genai_client()

    text_out = ""
    try:
        cfg = types.AudioTranscriptionConfig(
            diarization=diarize,
            language_codes=["pl-PL"],
        )
        response = client.models.generate_content(
            model="gemini-3.5-transcribe",
            contents=[types.Part.from_bytes(data=audio_bytes, mime_type=clean_mime)],
            config=types.GenerateContentConfig(audio_transcription_config=cfg),
        )
        cost_tracker.track_sync(
            step_name, "gemini-3.5-transcribe", response, company_id=company_id, audio_seconds=audio_sec
        )

        if not diarize:
            text_out = (response.text or "").strip()
        else:
            lines: list[str] = []
            last_spk: str | None = None
            for part in getattr(response, "parts", None) or []:
                txt = (getattr(part, "text", None) or "").strip()
                if not txt:
                    continue
                audio_tx = getattr(part, "audio_transcription", None)
                spk = getattr(audio_tx, "speaker_label", None) if audio_tx else None
                spk = spk or "spk"
                if spk == last_spk and lines:
                    lines[-1] += f" {txt}"
                else:
                    lines.append(f"[{spk}]: {txt}")
                    last_spk = spk
            text_out = "\n".join(lines) if lines else (response.text or "").strip()
    except Exception as exc:
        print(f"[TRANSCRIBE_FALLBACK] gemini-3.5-transcribe ({clean_mime}) błąd: {type(exc).__name__}: {exc}")
        return _transcribe_with_hydrogen(
            client, audio_bytes, clean_mime, diarize,
            company_id=company_id, step_name=step_name, audio_seconds=audio_sec,
        )

    if len(text_out) < 15 and audio_sec >= 3.0 and stats.get("raw_peak", 0) >= 60:
        print(f"[TRANSCRIBE_FALLBACK] gemini-3.5-transcribe zwrócił pusty/krótki tekst dla {audio_sec}s, próbuję gemini-4-hydrogen...")
        fb = _transcribe_with_hydrogen(
            client, audio_bytes, clean_mime, diarize,
            company_id=company_id, step_name=step_name, audio_seconds=audio_sec,
        )
        if len(fb) > len(text_out):
            return fb

    return text_out


def analyze_audio_bytes(
    audio_bytes: bytes,
    mime_type: str,
    voice_summary: str = "",
    company_id: int | None = None,
) -> CallTranscriptResult:
    if len(audio_bytes) < 4000:
        return CallTranscriptResult(
            anonymized_transcript="",
            suggested_outcome="NO_ANSWER",
            suggested_crm_status="ATTEMPTED",
            suggested_persona="OTHER",
            suggested_task_title="",
            suggested_task_days=-1,
            tactical_feedback="Nagranie jest puste lub poniżej 1 sekundy — oznaczono jako brak odpowiedzi.",
        )

    clean_mime = _normalize_audio_mime(mime_type)
    stats: dict = {}
    if clean_mime == "audio/wav":
        audio_bytes, stats = _enhance_wav_dynamics(audio_bytes)
        print(f"[AUDIO_AGC] {stats}")
        if stats.get("duration", 0) > 0 and stats.get("raw_peak", 999) < 40:
            return CallTranscriptResult(
                anonymized_transcript="",
                suggested_outcome="NO_ANSWER",
                suggested_crm_status="ATTEMPTED",
                suggested_persona="OTHER",
                suggested_task_title="",
                suggested_task_days=-1,
                tactical_feedback="Nagranie zawiera cyfrową ciszę (peak 0%) — pominięto wywołanie AI.",
            )

    raw = transcribe_bytes_raw(
        audio_bytes, mime_type=clean_mime, diarize=True, stats=stats, company_id=company_id, step_name="transcribe_stt"
    )
    if len(raw.strip()) < 12:
        info = f" (sygnał wej. {stats.get('raw_peak_pct', '?')}%)" if stats else ""
        return CallTranscriptResult(
            anonymized_transcript=raw.strip(),
            suggested_outcome="NO_ANSWER",
            suggested_crm_status="ATTEMPTED",
            suggested_persona="OTHER",
            suggested_task_title="",
            suggested_task_days=-1,
            tactical_feedback=f"Brak wykrytej rozmowy w nagraniu{info} — cisza lub tłumienie sprzętowe mikrofonu.",
        )

    client = get_genai_client()
    prompt = build_transcribe_analysis_user_prompt(raw_transcript=raw, voice_summary=voice_summary)
    response = client.models.generate_content(
        model="gemini-4-hydrogen",
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=TRANSCRIBE_ANALYSIS_SYSTEM_INSTRUCTION,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
            response_mime_type="application/json",
            response_schema=CallTranscriptResult,
        ),
    )
    cost_tracker.track_sync("transcribe_analysis", "gemini-4-hydrogen", response, company_id=company_id)
    return parse_structured_response(response, CallTranscriptResult)


def process_call_file(audio_path: Path, voice_summary: str = "") -> CallTranscriptResult:
    ext = audio_path.suffix.lower()
    mime_type = MIME_BY_EXT.get(ext)
    if not mime_type:
        raise ValueError(f"Nieobsługiwany format audio: {ext}")
    return analyze_audio_bytes(audio_path.read_bytes(), mime_type=mime_type, voice_summary=voice_summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("audio_file", type=Path)
    args = parser.parse_args()
    res = process_call_file(args.audio_file)
    print(res.model_dump_json(indent=2))