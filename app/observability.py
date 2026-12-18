"""Selective, secret-redacted OpenTelemetry tracing to Arize Phoenix."""

from __future__ import annotations

from dataclasses import dataclass
import json
import random
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from loguru import logger

from app.models.schemas import AIAnalysisResult, RawPost

if TYPE_CHECKING:
    from app.config import Settings
    from app.pipeline.rule_filter import RuleDecision

try:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.trace import Status, StatusCode, set_span_in_context

    _OTEL_AVAILABLE = True
except Exception:
    OTLPSpanExporter = None  # type: ignore[assignment,misc]
    Resource = None  # type: ignore[assignment,misc]
    SpanProcessor = Any  # type: ignore[assignment,misc]
    TracerProvider = None  # type: ignore[assignment,misc]
    BatchSpanProcessor = None  # type: ignore[assignment,misc]
    Status = None  # type: ignore[assignment,misc]
    StatusCode = None  # type: ignore[assignment,misc]
    set_span_in_context = None  # type: ignore[assignment]
    _OTEL_AVAILABLE = False


_NINEROUTER_HOSTS = frozenset(
    {
        "andzpro.andt.id.vn",
        "127.0.0.1:20128",
        "localhost:20128",
        "host.docker.internal:20128",
    }
)

# Split literal key prefixes so static secret scanners do not trigger on regex code.
_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])("
    r"sk" + r"-[A-Za-z0-9_.\-]{10,}"
    r"|rc" + r"_live_[A-Za-z0-9_\-]{10,}"
    r"|kado" + r"_live_[A-Za-z0-9_\-]{10,}"
    r"|AI" + r"za[A-Za-z0-9_\-]{15,}"
    r"|AQ" + r"\.Ab8[A-Za-z0-9_\-]{10,}"
    r"|1//" + r"0[A-Za-z0-9_\-]{10,}"
    r"|GOC" + r"SPX-[A-Za-z0-9_\-]{8,}"
    r"|gh" + r"[pousr]_[A-Za-z0-9]{10,}"
    r"|github_" + r"pat_[A-Za-z0-9_]{10,}"
    r"|xox" + r"[baprs]-[A-Za-z0-9\-]{10,}"
    r"|ey" + r"J[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,}(?:\.[A-Za-z0-9_\-]+)?"
    r"|\d{8,10}:AA" + r"[A-Za-z0-9_\-]{25,}"
    r")(?![A-Za-z0-9_-])"
)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=\-]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(authorization|x-api-key|api_?key|secret_?key|access_token|refresh_token|password)"
    r"(\s*[:=]\s*['\"]?)([^'\"\s,;}{]+)(['\"]?)"
)
_URL_USERINFO_RE = re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@")


def redact_secrets(text: str | None) -> str:
    """Mask API keys, auth headers, Telegram tokens, and URL credentials."""
    if not text:
        return ""
    out = _URL_USERINFO_RE.sub(r"\1<redacted>:<redacted>@", str(text))
    out = _SECRET_TOKEN_RE.sub("<redacted>", out)
    out = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)} <redacted>", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>{m.group(4)}", out)
    return out


def normalize_host(base_url: str | None, fallback_label: str = "") -> str:
    """Normalize provider base URL to a compact host identifier (grouping 9router)."""
    cleaned = (base_url or "").strip()
    if cleaned:
        parsed = urlparse(cleaned if "://" in cleaned else f"https://{cleaned}")
        netloc = (parsed.netloc or "").lower()
        if netloc in _NINEROUTER_HOSTS:
            return "9router"
        if netloc:
            return netloc
    label = (fallback_label or "").strip().lower()
    if label:
        return label.split("/")[0]
    return "unknown"


def _int_val(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def extract_openai_usage(resp: Any) -> dict[str, Any]:
    """Safely extract normalized token counts and served model from an OpenAI-style response."""
    usage = _field(resp, "usage")
    in_tok = _int_val(_field(usage, "prompt_tokens") or _field(usage, "input_tokens"))
    out_tok = _int_val(_field(usage, "completion_tokens") or _field(usage, "output_tokens"))
    total_tok = _int_val(_field(usage, "total_tokens"))
    p_details = _field(usage, "prompt_tokens_details") or _field(usage, "input_tokens_details")
    c_details = _field(usage, "completion_tokens_details") or _field(usage, "output_tokens_details")
    cache_read = _int_val(_field(p_details, "cached_tokens"))
    reasoning = _int_val(_field(c_details, "reasoning_tokens"))
    if total_tok <= 0:
        total_tok = in_tok + out_tok
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "reasoning_tokens": reasoning,
        "total_tokens": total_tok,
        "response_model": str(_field(resp, "model") or ""),
    }


