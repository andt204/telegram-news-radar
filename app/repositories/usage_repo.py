"""Repository for LLM API usage ledger and daily budget enforcement."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.models.database import Database
from app.observability import redact_secrets
from app.time_utils import now_utc7

if TYPE_CHECKING:
    from app.config import Settings
    from app.repositories.settings_repo import SettingsRepository


SETTING_BUDGET_MODE = "budget_mode"
SETTING_BUDGET_TOKEN_LIMIT = "budget_daily_token_limit"
SETTING_BUDGET_REQUEST_LIMIT = "budget_daily_request_limit"
SETTING_BUDGET_BYPASS_DAY = "budget_bypass_day"

VALID_BUDGET_MODES = frozenset({"block", "warn", "off"})


def today_utc7_str() -> str:
    """Return today's YYYY-MM-DD date string in UTC+7."""
    return now_utc7().strftime("%Y-%m-%d")


class UsageRepository:
    """Persists per-call LLM telemetry and evaluates daily token/request budgets."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def record_call(
        self,
        *,
        source_name: str = "",
        post_external_id: str = "",
        provider_label: str = "",
        host: str = "",
        model: str = "",
        response_model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        reasoning_tokens: int = 0,
        total_tokens: int = 0,
        duration_ms: int = 0,
        status: str = "ok",
        status_code: int | None = None,
        error_type: str = "",
        error_preview: str = "",
        relevance_score: int | None = None,
        matched_watch_count: int = 0,
        is_fallback: bool = False,
        created_at: str | None = None,
        day_local: str | None = None,
    ) -> None:
        now = now_utc7()
        ts_iso = created_at or now.isoformat()
        day = day_local or ts_iso[:10]
        in_tok = max(0, int(input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        cr_tok = max(0, int(cache_read_tokens or 0))
        rs_tok = max(0, int(reasoning_tokens or 0))
        tot_tok = max(0, int(total_tokens or 0)) or (in_tok + out_tok)
        clean_err = redact_secrets(error_preview)[:240] if error_preview else ""

        await self.db.conn.execute(
            """
            INSERT INTO llm_usage (
                created_at, day_local, source_name, post_external_id, provider_label,
                host, model, response_model, input_tokens, output_tokens,
                cache_read_tokens, reasoning_tokens, total_tokens, duration_ms,
                status, status_code, error_type, error_preview,
                relevance_score, matched_watch_count, is_fallback
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts_iso,
                day,
                source_name,
                post_external_id,
                provider_label,
                host,
                model,
                response_model,
                in_tok,
                out_tok,
                cr_tok,
                rs_tok,
                tot_tok,
                max(0, int(duration_ms or 0)),
                status,
                status_code,
                error_type,
                clean_err,
                relevance_score,
                max(0, int(matched_watch_count or 0)),
                1 if is_fallback else 0,
            ),
        )
        await self.db.conn.commit()

    async def get_daily_summary(self, day_local: str | None = None) -> dict[str, Any]:
        target_day = day_local or today_utc7_str()
        cur = await self.db.conn.execute(
            """
            SELECT
                COUNT(*) AS requests,
                COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS ok_requests,
                COALESCE(SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END), 0) AS error_requests,
                COALESCE(SUM(CASE WHEN status = 'rate_limit' THEN 1 ELSE 0 END), 0) AS rate_limit_requests,
                COALESCE(SUM(CASE WHEN is_fallback = 1 THEN 1 ELSE 0 END), 0) AS fallback_requests,
                COALESCE(SUM(input_tokens), 0) AS input_tokens,
                COALESCE(SUM(output_tokens), 0) AS output_tokens,
                COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens,
                COALESCE(AVG(duration_ms), 0) AS avg_duration_ms
            FROM llm_usage
            WHERE day_local = ?
            """,
            (target_day,),
        )
        tot = await cur.fetchone()

        cur_host = await self.db.conn.execute(
            """
            SELECT
                host,
                COUNT(*) AS requests,
                COALESCE(SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END), 0) AS ok_requests,
                COALESCE(SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END), 0) AS error_requests,
                COALESCE(SUM(CASE WHEN status = 'rate_limit' THEN 1 ELSE 0 END), 0) AS rate_limit_requests,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM llm_usage
            WHERE day_local = ?
            GROUP BY host
            ORDER BY requests DESC, total_tokens DESC
            """,
            (target_day,),
        )
        by_host = [dict(r) for r in await cur_host.fetchall()]

        cur_model = await self.db.conn.execute(
            """
            SELECT
                model,
                host,
                COUNT(*) AS requests,
                COALESCE(SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END), 0) AS error_requests,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM llm_usage
            WHERE day_local = ?
            GROUP BY model, host
            ORDER BY total_tokens DESC, requests DESC
            LIMIT 10
            """,
            (target_day,),
        )
        by_model = [dict(r) for r in await cur_model.fetchall()]

        assert tot is not None
        return {
            "day_local": target_day,
            "requests": int(tot["requests"] or 0),
            "ok_requests": int(tot["ok_requests"] or 0),
            "error_requests": int(tot["error_requests"] or 0),
            "rate_limit_requests": int(tot["rate_limit_requests"] or 0),
            "fallback_requests": int(tot["fallback_requests"] or 0),
            "input_tokens": int(tot["input_tokens"] or 0),
            "output_tokens": int(tot["output_tokens"] or 0),
            "cache_read_tokens": int(tot["cache_read_tokens"] or 0),
            "reasoning_tokens": int(tot["reasoning_tokens"] or 0),
            "total_tokens": int(tot["total_tokens"] or 0),
            "avg_duration_ms": int(round(float(tot["avg_duration_ms"] or 0.0))),
            "by_host": by_host,
            "by_model": by_model,
        }

    async def get_recent_calls(self, limit: int = 10) -> list[dict[str, Any]]:
        n = max(1, min(30, int(limit or 10)))
        cur = await self.db.conn.execute(
            """
            SELECT
                created_at, day_local, source_name, provider_label, host, model,
                response_model, input_tokens, output_tokens, total_tokens,
                duration_ms, status, status_code, error_type, error_preview,
                relevance_score, is_fallback
            FROM llm_usage
            ORDER BY id DESC
            LIMIT ?
            """,
            (n,),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def reset_day(self, day_local: str | None = None) -> int:
        target_day = day_local or today_utc7_str()
        cur = await self.db.conn.execute(
            "DELETE FROM llm_usage WHERE day_local = ?",
            (target_day,),
        )
        await self.db.conn.commit()
        return int(cur.rowcount or 0)

    async def get_effective_budget(
        self,
        settings: Settings,
        settings_repo: SettingsRepository | None = None,
    ) -> dict[str, Any]:
        mode = settings.ai_budget_mode
        token_limit = settings.ai_daily_token_limit
        request_limit = settings.ai_daily_request_limit
        bypass_day = ""

        if settings_repo is not None:
            raw_mode = (await settings_repo.get_setting(SETTING_BUDGET_MODE, "")).strip().lower()
            if raw_mode in VALID_BUDGET_MODES:
                mode = raw_mode  # type: ignore[assignment]

            raw_tok = (await settings_repo.get_setting(SETTING_BUDGET_TOKEN_LIMIT, "")).strip()
            if raw_tok:
                try:
                    token_limit = max(0, int(raw_tok))
                except ValueError:
                    pass

            raw_req = (await settings_repo.get_setting(SETTING_BUDGET_REQUEST_LIMIT, "")).strip()
            if raw_req:
                try:
                    request_limit = max(0, int(raw_req))
                except ValueError:
                    pass

            bypass_day = (await settings_repo.get_setting(SETTING_BUDGET_BYPASS_DAY, "")).strip()

        return {
            "mode": mode,
            "daily_token_limit": token_limit,
            "daily_request_limit": request_limit,
            "warn_ratio": settings.ai_budget_warn_ratio,
            "bypass_day": bypass_day,
        }

    async def check_budget_gate(
        self,
        settings: Settings,
        settings_repo: SettingsRepository | None = None,
        *,
        day_local: str | None = None,
    ) -> tuple[str, str]:
        """Return ('allow'|'warn'|'block', reason) for today's UTC+7 usage."""
        cfg = await self.get_effective_budget(settings, settings_repo)
        mode = cfg["mode"]
        if mode == "off":
            return "allow", ""

        today = day_local or today_utc7_str()
        if cfg["bypass_day"] == today:
            return "allow", ""

        summary = await self.get_daily_summary(today)
        warn_ratio = max(0.0, min(1.0, float(cfg["warn_ratio"])))

        breaches: list[str] = []
        warnings: list[str] = []

        tok_lim = int(cfg["daily_token_limit"])
        if tok_lim > 0:
            used_tok = summary["total_tokens"]
            if used_tok >= tok_lim:
                breaches.append(f"Token: {used_tok:,} / {tok_lim:,}")
            elif warn_ratio > 0 and used_tok >= tok_lim * warn_ratio:
                pct = int(round((used_tok / tok_lim) * 100))
                warnings.append(f"Token {pct}% ({used_tok:,}/{tok_lim:,})")

        req_lim = int(cfg["daily_request_limit"])
        if req_lim > 0:
            used_req = summary["requests"]
            if used_req >= req_lim:
                breaches.append(f"Request: {used_req:,} / {req_lim:,}")
            elif warn_ratio > 0 and used_req >= req_lim * warn_ratio:
                pct = int(round((used_req / req_lim) * 100))
                warnings.append(f"Request {pct}% ({used_req:,}/{req_lim:,})")

        if breaches:
            joined = "; ".join(breaches)
            if mode == "block":
                return (
                    "block",
                    f"Đã chạm hạn mức AI hôm nay ({today}): {joined}. "
                    "Dùng /budget resume để mở khóa tạm hết hôm nay hoặc /budget set để tăng ngưỡng.",
                )
            return "warn", f"[Radar AI Budget Warn] Vượt ngưỡng ({today}): {joined}"

        if warnings:
            return "warn", f"[Radar AI Budget Warn] Gần chạm ngưỡng ({today}): {'; '.join(warnings)}"

        return "allow", ""
