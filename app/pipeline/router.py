"""Pure routing logic mapping AI analysis to delivery actions and per-watch topics."""

from dataclasses import dataclass
from typing import Literal

from app.models.schemas import AIAnalysisResult, FilterMode, WatchItemRecord


@dataclass(slots=True)
class RoutingDecision:
    """Target action and Telegram topic thread IDs for an analyzed post."""

    action: Literal["send_now", "queue_digest", "drop"]
    target_thread_ids: list[int | None]
    matched_watches: list[WatchItemRecord]
    is_watch_hit: bool
    reason: str


def _dedup_preserve_order(items: list[int | None]) -> list[int | None]:
    seen: set[int | None] = set()
    result: list[int | None] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def is_open_preferred_source_topic(
    preferred_thread_id: int | None,
    watch_items_by_slug: dict[str, WatchItemRecord],
    category_routes: dict[str, int | None],
    disabled_categories: set[str] | None = None,
) -> bool:
    """Return True when a source's preferred thread targets an open non-restricted topic."""
    if preferred_thread_id is None:
        return False
    is_restricted_pref = bool(
        disabled_categories
        and any(
            category_routes.get(cat) == preferred_thread_id
            for cat in disabled_categories
        )
    )
    is_watch_only_thread = (
        any(w.target_thread_id == preferred_thread_id for w in watch_items_by_slug.values())
        and preferred_thread_id not in category_routes.values()
    )
    return not is_restricted_pref and not is_watch_only_thread


def decide_routing(
    analysis: AIAnalysisResult,
    mode: FilterMode,
    threshold: int,
    watch_items_by_slug: dict[str, WatchItemRecord],
    category_routes: dict[str, int | None],
    force_send: bool = False,
    disabled_categories: set[str] | None = None,
    preferred_thread_id: int | None = None,
) -> RoutingDecision:
    """Decide whether to send immediately, queue for digest, or drop.

    Every matched active Watchlist item routes to its own `target_thread_id`
    (falling back to the broad category's thread_id when not explicitly bound).
    Categories listed in `disabled_categories` reject unmatched broad posts even
    when global `mode == "broad"`.
    When `preferred_thread_id` is bound on the source for an active open Topic,
    non-spam posts with `importance_score >= 3` route directly there.
    When `force_send=True` (manual test poll), non-matching posts still route
    to `default_thread` instead of being dropped.
    """
    fallback_thread = category_routes.get(analysis.broad_category)
    default_thread = (
        preferred_thread_id if preferred_thread_id is not None else fallback_thread
    )

    if analysis.is_spam_or_ad and not force_send:
        return RoutingDecision(
            action="drop",
            target_thread_ids=[],
            matched_watches=[],
            is_watch_hit=False,
            reason="AI danh dau spam/quang cao",
        )

    matched_watches = [
        watch_items_by_slug[slug]
        for slug in analysis.matched_watch_slugs
        if slug in watch_items_by_slug
    ]

    if (
        not analysis.is_spam_or_ad
        and matched_watches
        and analysis.relevance_score >= threshold
    ):
        active_watches = [w for w in matched_watches if w.status == "active"]
        digest_watches = [w for w in matched_watches if w.status == "digest_only"]

        if active_watches:
            threads = _dedup_preserve_order(
                [
                    w.target_thread_id if w.target_thread_id is not None else fallback_thread
                    for w in active_watches
                ]
            )
            return RoutingDecision(
                action="send_now",
                target_thread_ids=threads,
                matched_watches=active_watches,
                is_watch_hit=True,
                reason="Khop Watchlist dang bat",
            )

        if digest_watches and not force_send:
            return RoutingDecision(
                action="queue_digest",
                target_thread_ids=[],
                matched_watches=digest_watches,
                is_watch_hit=True,
                reason="Khop Watchlist che do chi gui cuoi ngay",
            )

    if force_send:
        return RoutingDecision(
            action="send_now",
            target_thread_ids=[default_thread],
            matched_watches=[],
            is_watch_hit=False,
            reason="Quet thu thu cong (force_send)",
        )

    if is_open_preferred_source_topic(
        preferred_thread_id,
        watch_items_by_slug,
        category_routes,
        disabled_categories,
    ) and analysis.importance_score >= 3:
        return RoutingDecision(
            action="send_now",
            target_thread_ids=[preferred_thread_id],
            matched_watches=[],
            is_watch_hit=False,
            reason="Nguon uu tien gan cho Topic",
        )

    if mode == "strict":
        return RoutingDecision(
            action="drop",
            target_thread_ids=[],
            matched_watches=[],
            is_watch_hit=False,
            reason=f"STRICT mode: diem khop {analysis.relevance_score}/{threshold}",
        )

    if disabled_categories and analysis.broad_category in disabled_categories:
        return RoutingDecision(
            action="drop",
            target_thread_ids=[],
            matched_watches=[],
            is_watch_hit=False,
            reason=f"Chu de {analysis.broad_category} chi nhan tin khop Watchlist (STRICT rieng)",
        )

    # Broad mode fallback
    if analysis.importance_score >= 4:
        return RoutingDecision(
            action="send_now",
            target_thread_ids=[fallback_thread],
            matched_watches=[],
            is_watch_hit=False,
            reason=f"BROAD mode: chu de {analysis.broad_category}",
        )

    if analysis.importance_score >= 2:
        return RoutingDecision(
            action="queue_digest",
            target_thread_ids=[],
            matched_watches=[],
            is_watch_hit=False,
            reason="BROAD mode: dua vao ban tin cuoi ngay",
        )

    return RoutingDecision(
        action="drop",
        target_thread_ids=[],
        matched_watches=[],
        is_watch_hit=False,
        reason="Tin khong du do quan trong",
    )
