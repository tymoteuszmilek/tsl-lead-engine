import io
import math
import struct
import wave
from types import SimpleNamespace

from ai import drawio_parser
from ai.client import parse_structured_response
from ai.schemas import Step1aResult
from calls.transcribe import _enhance_wav_dynamics, _normalize_audio_mime, analyze_audio_bytes
from scrapers.apify_maps import extract_domain, is_courier_giant


def test_extract_domain_and_courier_filter():
    assert extract_domain("https://www.baltic-cargo.pl/kontakt") == "baltic-cargo.pl"
    assert extract_domain("nordic.example:8080/o-nas") == "nordic.example"
    assert extract_domain("") is None
    assert is_courier_giant("dhl.com.pl") is True
    assert is_courier_giant("sub.ups.com") is True
    assert is_courier_giant("baltic-cargo.pl") is False


def test_drawio_parser_extracts_clean_text(tmp_path, monkeypatch):
    xml = (
        '<mxfile><diagram id="1" name="Page-1"><mxGraphModel><root>'
        '<mxCell id="0"/><mxCell id="1" parent="0"/>'
        '<mxCell id="2" value="&lt;b&gt;Otwarcie&lt;/b&gt;&lt;br&gt;Dzień dobry &amp;amp; powitanie" />'
        "</root></mxGraphModel></diagram></mxfile>"
    )
    f = tmp_path / "demo.drawio"
    f.write_text(xml, encoding="utf-8")
    monkeypatch.setattr(drawio_parser, "DRAWIO_CANDIDATES", (f,))

    text = drawio_parser.read_drawio_script_text()
    assert text == "Otwarcie\nDzień dobry & powitanie"


def test_parse_structured_response_supports_parsed_and_markdown_fallback():
    direct = SimpleNamespace(parsed=Step1aResult(is_road_tsl_candidate=False, reject_reason="Busy"), text="")
    res_direct = parse_structured_response(direct, Step1aResult)
    assert res_direct.is_road_tsl_candidate is False
    assert res_direct.reject_reason == "Busy"

    wrapped = SimpleNamespace(
        parsed=None,
        text='```json\n{"is_road_tsl_candidate": true, "reject_reason": ""}\n```',
    )
    res_wrapped = parse_structured_response(wrapped, Step1aResult)
    assert res_wrapped.is_road_tsl_candidate is True


def _make_wav(amplitude: int, duration_sec: float = 0.5, sr: int = 16000) -> bytes:
    n = int(sr * duration_sec)
    frames = bytearray()
    for i in range(n):
        val = int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / sr))
        frames.extend(struct.pack("<h", val))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def test_audio_agc_and_short_buffer_guard():
    assert _normalize_audio_mime("video/webm;codecs=opus") == "audio/webm"
    assert _normalize_audio_mime("audio/x-m4a") == "audio/mp4"

    short_res = analyze_audio_bytes(b"tiny", "audio/wav")
    assert short_res.suggested_outcome == "NO_ANSWER"

    silent_wav = _make_wav(amplitude=0, duration_sec=0.4)
    _, silent_stats = _enhance_wav_dynamics(silent_wav)
    assert silent_stats["boosted"] is False

    quiet_wav = _make_wav(amplitude=300, duration_sec=0.4)
    _, boosted_stats = _enhance_wav_dynamics(quiet_wav)
    assert boosted_stats["boosted"] is True
    assert boosted_stats["out_peak_pct"] > boosted_stats["raw_peak_pct"]