"""Async worker consuming RawPosts from the queue through dedup, AI, and delivery."""

import asyncio
import html
from pathlib import Path
from typing import Protocol

import httpx
from loguru import logger

from app.collectors.content_extractor import maybe_enrich_full_text
from app.models.schemas import AIAnalysisResult, RawPost, RuleMode, WatchItemRecord
from app.observability import RadarTracer
from app.pipeline.ai_processor import AIAnalyzerProtocol, BudgetExceededError
from app.pipeline.deduplicator import check_post_filter
from app.pipeline.router import decide_routing, is_open_preferred_source_topic
from app.pipeline.rule_filter import evaluate_rule_filter
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.watch_repo import WatchRepository


class PublisherProtocol(Protocol):
    """Interface for Telegram topic message publishing."""

    async def publish_post(
        self,
        *,
        post_id: int,
        raw_post: RawPost,
        analysis: AIAnalysisResult,
        matched_watches: list[WatchItemRecord],
        thread_ids: list[int | None],
        is_watch_hit: bool,
    ) -> int:
        """Send formatted post to target threads and return count of successful sends."""
        ...


class PipelineWorker:
    """Drains RawPosts from asyncio.Queue, analyzes with AI, and routes delivery."""

    def __init__(
        self,
        *,
        queue: asyncio.Queue[RawPost],
        post_repo: PostRepository,
        watch_repo: WatchRepository,
        settings_repo: SettingsRepository,
        ai_processor: AIAnalyzerProtocol,
        publisher: PublisherProtocol,
        tmp_media_dir: str = "data/tmp_media",
        http_client: httpx.AsyncClient | None = None,
        tracer: RadarTracer | None = None,
        default_rule_mode: RuleMode = "shadow",
    ) -> None:
        self.queue = queue
        self.post_repo = post_repo
        self.watch_repo = watch_repo
        self.settings_repo = settings_repo
        self.ai_processor = ai_processor
        self.publisher = publisher
        self.tmp_media_dir = Path(tmp_media_dir).resolve()
        self._http_client = http_client
        self.tracer = tracer
        self.default_rule_mode: RuleMode = default_rule_mode

    async def run(self, worker_id: int = 1) -> None:
        """Continuously process queued RawPost items until cancelled."""
        logger.info("Pipeline worker #{} started", worker_id)
        try:
            while True:
                raw_post = await self.queue.get()
                try:
                    await self.process_single_post(raw_post)
                except Exception as exc:
                    logger.exception(
                        "Worker #{} failed processing post {} from {}: {}",
                        worker_id,
                        raw_post.external_id,
                        raw_post.source_name,
                        exc,
                    )
                finally:
                    self.queue.task_done()
        except asyncio.CancelledError:
            logger.info("Pipeline worker #{} stopped", worker_id)
            raise

    async def process_single_post(self, raw_post: RawPost) -> str:
        """Process one RawPost end-to-end and return resulting delivery status."""
        try:
            if not raw_post.force_reprocess and await self.post_repo.is_seen(
                raw_post.source_id, raw_post.external_id
            ):
                return "duplicate_id"

            blocked = await self.settings_repo.list_blocked_keywords()
            recent = (
                []
                if raw_post.force_reprocess
                else await self.post_repo.get_recent_for_dedup(hours=48)
            )
            dedup = check_post_filter(raw_post, blocked, recent)

            if not dedup.passed:
                await self.post_repo.save_post(
                    source_id=raw_post.source_id,
                    external_id=raw_post.external_id,
                    raw_url=raw_post.url,
                    canonical_url=dedup.canonical_url,
                    title_hash=dedup.title_hash,
                    raw_title=dedup.clean_title,
                    title_vi="",
                    summary_vi="",
                    broad_category="Other",
                    matched_watch_slugs=[],
                    relevance_score=0,
                    importance_score=0,
                    delivery_status="dropped",
                    upsert=raw_post.force_reprocess,
                )
                logger.debug(
                    "Dropped '{}' from {}: {}",
                    dedup.clean_title[:60],
                    raw_post.source_name,
                    dedup.reason,
                )
                if raw_post.notify_chat_id and hasattr(self.publisher, "notify_admin"):
                    await self.publisher.notify_admin(  # type: ignore[attr-defined]
                        raw_post.notify_chat_id,
                        f"ℹ️ Bài test từ <b>{html.escape(raw_post.source_name)}</b> bị lọc bỏ ({html.escape(dedup.reason)}).",
                    )
                return "dropped"

            watches = await self.watch_repo.list_watches(("active", "digest_only"))
            watch_by_slug = {w.slug: w for w in watches}
            mode = await self.settings_repo.get_mode()
            category_routes = await self.settings_repo.get_all_topic_threads()
            disabled_categories = await self.settings_repo.get_disabled_categories()
            rule_mode = await self.settings_repo.get_rule_mode(default=self.default_rule_mode)
            allow_sources = await self.settings_repo.list_rule_allow_sources()
            is_open_pref = is_open_preferred_source_topic(
                raw_post.preferred_thread_id,
                watch_by_slug,
                category_routes,
                disabled_categories,
            )

            rule_decision = evaluate_rule_filter(
                post=raw_post,
                watches=watches,
                mode=rule_mode,
                filter_mode=mode,
                allow_sources=allow_sources,
                is_open_preferred_topic=is_open_pref,
                title_override=dedup.clean_title,
            )

            if rule_decision.action == "drop":
                await self.post_repo.save_post(
                    source_id=raw_post.source_id,
                    external_id=raw_post.external_id,
                    raw_url=raw_post.url,
                    canonical_url=dedup.canonical_url,
                    title_hash=dedup.title_hash,
                    raw_title=dedup.clean_title,
                    title_vi="",
                    summary_vi="",
                    broad_category="Other",
                    matched_watch_slugs=[],
                    relevance_score=0,
                    importance_score=0,
                    delivery_status="dropped",
                    rule_action=rule_decision.action,
                    rule_reason=rule_decision.reason,
                    rule_stage=rule_decision.stage,
                    upsert=raw_post.force_reprocess,
                )
                if self.tracer is not None:
                    self.tracer.emit_rule_drop_trace(
                        raw_post, rule_decision, mode=rule_mode
                    )
                logger.debug(
                    "Rule dropped '{}' from {}: [{}] {}",
                    dedup.clean_title[:60],
                    raw_post.source_name,
                    rule_decision.stage,
                    rule_decision.reason,
                )
                if raw_post.notify_chat_id and hasattr(self.publisher, "notify_admin"):
                    await self.publisher.notify_admin(  # type: ignore[attr-defined]
                        raw_post.notify_chat_id,
                        f"ℹ️ Bài test từ <b>{html.escape(raw_post.source_name)}</b> bị lọc rule ({html.escape(rule_decision.reason)}).",
                    )
                return "dropped"

            enriched_content = await maybe_enrich_full_text(
                raw_post.url,
                raw_post.content,
                client=self._http_client,
            )
            enriched_post = raw_post.model_copy(
                update={
                    "content": enriched_content,
                    "rule_mode": rule_mode,
                    "rule_action": rule_decision.action,
                    "rule_reason": rule_decision.reason,
                    "rule_stage": rule_decision.stage,
                }
            )

            try:
                analysis = await self.ai_processor.analyze(enriched_post, watches)
            except BudgetExceededError as exc:
                logger.warning(
                    "Post '{}' from {} skipped by budget guard: {}",
                    raw_post.external_id,
                    raw_post.source_name,
                    exc,
                )
                if raw_post.notify_chat_id and hasattr(self.publisher, "notify_admin"):
                    await self.publisher.notify_admin(  # type: ignore[attr-defined]
                        raw_post.notify_chat_id,
                        f"🛑 <b>Tạm dừng AI do chạm hạn mức:</b> {html.escape(str(exc))}",
                    )
                return "budget_blocked"

            threshold = await self.settings_repo.get_threshold()

            routing = decide_routing(
                analysis=analysis,
                mode=mode,
                threshold=threshold,
                watch_items_by_slug=watch_by_slug,
                category_routes=category_routes,
                force_send=raw_post.force_reprocess,
                disabled_categories=disabled_categories,
                preferred_thread_id=raw_post.preferred_thread_id,
            )

            initial_status = "queued_digest" if routing.action == "queue_digest" else "dropped"
            post_id = await self.post_repo.save_post(
                source_id=raw_post.source_id,
                external_id=raw_post.external_id,
                raw_url=raw_post.url,
                canonical_url=dedup.canonical_url,
                title_hash=dedup.title_hash,
                raw_title=dedup.clean_title,
                title_vi=analysis.title_vi,
                summary_vi=analysis.summary_vi,
                broad_category=analysis.broad_category,
                matched_watch_slugs=[w.slug for w in routing.matched_watches]
                or analysis.matched_watch_slugs,
                relevance_score=analysis.relevance_score,
                importance_score=analysis.importance_score,
                delivery_status=initial_status,
                rule_action=rule_decision.action,
                rule_reason=rule_decision.reason,
                rule_stage=rule_decision.stage,
                upsert=raw_post.force_reprocess,
            )
            if post_id is None:
                return "duplicate_id"

            if routing.action == "send_now":
                sent_count = await self.publisher.publish_post(
                    post_id=post_id,
                    raw_post=enriched_post,
                    analysis=analysis,
                    matched_watches=routing.matched_watches,
                    thread_ids=routing.target_thread_ids,
                    is_watch_hit=routing.is_watch_hit,
                )
                final_status = "sent" if sent_count > 0 else "failed"
                await self.post_repo.update_delivery(post_id, final_status)
                logger.info(
                    "Published post #{} '{}' -> threads={} (score={}/10)",
                    post_id,
                    analysis.title_vi[:50],
                    routing.target_thread_ids,
                    analysis.relevance_score,
                )
                if raw_post.notify_chat_id and hasattr(self.publisher, "notify_admin"):
                    dest_names = [
                        (
                            f"Topic #{tid}"
                            if tid is not None
                            else f"#General (chủ đề {analysis.broad_category} chưa gán Topic riêng)"
                        )
                        for tid in routing.target_thread_ids
                    ]
                    if sent_count > 0:
                        msg_html = (
                            f"✅ <b>Đã dịch &amp; gửi bài test:</b> {html.escape(analysis.title_vi)}\n"
                            f"• Đích đến: <code>{html.escape(', '.join(dest_names))}</code>\n"
                            f"• Điểm AI: Khớp Watchlist <code>{analysis.relevance_score}/10</code> | Quan trọng <code>{analysis.importance_score}/10</code>"
                        )
                    else:
                        msg_html = (
                            f"❌ Không gửi được bài test <b>{html.escape(analysis.title_vi)}</b> vào Group.\n"
                            "Hãy kiểm tra quyền Admin / TARGET_GROUP_ID trong logs/radar.log."
                        )
                    await self.publisher.notify_admin(raw_post.notify_chat_id, msg_html)  # type: ignore[attr-defined]
                return final_status

            logger.info(
                "Post #{} '{}' -> {} ({})",
                post_id,
                analysis.title_vi[:50],
                initial_status,
                routing.reason,
            )
            return initial_status
        finally:
            self._cleanup_media(raw_post.media_paths)

    def _cleanup_media(self, media_paths: list[str]) -> None:
        for path_str in media_paths:
            try:
                p = Path(path_str).resolve()
                if self.tmp_media_dir in p.parents and p.exists():
                    p.unlink(missing_ok=True)
            except Exception as exc:
                logger.debug("Cleanup temp media failed ({}): {}", path_str, exc)
