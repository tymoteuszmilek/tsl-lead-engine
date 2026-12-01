import asyncio
import threading
from dataclasses import dataclass, field
from typing import Any

from psycopg.types.json import Jsonb
from db.connection import get_conn

MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.30, "cached_input": 0.03, "output": 2.50},
    "gemini-4-hydrogen": {"input": 1.50, "cached_input": 0.075, "output": 7.50},
    "gemini-4-carbon": {"input": 2.00, "cached_input": 0.10, "output": 10.00},
    "gemini-3.5-transcribe": {"input": 0.50, "cached_input": 0.05, "output": 2.00},
}
GOOGLE_SEARCH_PRICE_PER_QUERY = 0.014

_ENSURED = False
_ENSURE_LOCK = threading.Lock()


def ensure_usage_table() -> None:
    global _ENSURED
    if _ENSURED:
        return
    with _ENSURE_LOCK:
        if _ENSURED:
            return
        with get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_logs (
                    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    source TEXT NOT NULL,
                    model TEXT NOT NULL,
                    company_id BIGINT REFERENCES companies(id) ON DELETE SET NULL,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    search_queries INTEGER NOT NULL DEFAULT 0,
                    audio_seconds NUMERIC(8, 2) NOT NULL DEFAULT 0,
                    cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
                    meta_json JSONB NOT NULL DEFAULT '{}'::jsonb
                );
                CREATE INDEX IF NOT EXISTS idx_usage_logs_created ON usage_logs (created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_usage_logs_source ON usage_logs (source);
                """
            )
        _ENSURED = True


def get_today_spend_usd() -> float:
    ensure_usage_table()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM usage_logs WHERE created_at >= date_trunc('day', NOW())"
        ).fetchone()
    return float(row["total"] or 0.0)


class BudgetExceededError(RuntimeError):
    pass


@dataclass
class StepStats:
    calls: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    search_queries: int = 0
    token_cost_usd: float = 0.0


@dataclass
class CostTracker:
    max_session_usd: float = 5.0
    max_search_queries: int = 150
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _sync_lock: threading.Lock = field(default_factory=threading.Lock)
    stats: dict[str, StepStats] = field(default_factory=dict)

    def reset_session(self, max_usd: float = 6.0, max_search: int = 350) -> None:
        with self._sync_lock:
            self.stats.clear()
            self.max_session_usd = max_usd
            self.max_search_queries = max_search

    @property
    def total_token_cost_usd(self) -> float:
        return sum(s.token_cost_usd for s in self.stats.values())

    @property
    def total_search_queries(self) -> int:
        return sum(s.search_queries for s in self.stats.values())

    def _extract_usage(self, model: str, response: Any) -> tuple[int, int, int, int, float]:
        meta = getattr(response, "usage_metadata", None)
        prompt_tok = (getattr(meta, "prompt_token_count", 0) or 0) if meta else 0
        tool_tok = (getattr(meta, "tool_use_prompt_token_count", 0) or 0) if meta else 0
        cached_tok = (getattr(meta, "cached_content_token_count", 0) or 0) if meta else 0
        cand_tok = (getattr(meta, "candidates_token_count", 0) or 0) if meta else 0
        thought_tok = (getattr(meta, "thoughts_token_count", 0) or 0) if meta else 0

        total_in = prompt_tok + tool_tok
        uncached_in = max(0, total_in - cached_tok)
        total_out = cand_tok + thought_tok

        search_queries = 0
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            g_meta = getattr(candidates[0], "grounding_metadata", None)
            if g_meta:
                search_queries = len(getattr(g_meta, "web_search_queries", None) or [])

        pricing = MODEL_PRICING_PER_1M.get(
            model, {"input": 1.50, "cached_input": 0.075, "output": 7.50}
        )
        tok_cost = (
            (uncached_in / 1_000_000) * pricing["input"]
            + (cached_tok / 1_000_000) * pricing["cached_input"]
            + (total_out / 1_000_000) * pricing["output"]
        )
        return uncached_in, cached_tok, total_out, search_queries, tok_cost

    def _persist_usage(
        self,
        source: str,
        model: str,
        company_id: int | None,
        uncached_in: int,
        cached_tok: int,
        total_out: int,
        search_queries: int,
        audio_seconds: float,
        cost_usd: float,
        meta: dict | None = None,
    ) -> None:
        try:
            ensure_usage_table()
            with get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO usage_logs (
                        source, model, company_id, input_tokens, cached_tokens,
                        output_tokens, search_queries, audio_seconds, cost_usd, meta_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        source,
                        model,
                        company_id,
                        uncached_in,
                        cached_tok,
                        total_out,
                        search_queries,
                        round(audio_seconds, 2),
                        round(cost_usd, 6),
                        Jsonb(meta or {}),
                    ),
                )
        except Exception as e:
            print(f"[COST_WARN] Błąd zapisu kosztu do PostgreSQL: {e}")

    async def track(
        self,
        step_name: str,
        model: str,
        response: Any,
        *,
        company_id: int | None = None,
        audio_seconds: float = 0.0,
    ) -> None:
        uncached_in, cached_tok, total_out, search_queries, tok_cost = self._extract_usage(model, response)

        await asyncio.to_thread(
            self._persist_usage,
            step_name,
            model,
            company_id,
            uncached_in,
            cached_tok,
            total_out,
            search_queries,
            audio_seconds,
            tok_cost,
            None,
        )

        async with self._lock:
            key = f"{step_name} ({model})"
            rec = self.stats.setdefault(key, StepStats())
            rec.calls += 1
            rec.input_tokens += uncached_in
            rec.cached_tokens += cached_tok
            rec.output_tokens += total_out
            rec.search_queries += search_queries
            rec.token_cost_usd += tok_cost

            if self.total_token_cost_usd > self.max_session_usd:
                raise BudgetExceededError(f"Przekroczono limit tokenów ${self.max_session_usd:.2f} USD!")
            if self.total_search_queries > self.max_search_queries:
                raise BudgetExceededError(
                    f"Przekroczono limit zapytań Google Search ({self.max_search_queries} szt.)!"
                )

    def track_sync(
        self,
        step_name: str,
        model: str,
        response: Any,
        *,
        company_id: int | None = None,
        audio_seconds: float = 0.0,
    ) -> None:
        uncached_in, cached_tok, total_out, search_queries, tok_cost = self._extract_usage(model, response)
        self._persist_usage(
            step_name,
            model,
            company_id,
            uncached_in,
            cached_tok,
            total_out,
            search_queries,
            audio_seconds,
            tok_cost,
            None,
        )
        with self._sync_lock:
            key = f"{step_name} ({model})"
            rec = self.stats.setdefault(key, StepStats())
            rec.calls += 1
            rec.input_tokens += uncached_in
            rec.cached_tokens += cached_tok
            rec.output_tokens += total_out
            rec.search_queries += search_queries
            rec.token_cost_usd += tok_cost

    def log_external_cost(
        self,
        source: str,
        model: str,
        cost_usd: float,
        *,
        company_id: int | None = None,
        meta: dict | None = None,
    ) -> None:
        self._persist_usage(
            source, model, company_id, 0, 0, 0, 0, 0.0, float(cost_usd or 0.0), meta
        )

    def print_summary(self) -> None:
        print("\n" + "=" * 92)
        print("KOSZTY SESJI VERTEX AI (global endpoint)")
        print("=" * 92)
        for label, s in self.stats.items():
            avg_q = (s.search_queries / s.calls) if s.calls else 0.0
            print(
                f"{label:<40} | calls={s.calls:<3} | in={s.input_tokens:<7} (cache={s.cached_tokens:<5}) "
                f"| out+think={s.output_tokens:<6} | search_q={s.search_queries:<3} ({avg_q:.1f}/call) "
                f"| tok=${s.token_cost_usd:.5f}"
            )
        pot_search = self.total_search_queries * GOOGLE_SEARCH_PRICE_PER_QUERY
        print("=" * 92)
        print("KOSZTY SESJI GEMINI / VERTEX AI")
        print(f"Koszt tokenów: ${self.total_token_cost_usd:.5f} USD")
        print(
            f"Zapytania Google Search: {self.total_search_queries} szt. "
            f"(szacunkowy koszt poza darmową pulą = ${pot_search:.4f} USD)"
        )
        print("=" * 92)


cost_tracker = CostTracker()