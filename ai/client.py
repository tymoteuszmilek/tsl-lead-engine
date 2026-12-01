import asyncio
import os
import random
import re
import time
from pathlib import Path
from typing import TypeVar

from google import genai
from google.genai import types
from pydantic import BaseModel

from ai.cost_tracker import cost_tracker
from config import BASE_DIR, get_env

T = TypeVar("T", bound=BaseModel)

_creds = get_env("GOOGLE_APPLICATION_CREDENTIALS", required=False)
if _creds:
    _cred_path = Path(_creds)
    if not _cred_path.is_absolute():
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(BASE_DIR / _cred_path)

_genai_client: genai.Client | None = None


def get_genai_client() -> genai.Client:
    global _genai_client
    if _genai_client is None:
        use_vertex_raw = (get_env("USE_VERTEXAI", required=False) or "").strip().lower()
        api_key = get_env("GEMINI_API_KEY", required=False)
        gcp_project = get_env("GCP_PROJECT_ID", required=False)
        use_vertex = use_vertex_raw in ("1", "true", "yes") or (not api_key and bool(gcp_project))

        if use_vertex:
            _genai_client = genai.Client(
                vertexai=True,
                project=get_env("GCP_PROJECT_ID"),
                location=get_env("GCP_LOCATION", required=False) or "global",
            )
        else:
            _genai_client = genai.Client(api_key=get_env("GEMINI_API_KEY"))
    return _genai_client


def get_vertex_client() -> genai.Client:
    """Alias zachowany dla kompatybilności wstecznej."""
    return get_genai_client()


class AsyncTokenBucket:
    def __init__(self, rps: float, capacity: float):
        self.rps = rps
        self.capacity = capacity
        self.tokens = capacity
        self.last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rps)
            self.last = now
            if self.tokens < 1.0:
                wait = (1.0 - self.tokens) / self.rps
                self.tokens -= 1.0
            else:
                wait = 0.0
                self.tokens -= 1.0
        if wait > 0:
            await asyncio.sleep(wait)


LIMITERS = {
    "flash_lite": AsyncTokenBucket(rps=6.0, capacity=8.0),
    "hydrogen_url": AsyncTokenBucket(rps=6.0, capacity=6.0),
    "hydrogen_search": AsyncTokenBucket(rps=4.0, capacity=6.0),
}


def _pick_limiter(model: str, use_google_search: bool) -> AsyncTokenBucket:
    if "flash-lite" in model:
        return LIMITERS["flash_lite"]
    if use_google_search:
        return LIMITERS["hydrogen_search"]
    return LIMITERS["hydrogen_url"]


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    code = getattr(exc, "code", None)
    if code in {429, 500, 502, 503, 504}:
        return True
    err_str = str(exc)
    return "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "Resource exhausted" in err_str


def _extract_json_block(text: str) -> str:
    cleaned = text.strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    return match.group(0) if match else cleaned


def parse_structured_response(response: types.GenerateContentResponse, schema_model: type[T]) -> T:
    parsed_obj = getattr(response, "parsed", None)
    if isinstance(parsed_obj, schema_model):
        return parsed_obj
    if isinstance(parsed_obj, dict):
        return schema_model.model_validate(parsed_obj)
    return schema_model.model_validate_json(_extract_json_block(response.text or ""))


def extract_grounding_urls(response: types.GenerateContentResponse) -> list[str]:
    urls: list[str] = []
    if not response.candidates:
        return urls
    cand = response.candidates[0]

    meta = getattr(cand, "grounding_metadata", None)
    if meta and getattr(meta, "grounding_chunks", None):
        for chunk in meta.grounding_chunks:
            web = getattr(chunk, "web", None)
            if web and getattr(web, "uri", None):
                urls.append(web.uri)

    url_meta = getattr(cand, "url_context_metadata", None)
    if url_meta and getattr(url_meta, "url_metadata", None):
        for item in url_meta.url_metadata:
            retrieved = getattr(item, "retrieved_url", None)
            if retrieved:
                urls.append(retrieved)

    return list(dict.fromkeys(urls))


async def call_gemini_structured_async(
    prompt: str,
    schema_model: type[T],
    *,
    step_name: str = "step",
    model: str = "gemini-4-hydrogen",
    thinking_level: str = "LOW",
    system_instruction: str | None = None,
    use_url_context: bool = False,
    use_google_search: bool = False,
    timeout_seconds: float = 45.0,
    company_id: int | None = None,
) -> tuple[T, list[str]]:
    limiter = _pick_limiter(model, use_google_search)
    client = get_genai_client()
    level_enum = getattr(types.ThinkingLevel, thinking_level.upper())

    max_attempts = 4
    current_url_context = use_url_context

    for attempt in range(1, max_attempts + 1):
        tools: list[types.Tool] = []
        if current_url_context:
            tools.append(types.Tool(url_context=types.UrlContext()))
        if use_google_search:
            tools.append(types.Tool(google_search=types.GoogleSearch()))

        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            thinking_config=types.ThinkingConfig(thinking_level=level_enum),
            response_mime_type="application/json",
            response_schema=schema_model,
            tools=tools or None,
        )

        await limiter.acquire()
        try:
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=config,
                ),
                timeout=timeout_seconds,
            )
            await cost_tracker.track(step_name, model, response, company_id=company_id)
            parsed = parse_structured_response(response, schema_model)
            sources = extract_grounding_urls(response)
            return parsed, sources
        except TimeoutError:
            if current_url_context and use_google_search:
                print(f"[TIMEOUT_FALLBACK] {step_name} przekroczył {timeout_seconds}s. Wyłączam UrlContext, ponawiam przez GoogleSearch...")
                current_url_context = False
                timeout_seconds = max(timeout_seconds, 90.0)
                await asyncio.sleep(1.5)
                continue
            if attempt >= max_attempts:
                raise
            await asyncio.sleep(2.0 + random.uniform(0.5, 1.5))
        except Exception as exc:
            if not _is_transient_error(exc) or attempt >= max_attempts:
                raise
            sleep_s = min(35.0, (2.0 ** attempt) + random.uniform(1.0, 3.0))
            await asyncio.sleep(sleep_s)

    raise RuntimeError("Nieoczekiwane zakończenie pętli retry.")