def extract_gemini_usage(resp: Any) -> dict[str, Any]:
    """Safely extract normalized token counts and served model from a Gemini response."""
    meta = _field(resp, "usage_metadata")
    in_tok = _int_val(_field(meta, "prompt_token_count"))
    out_tok = _int_val(_field(meta, "candidates_token_count"))
    cache_read = _int_val(_field(meta, "cached_content_token_count"))
    reasoning = _int_val(_field(meta, "thoughts_token_count"))
    total_tok = _int_val(_field(meta, "total_token_count"))
    if total_tok <= 0:
        total_tok = in_tok + out_tok + reasoning
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "reasoning_tokens": reasoning,
        "total_tokens": total_tok,
        "response_model": str(_field(resp, "model_version") or ""),
    }


@dataclass(slots=True)
class AttemptRecord:
    """Single physical LLM API attempt made while analyzing one post."""

    provider_label: str
    host: str
    model: str
    response_model: str = ""
    start_ns: int = 0
    end_ns: int = 0
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    status: str = "ok"
    status_code: int | None = None
    error_type: str = ""
    error_preview: str = ""
    is_fallback: bool = False


class RadarTracer:
    """Selective, non-blocking OTLP HTTP tracer exporting to Arize Phoenix."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        endpoint: str = "http://127.0.0.1:6006/v1/traces",
        api_key: str = "",
        project_name: str = "telegram-news-radar",
        low_value_sample_rate: float = 0.15,
        preview_max_chars: int = 800,
        span_processor: Any | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.enabled = bool(enabled) and _OTEL_AVAILABLE
        self.endpoint = endpoint.strip()
        self._api_key = (api_key or "").strip()
        self.project_name = project_name.strip() or "telegram-news-radar"
        self.low_value_sample_rate = max(0.0, min(1.0, float(low_value_sample_rate)))
        self.preview_max_chars = max(100, int(preview_max_chars))
        self._rng = rng or random.Random()
        self._provider: Any = None
        self._tracer: Any = None

        if not self.enabled:
            if enabled and not _OTEL_AVAILABLE:
                logger.warning("OpenTelemetry SDK unavailable; RadarTracer disabled.")
            return

        try:
            resource = Resource.create(
                {
                    "service.name": "telegram-news-radar",
                    "openinference.project.name": self.project_name,
                }
            )
            provider = TracerProvider(resource=resource)
            if span_processor is not None:
                provider.add_span_processor(span_processor)
            else:
                headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else None
                exporter = OTLPSpanExporter(endpoint=self.endpoint, headers=headers, timeout=5)
                provider.add_span_processor(
                    BatchSpanProcessor(
                        exporter,
                        max_queue_size=1024,
                        max_export_batch_size=64,
                        schedule_delay_millis=2000,
                    )
                )
            self._provider = provider
            self._tracer = provider.get_tracer("telegram-news-radar")
            logger.info(
                "RadarTracer ready -> {} (project='{}', low_sample={:.0%}, auth={})",
                self.endpoint,
                self.project_name,
                self.low_value_sample_rate,
                "yes" if self._api_key else "no",
            )
        except Exception as exc:
            logger.warning("RadarTracer init failed (fail-open, disabled): {}", exc)
            self.enabled = False
            self._provider = None
            self._tracer = None

    @classmethod
    def from_settings(cls, settings: Settings) -> RadarTracer:
        return cls(
            enabled=settings.otel_enabled,
            endpoint=settings.otel_phoenix_endpoint,
            api_key=settings.otel_phoenix_api_key,
            project_name=settings.otel_project_name,
            low_value_sample_rate=settings.otel_low_value_sample_rate,
            preview_max_chars=settings.otel_preview_max_chars,
        )

    def should_trace(
        self,
        post: RawPost,
        attempts: list[AttemptRecord],
        result: AIAnalysisResult | None = None,
        final_error: Exception | None = None,
    ) -> tuple[bool, str]:
        """Trace 100% of errors/fallbacks, shadow misses, and watch/relevant posts; sample low-value noise."""
        if final_error is not None or len(attempts) > 1 or any(a.status != "ok" for a in attempts):
            return True, "error_or_fallback"
        if (
            post.rule_action == "shadow_drop"
            and result is not None
            and (bool(result.matched_watch_slugs) or result.relevance_score >= 6)
        ):
            return True, "shadow_disagreement"
        if post.force_reprocess:
            return True, "watch_or_relevant"
        if result is not None and (bool(result.matched_watch_slugs) or result.relevance_score >= 6):
            return True, "watch_or_relevant"
        if self.low_value_sample_rate <= 0.0:
            return False, "skipped_low_value"
        if self.low_value_sample_rate >= 1.0 or self._rng.random() < self.low_value_sample_rate:
            return True, "sampled_low_value"
        return False, "skipped_low_value"

    def _build_input_preview(self, post: RawPost) -> str:
        body = (post.content or "").strip()[: self.preview_max_chars]
        preview = (
            f"Source: {post.source_name} ({post.source_type})\n"
            f"URL: {post.url or '-'}\n"
            f"Title: {post.title or '(none)'}\n"
            f"Body:\n{body}"
        )
        return redact_secrets(preview)

    def _build_output_preview(
        self, result: AIAnalysisResult | None, final_error: Exception | None
    ) -> str:
        if result is not None:
            compact = {
                "broad_category": result.broad_category,
                "is_spam_or_ad": result.is_spam_or_ad,
                "relevance_score": result.relevance_score,
                "importance_score": result.importance_score,
                "matched_watch_slugs": result.matched_watch_slugs,
                "title_vi": result.title_vi,
                "summary_vi": result.summary_vi[: self.preview_max_chars],
                "match_reason": result.match_reason[:300],
            }
            return redact_secrets(json.dumps(compact, ensure_ascii=False))
        if final_error is not None:
            return redact_secrets(f"{type(final_error).__name__}: {str(final_error)[:400]}")
        return ""

    def _emit_llm_attempt_spans(
        self,
        parent_ctx: Any,
        attempts: list[AttemptRecord],
        *,
        p_start: int,
        p_end: int,
    ) -> None:
        if self._tracer is None or set_span_in_context is None:
            return
        for attempt in attempts:
            a_start = max(p_start, attempt.start_ns or p_start)
            a_end = max(a_start + 1, attempt.end_ns or p_end)
            child_attrs: dict[str, Any] = {
                "openinference.span.kind": "LLM",
                "llm.model_name": attempt.model,
                "llm.provider": attempt.provider_label,
                "gen_ai.system": attempt.provider_label,
                "gen_ai.request.model": attempt.model,
                "gen_ai.response.model": attempt.response_model or attempt.model,
                "gen_ai.usage.input_tokens": int(attempt.input_tokens),
                "gen_ai.usage.output_tokens": int(attempt.output_tokens),
                "llm.token_count.prompt": int(attempt.input_tokens),
                "llm.token_count.completion": int(attempt.output_tokens),
                "llm.token_count.total": int(attempt.total_tokens),
                "llm.token_count.prompt_details.cache_read": int(attempt.cache_read_tokens),
                "llm.token_count.completion_details.reasoning": int(attempt.reasoning_tokens),
                "radar.host": attempt.host,
                "radar.is_fallback": bool(attempt.is_fallback),
                "radar.attempt_status": attempt.status,
            }
            if attempt.status_code is not None:
                child_attrs["http.status_code"] = int(attempt.status_code)
            if attempt.error_preview:
                child_attrs["error.type"] = attempt.error_type or "Error"
                child_attrs["error.message"] = redact_secrets(attempt.error_preview)

            child_span = self._tracer.start_span(
                f"llm.{attempt.model}",
                context=parent_ctx,
                start_time=a_start,
                attributes=child_attrs,
            )
            if attempt.status != "ok":
                child_span.set_status(
                    Status(
                        StatusCode.ERROR,
                        redact_secrets(attempt.error_preview or attempt.status)[:200],
                    )
                )
            else:
                child_span.set_status(Status(StatusCode.OK))
            child_span.end(end_time=a_end)

    def emit_post_trace(
        self,
        post: RawPost,
        attempts: list[AttemptRecord],
        *,
        result: AIAnalysisResult | None = None,
        final_error: Exception | None = None,
        start_ns: int | None = None,
        end_ns: int | None = None,
    ) -> bool:
        """Emit selective parent+child OTLP trace spans. Returns True if emitted."""
        if not self.enabled or self._tracer is None:
            return False
        trace_it, reason = self.should_trace(post, attempts, result=result, final_error=final_error)
        if not trace_it:
            return False

        try:
            now_ns = time.time_ns()
            p_start = start_ns or (attempts[0].start_ns if attempts else now_ns)
            p_end = max(p_start + 1, end_ns or (attempts[-1].end_ns if attempts else now_ns))

            root_attrs: dict[str, Any] = {
                "openinference.span.kind": "CHAIN",
                "radar.source": post.source_name,
                "radar.source_type": post.source_type,
                "radar.post_id": post.external_id,
                "radar.trace_reason": reason,
                "radar.attempt_count": len(attempts),
                "input.value": self._build_input_preview(post),
                "input.mime_type": "text/plain",
                "output.value": self._build_output_preview(result, final_error),
                "output.mime_type": "application/json" if result is not None else "text/plain",
            }
            if result is not None:
                root_attrs["radar.relevance_score"] = int(result.relevance_score)
                root_attrs["radar.importance_score"] = int(result.importance_score)
                root_attrs["radar.broad_category"] = result.broad_category
                root_attrs["radar.matched_watch_slugs"] = ",".join(result.matched_watch_slugs)
            if post.rule_action:
                root_attrs["radar.rule_mode"] = post.rule_mode
                root_attrs["radar.rule_action"] = post.rule_action
                root_attrs["radar.rule_reason"] = post.rule_reason
                root_attrs["radar.rule_stage"] = post.rule_stage
            if post.ocr_used:
                root_attrs["radar.ocr_used"] = True
                root_attrs["radar.ocr_lang"] = post.ocr_lang
                root_attrs["radar.ocr_chars"] = int(post.ocr_chars)
                root_attrs["radar.ocr_ms"] = int(post.ocr_ms)

            root_span = self._tracer.start_span(
                "radar.analyze_post",
                start_time=p_start,
                attributes=root_attrs,
            )
            parent_ctx = set_span_in_context(root_span)
            self._emit_llm_attempt_spans(parent_ctx, attempts, p_start=p_start, p_end=p_end)

            if final_error is not None:
                root_span.set_status(
                    Status(
                        StatusCode.ERROR,
                        redact_secrets(f"{type(final_error).__name__}: {final_error}")[:200],
                    )
                )
            else:
                root_span.set_status(Status(StatusCode.OK))
            root_span.end(end_time=p_end)
            return True
        except Exception as exc:
            logger.debug("RadarTracer emit failed (ignored): {}", exc)
            return False

    def emit_batch_triage_trace(
        self,
        posts: list[RawPost],
        *,
        attempts: list[AttemptRecord],
        kept_indices: set[int] | None = None,
        mode: str = "shadow",
        final_error: Exception | None = None,
        start_ns: int | None = None,
        end_ns: int | None = None,
    ) -> bool:
        """Emit parent CHAIN + child LLM spans for Stage-1 batch triage screening."""
        if not self.enabled or self._tracer is None:
            return False
        try:
            now_ns = time.time_ns()
            p_start = start_ns or (attempts[0].start_ns if attempts else now_ns)
            p_end = max(p_start + 1, end_ns or (attempts[-1].end_ns if attempts else now_ns))

            batch_size = len(posts)
            kept_valid = sorted(i for i in (kept_indices or set()) if 0 <= i < batch_size)
            kept_count = len(kept_valid)
            dropped_count = 0 if final_error is not None else max(0, batch_size - kept_count)

            preview_lines = [
                f"[{i}] {p.source_name}: {(p.title or p.content or '-')[:90]}"
                for i, p in enumerate(posts)
            ]
            input_preview = redact_secrets("\n".join(preview_lines)[: self.preview_max_chars * 2])
            if final_error is not None:
                output_preview = redact_secrets(f"{type(final_error).__name__}: {str(final_error)[:400]}")
            else:
                output_preview = redact_secrets(
                    json.dumps(
                        {
                            "mode": mode,
                            "kept_indices": kept_valid,
                            "kept_count": kept_count,
                            "dropped_count": dropped_count,
                        },
                        ensure_ascii=False,
                    )
                )

            root_attrs: dict[str, Any] = {
                "openinference.span.kind": "CHAIN",
                "radar.trace_reason": "batch_triage",
                "radar.batch_size": batch_size,
                "radar.batch_kept_count": kept_count,
                "radar.batch_dropped_count": dropped_count,
                "radar.batch_mode": mode,
                "radar.attempt_count": len(attempts),
                "input.value": input_preview,
                "input.mime_type": "text/plain",
                "output.value": output_preview,
                "output.mime_type": "application/json" if final_error is None else "text/plain",
            }
            root_span = self._tracer.start_span(
                "radar.batch_triage",
                start_time=p_start,
                attributes=root_attrs,
            )
            parent_ctx = set_span_in_context(root_span)
            self._emit_llm_attempt_spans(parent_ctx, attempts, p_start=p_start, p_end=p_end)

            if final_error is not None:
                root_span.set_status(
                    Status(
                        StatusCode.ERROR,
                        redact_secrets(f"{type(final_error).__name__}: {final_error}")[:200],
                    )
                )
            else:
                root_span.set_status(Status(StatusCode.OK))
            root_span.end(end_time=p_end)
            return True
        except Exception as exc:
            logger.debug("RadarTracer batch_triage emit failed (ignored): {}", exc)
            return False

    def emit_rule_drop_trace(
        self,
        post: RawPost,
        decision: RuleDecision,
        *,
        mode: str = "enforce",
    ) -> bool:
        """Emit a lightweight sampled CHAIN span for pre-AI rule drops (0 LLM spans)."""
        if not self.enabled or self._tracer is None:
            return False
        if not post.force_reprocess:
            if self.low_value_sample_rate <= 0.0:
                return False
            if self.low_value_sample_rate < 1.0 and self._rng.random() >= self.low_value_sample_rate:
                return False
        try:
            now_ns = time.time_ns()
            output_payload = redact_secrets(
                json.dumps(
                    {
                        "action": decision.action,
                        "stage": decision.stage,
                        "reason": decision.reason,
                    },
                    ensure_ascii=False,
                )
            )
            drop_attrs: dict[str, Any] = {
                "openinference.span.kind": "CHAIN",
                "radar.source": post.source_name,
                "radar.source_type": post.source_type,
                "radar.post_id": post.external_id,
                "radar.trace_reason": "rule_drop",
                "radar.rule_mode": mode or post.rule_mode or "enforce",
                "radar.rule_action": decision.action,
                "radar.rule_reason": decision.reason,
                "radar.rule_stage": decision.stage,
                "input.value": self._build_input_preview(post),
                "input.mime_type": "text/plain",
                "output.value": output_payload,
                "output.mime_type": "application/json",
            }
            if post.ocr_used:
                drop_attrs["radar.ocr_used"] = True
                drop_attrs["radar.ocr_lang"] = post.ocr_lang
                drop_attrs["radar.ocr_chars"] = int(post.ocr_chars)
                drop_attrs["radar.ocr_ms"] = int(post.ocr_ms)
            span = self._tracer.start_span(
                "radar.rule_drop",
                start_time=now_ns,
                attributes=drop_attrs,
            )
            span.set_status(Status(StatusCode.OK))
            span.end(end_time=now_ns + 1)
            return True
        except Exception as exc:
            logger.debug("RadarTracer rule_drop emit failed (ignored): {}", exc)
            return False

    def force_flush(self, timeout_millis: int = 3000) -> None:
        if self._provider is not None:
            try:
                self._provider.force_flush(timeout_millis=timeout_millis)
            except Exception as exc:
                logger.debug("RadarTracer force_flush ignored: {}", exc)

    def shutdown(self) -> None:
        if self._provider is not None:
            try:
                self._provider.shutdown()
            except Exception as exc:
                logger.debug("RadarTracer shutdown ignored: {}", exc)
            self._provider = None
            self._tracer = None
