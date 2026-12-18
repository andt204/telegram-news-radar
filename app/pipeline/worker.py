"""Async worker consuming RawPosts through dedup, rule filter, Stage-1 batch triage, and Detail AI."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
from pathlib import Path
import time
from typing import Protocol

import httpx
from loguru import logger

from app.collectors.content_extractor import maybe_enrich_full_text
from app.collectors.image_ocr import LocalImageOCR, select_ocr_lang
from app.models.schemas import (
    AIAnalysisResult,
    FilterMode,
    RawPost,
    RuleMode,
    WatchItemRecord,
)
from app.observability import RadarTracer
from app.pipeline.ai_processor import AIAnalyzerProtocol, BudgetExceededError
from app.pipeline.deduplicator import FilterDecision, check_post_filter
from app.pipeline.router import decide_routing, is_open_preferred_source_topic
from app.pipeline.rule_filter import (
    RuleDecision,
    count_non_url_alnum_cjk,
    evaluate_rule_filter,
    is_image_only_post,
)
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


@dataclass(slots=True)
class _PreparedCandidate:
    """Post that cleared dedup & Layer-0 rule filter, ready for Stage-1 triage or Detail AI."""

    batch_pos: int
    raw_post: RawPost
    dedup: FilterDecision
    watches: list[WatchItemRecord]
    watch_by_slug: dict[str, WatchItemRecord]
    mode: FilterMode
    category_routes: dict[str, int | None]
    disabled_categories: set[str]
    rule_mode: RuleMode
    rule_decision: RuleDecision
    is_open_pref: bool


class PipelineWorker:
    """Drains RawPosts from asyncio.Queue through pre-AI filter, Stage-1 batch triage, Detail AI, and routing."""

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
        default_batch_triage_mode: RuleMode = "shadow",
        batch_triage_size: int = 15,
        batch_triage_min_items: int = 3,
        batch_triage_window_sec: float = 8.0,
        batch_triage_preview_chars: int = 240,
        image_ocr: LocalImageOCR | None = None,
        ocr_drop_empty_image_posts: bool = True,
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
        self.default_batch_triage_mode: RuleMode = default_batch_triage_mode
        self.batch_triage_size = max(1, int(batch_triage_size))
        self.batch_triage_min_items = max(1, int(batch_triage_min_items))
        self.batch_triage_window_sec = max(0.0, float(batch_triage_window_sec))
        self.batch_triage_preview_chars = max(80, int(batch_triage_preview_chars))
        self.image_ocr = image_ocr
        self.ocr_drop_empty_image_posts = bool(ocr_drop_empty_image_posts)

    async def _gather_batch(self, batch: list[RawPost]) -> None:
        """Collect additional queued items up to batch_triage_size within batch_triage_window_sec."""
        while len(batch) < self.batch_triage_size:
            try:
                batch.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break

        if len(batch) < self.batch_triage_size and self.batch_triage_window_sec > 0:
            deadline = time.monotonic() + self.batch_triage_window_sec
            while len(batch) < self.batch_triage_size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    nxt = await asyncio.wait_for(self.queue.get(), timeout=remaining)
                    batch.append(nxt)
                except (asyncio.TimeoutError, TimeoutError):
                    break

    async def run(self, worker_id: int = 1) -> None:
        """Continuously consume queued RawPost items in batches or singletons until cancelled."""
        logger.info("Pipeline worker #{} started", worker_id)
        try:
            while True:
                first = await self.queue.get()
                batch: list[RawPost] = [first]
                try:
                    batch_mode = await self.settings_repo.get_batch_triage_mode(
                        default=self.default_batch_triage_mode
                    )
                    can_gather = (
                        batch_mode != "off"
                        and self.batch_triage_size > 1
                        and hasattr(self.ai_processor, "triage_batch")
                        and not first.force_reprocess
                        and first.notify_chat_id is None
                    )
                    if can_gather:
                        await self._gather_batch(batch)

                    if len(batch) == 1:
                        await self.process_single_post(batch[0])
                    else:
                        await self.process_batch(batch)
                except asyncio.CancelledError:
                    for item in batch:
                        self._cleanup_media(item.media_paths)
                    raise
                except Exception as exc:
                    logger.exception(
                        "Worker #{} failed processing batch ({} item(s)): {}",
                        worker_id,
                        len(batch),
                        exc,
                    )
                finally:
                    for _ in batch:
                        self.queue.task_done()
        except asyncio.CancelledError:
            logger.info("Pipeline worker #{} stopped", worker_id)
            raise

    async def _save_dropped_post(
        self,
        raw_post: RawPost,
        dedup: FilterDecision,
        *,
        rule_action: str = "",
        rule_reason: str = "",
        rule_stage: str = "",
    ) -> None:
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
            rule_action=rule_action,
            rule_reason=rule_reason,
            rule_stage=rule_stage,
            upsert=raw_post.force_reprocess,
        )

    async def _prepare_candidate(
        self,
        *,
        batch_pos: int,
        raw_post: RawPost,
        blocked: list[str],
        recent: list[tuple[str, str]],
        watches: list[WatchItemRecord],
        watch_by_slug: dict[str, WatchItemRecord],
        mode: FilterMode,
        category_routes: dict[str, int | None],
        disabled_categories: set[str],
        rule_mode: RuleMode,
        allow_sources: list[str],
        seen_in_batch: set[tuple[int, str]] | None = None,
    ) -> tuple[str | None, _PreparedCandidate | None]:
        post_key = (raw_post.source_id, raw_post.external_id)
        if not raw_post.force_reprocess:
            if seen_in_batch is not None and post_key in seen_in_batch:
                return "duplicate_id", None
            if await self.post_repo.is_seen(raw_post.source_id, raw_post.external_id):
                return "duplicate_id", None

        if self.image_ocr is not None and self.image_ocr.should_ocr(raw_post):
            lang = select_ocr_lang(
                raw_post.source_name,
                f"{raw_post.title}\n{raw_post.content}",
                raw_post.url,
            )
            ocr_res = await self.image_ocr.extract_text_from_paths(
                raw_post.media_paths, lang=lang
            )
            if ocr_res.attempted and not ocr_res.error:
                orig_chars = count_non_url_alnum_cjk(
                    f"{raw_post.title}\n{raw_post.content}"
                )
                ocr_chars = count_non_url_alnum_cjk(ocr_res.text)
                if ocr_chars >= 10:
                    existing_body = (raw_post.content or "").strip()
                    new_content = (
                        f"{existing_body}\n\n[OCR ảnh]:\n{ocr_res.text}"
                        if existing_body
                        else f"[OCR ảnh]:\n{ocr_res.text}"
                    )
                    new_title = raw_post.title
                    if not new_title.strip():
                        first_ocr_line = next(
                            (ln.strip() for ln in ocr_res.text.splitlines() if ln.strip()),
                            "",
                        )
                        new_title = first_ocr_line[:180]
                    raw_post = raw_post.model_copy(
                        update={
                            "title": new_title,
                            "content": new_content,
                            "ocr_used": True,
                            "ocr_lang": ocr_res.lang,
                            "ocr_chars": ocr_chars,
                            "ocr_ms": ocr_res.duration_ms,
                            "ocr_empty": False,
                        }
                    )
                else:
                    raw_post = raw_post.model_copy(
                        update={
                            "ocr_used": True,
                            "ocr_lang": ocr_res.lang,
                            "ocr_chars": ocr_chars,
                            "ocr_ms": ocr_res.duration_ms,
                            "ocr_empty": orig_chars < 10,
                        }
                    )

        dedup = check_post_filter(raw_post, blocked, recent)
        if not dedup.passed:
            await self._save_dropped_post(raw_post, dedup)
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
            return "dropped", None

        if not raw_post.force_reprocess:
            if seen_in_batch is not None:
                seen_in_batch.add(post_key)
            recent.append((dedup.canonical_url, dedup.clean_title))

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
            drop_empty_image_posts=self.ocr_drop_empty_image_posts,
        )

        if rule_decision.action == "drop":
            await self._save_dropped_post(
                raw_post,
                dedup,
                rule_action=rule_decision.action,
                rule_reason=rule_decision.reason,
                rule_stage=rule_decision.stage,
            )
            if self.tracer is not None:
                self.tracer.emit_rule_drop_trace(raw_post, rule_decision, mode=rule_mode)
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
            return "dropped", None

        return None, _PreparedCandidate(
            batch_pos=batch_pos,
            raw_post=raw_post,
            dedup=dedup,
            watches=watches,
            watch_by_slug=watch_by_slug,
            mode=mode,
            category_routes=category_routes,
            disabled_categories=disabled_categories,
            rule_mode=rule_mode,
            rule_decision=rule_decision,
            is_open_pref=is_open_pref,
        )

    def _should_bypass_batch_triage(
        self, cand: _PreparedCandidate, *, batch_mode: RuleMode
    ) -> bool:
        if batch_mode == "off":
            return True
        if cand.raw_post.force_reprocess or cand.raw_post.notify_chat_id is not None:
            return True
        if cand.mode == "broad" or cand.is_open_pref:
            return True
        if is_image_only_post(cand.raw_post, title_override=cand.dedup.clean_title):
            return True
        if not cand.watches:
            return True
        return not hasattr(self.ai_processor, "triage_batch")

    async def _run_detail_stage(self, cand: _PreparedCandidate) -> str:
        raw_post = cand.raw_post
        enriched_content = await maybe_enrich_full_text(
            raw_post.url,
            raw_post.content,
            client=self._http_client,
        )
        enriched_post = raw_post.model_copy(
            update={
                "content": enriched_content,
                "rule_mode": cand.rule_mode,
                "rule_action": cand.rule_decision.action,
                "rule_reason": cand.rule_decision.reason,
                "rule_stage": cand.rule_decision.stage,
            }
        )

        try:
            analysis = await self.ai_processor.analyze(enriched_post, cand.watches)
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
            mode=cand.mode,
            threshold=threshold,
            watch_items_by_slug=cand.watch_by_slug,
            category_routes=cand.category_routes,
            force_send=raw_post.force_reprocess,
            disabled_categories=cand.disabled_categories,
            preferred_thread_id=raw_post.preferred_thread_id,
        )

        initial_status = "queued_digest" if routing.action == "queue_digest" else "dropped"
        post_id = await self.post_repo.save_post(
            source_id=raw_post.source_id,
            external_id=raw_post.external_id,
            raw_url=raw_post.url,
            canonical_url=cand.dedup.canonical_url,
            title_hash=cand.dedup.title_hash,
            raw_title=cand.dedup.clean_title,
            title_vi=analysis.title_vi,
            summary_vi=analysis.summary_vi,
            broad_category=analysis.broad_category,
            matched_watch_slugs=[w.slug for w in routing.matched_watches]
            or analysis.matched_watch_slugs,
            relevance_score=analysis.relevance_score,
            importance_score=analysis.importance_score,
            delivery_status=initial_status,
            rule_action=cand.rule_decision.action,
            rule_reason=cand.rule_decision.reason,
            rule_stage=cand.rule_decision.stage,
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

    async def process_single_post(self, raw_post: RawPost) -> str:
        """Process one RawPost end-to-end and return resulting delivery status."""
        try:
            blocked = await self.settings_repo.list_blocked_keywords()
            recent = (
                []
                if raw_post.force_reprocess
                else await self.post_repo.get_recent_for_dedup(hours=48)
            )
            watches = await self.watch_repo.list_watches(("active", "digest_only"))
            watch_by_slug = {w.slug: w for w in watches}
            mode = await self.settings_repo.get_mode()
            category_routes = await self.settings_repo.get_all_topic_threads()
            disabled_categories = await self.settings_repo.get_disabled_categories()
            rule_mode = await self.settings_repo.get_rule_mode(default=self.default_rule_mode)
            allow_sources = await self.settings_repo.list_rule_allow_sources()

            early_status, cand = await self._prepare_candidate(
                batch_pos=0,
                raw_post=raw_post,
                blocked=blocked,
                recent=recent,
                watches=watches,
                watch_by_slug=watch_by_slug,
                mode=mode,
                category_routes=category_routes,
                disabled_categories=disabled_categories,
                rule_mode=rule_mode,
                allow_sources=allow_sources,
            )
            if cand is None:
                return early_status or "dropped"
            return await self._run_detail_stage(cand)
        finally:
            self._cleanup_media(raw_post.media_paths)

    async def process_batch(self, raw_posts: list[RawPost]) -> list[str]:
        """Process a batch of RawPosts through dedup, Layer-0 rule filter, Stage-1 Batch Triage, and Detail."""
        if not raw_posts:
            return []

        results: list[str] = ["dropped"] * len(raw_posts)
        try:
            blocked = await self.settings_repo.list_blocked_keywords()
            recent = await self.post_repo.get_recent_for_dedup(hours=48)
            watches = await self.watch_repo.list_watches(("active", "digest_only"))
            watch_by_slug = {w.slug: w for w in watches}
            mode = await self.settings_repo.get_mode()
            category_routes = await self.settings_repo.get_all_topic_threads()
            disabled_categories = await self.settings_repo.get_disabled_categories()
            rule_mode = await self.settings_repo.get_rule_mode(default=self.default_rule_mode)
            batch_mode = await self.settings_repo.get_batch_triage_mode(
                default=self.default_batch_triage_mode
            )
            allow_sources = await self.settings_repo.list_rule_allow_sources()

            seen_in_batch: set[tuple[int, str]] = set()
            direct_detail: list[_PreparedCandidate] = []
            triage_candidates: list[_PreparedCandidate] = []

            for idx, raw_post in enumerate(raw_posts):
                early_status, cand = await self._prepare_candidate(
                    batch_pos=idx,
                    raw_post=raw_post,
                    blocked=blocked,
                    recent=recent,
                    watches=watches,
                    watch_by_slug=watch_by_slug,
                    mode=mode,
                    category_routes=category_routes,
                    disabled_categories=disabled_categories,
                    rule_mode=rule_mode,
                    allow_sources=allow_sources,
                    seen_in_batch=seen_in_batch,
                )
                if cand is None:
                    results[idx] = early_status or "dropped"
                    self._cleanup_media(raw_post.media_paths)
                    continue

                if self._should_bypass_batch_triage(cand, batch_mode=batch_mode):
                    direct_detail.append(cand)
                else:
                    triage_candidates.append(cand)

            detail_queue: list[_PreparedCandidate] = list(direct_detail)

            if triage_candidates:
                if len(triage_candidates) < self.batch_triage_min_items:
                    detail_queue.extend(triage_candidates)
                else:
                    triage_posts = [c.raw_post for c in triage_candidates]
                    try:
                        triage_res = await self.ai_processor.triage_batch(  # type: ignore[attr-defined]
                            triage_posts,
                            watches,
                            preview_chars=self.batch_triage_preview_chars,
                        )
                    except BudgetExceededError as exc:
                        logger.warning(
                            "Batch triage ({} post(s)) skipped by budget guard: {}",
                            len(triage_candidates),
                            exc,
                        )
                        for cand in triage_candidates:
                            results[cand.batch_pos] = "budget_blocked"
                            self._cleanup_media(cand.raw_post.media_paths)
                    except Exception as exc:
                        logger.warning(
                            "Batch triage failed for {} post(s) (fail-open to Detail): {}: {}",
                            len(triage_candidates),
                            type(exc).__name__,
                            str(exc)[:180],
                        )
                        if self.tracer is not None:
                            self.tracer.emit_batch_triage_trace(
                                triage_posts,
                                attempts=[],
                                kept_indices=set(range(len(triage_posts))),
                                mode=batch_mode,
                                final_error=exc,
                            )
                        detail_queue.extend(triage_candidates)
                    else:
                        kept_indices = set(triage_res.kept.keys())
                        if self.tracer is not None:
                            self.tracer.emit_batch_triage_trace(
                                triage_posts,
                                attempts=triage_res.attempts,
                                kept_indices=kept_indices,
                                mode=batch_mode,
                                start_ns=triage_res.start_ns or None,
                                end_ns=triage_res.end_ns or None,
                            )
                        logger.info(
                            "Batch triage [{}] kept {}/{} post(s) (model={})",
                            batch_mode.upper(),
                            len([i for i in kept_indices if 0 <= i < len(triage_candidates)]),
                            len(triage_candidates),
                            triage_res.model or "-",
                        )
                        for t_idx, cand in enumerate(triage_candidates):
                            if t_idx in kept_indices:
                                detail_queue.append(cand)
                            elif batch_mode == "enforce":
                                await self._save_dropped_post(
                                    cand.raw_post,
                                    cand.dedup,
                                    rule_action="drop",
                                    rule_reason="triage:no_match",
                                    rule_stage="batch_triage",
                                )
                                results[cand.batch_pos] = "dropped"
                                self._cleanup_media(cand.raw_post.media_paths)
                            else:
                                cand.rule_decision = RuleDecision(
                                    action="shadow_drop",
                                    would_drop=True,
                                    stage="batch_triage",
                                    reason="triage:no_match",
                                )
                                cand.rule_mode = batch_mode
                                detail_queue.append(cand)

            detail_queue.sort(key=lambda c: c.batch_pos)
            for cand in detail_queue:
                try:
                    results[cand.batch_pos] = await self._run_detail_stage(cand)
                except Exception as exc:
                    logger.exception(
                        "Worker detail failed for post {} from {}: {}",
                        cand.raw_post.external_id,
                        cand.raw_post.source_name,
                        exc,
                    )
                    results[cand.batch_pos] = "failed"
                finally:
                    self._cleanup_media(cand.raw_post.media_paths)

            return results
        finally:
            for raw_post in raw_posts:
                self._cleanup_media(raw_post.media_paths)

    def _cleanup_media(self, media_paths: list[str]) -> None:
        for path_str in media_paths:
            try:
                p = Path(path_str).resolve()
                if self.tmp_media_dir in p.parents and p.exists():
                    p.unlink(missing_ok=True)
            except Exception as exc:
                logger.debug("Cleanup temp media failed ({}): {}", path_str, exc)
