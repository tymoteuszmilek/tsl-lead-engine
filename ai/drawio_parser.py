import base64
import html
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DRAWIO_CANDIDATES = (
    BASE_DIR / "web" / "call_script.drawio",
    BASE_DIR / "web" / "call_script.drawio.xml",
)


def _clean_cell_html(raw: str) -> str:
    txt = urllib.parse.unquote(raw)
    txt = html.unescape(txt)
    txt = re.sub(r"<(br|div|p|li)[^>]*>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    lines = [line.strip() for line in txt.splitlines()]
    return "\n".join(line for line in lines if line)


def _extract_cells(root: ET.Element) -> list[ET.Element]:
    diagrams = list(root.iter("diagram"))
    if not diagrams:
        return list(root.iter("mxCell"))

    cells: list[ET.Element] = []
    for diag in diagrams:
        direct = list(diag.iter("mxCell"))
        if direct:
            cells.extend(direct)
            continue
        payload = (diag.text or "").strip()
        if not payload:
            continue
        try:
            raw_bytes = base64.b64decode(payload)
            inflated = zlib.decompress(raw_bytes, -zlib.MAX_WBITS).decode("utf-8")
            inner_xml = urllib.parse.unquote(inflated)
            inner_root = ET.fromstring(inner_xml)
            cells.extend(inner_root.iter("mxCell"))
        except Exception:
            continue
    return cells


def read_drawio_script_text() -> str | None:
    path = next((p for p in DRAWIO_CANDIDATES if p.exists()), None)
    if not path:
        return None
    raw_xml = path.read_text(encoding="utf-8").strip()
    if raw_xml.startswith("%3C"):
        raw_xml = urllib.parse.unquote(raw_xml)

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return None

    blocks: list[str] = []
    for cell in _extract_cells(root):
        val = (cell.attrib.get("value") or "").strip()
        if not val:
            continue
        cleaned = _clean_cell_html(val)
        if cleaned:
            blocks.append(cleaned)

    return "\n\n---\n\n".join(blocks) if blocks else None