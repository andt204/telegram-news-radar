"""Read-only historical backtest for Pre-AI Rule Filter against data/radar.db."""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.models.schemas import RawPost, WatchItemRecord
from app.pipeline.router import is_open_preferred_source_topic
from app.pipeline.rule_filter import evaluate_rule_filter


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def run_backtest(db_path: Path, *, max_misses: int = 80) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    conn = _open_readonly(db_path)
    try:
        watches: list[WatchItemRecord] = []
        for r in conn.execute(
            "SELECT * FROM watch_items WHERE status IN ('active', 'digest_only') ORDER BY id ASC"
        ):
            try:
                negs = json.loads(r["negative_examples"] or "[]")
            except json.JSONDecodeError:
                negs = []
            watches.append(
                WatchItemRecord(
                    id=r["id"],
                    slug=r["slug"],
                    name=r["name"],
                    description=r["description"],
                    exclude_rules=r["exclude_rules"] or "",
                    negative_examples=[str(x) for x in negs] if isinstance(negs, list) else [],
                    status=r["status"],
                    target_thread_id=r["target_thread_id"],
                    created_at=r["created_at"],
                )
            )
        active_slugs = {w.slug for w in watches}
        watch_by_slug = {w.slug: w for w in watches}

        category_routes: dict[str, int | None] = {}
        disabled_cats: set[str] = set()
        for r in conn.execute("SELECT category, thread_id, enabled FROM topic_routes"):
            category_routes[r["category"]] = r["thread_id"]
            if not r["enabled"] and r["category"] != "Digest":
                disabled_cats.add(r["category"])

        allow_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'rule_allow_sources'"
        ).fetchone()
        allow_sources: list[str] = []
        if allow_row:
            try:
                parsed = json.loads(allow_row["value"] or "[]")
                if isinstance(parsed, list):
                    allow_sources = [str(x).strip().lower() for x in parsed if str(x).strip()]
            except json.JSONDecodeError:
                allow_sources = []

        usage_by_post_key: dict[tuple[str, str], int] = defaultdict(int)
        for u in conn.execute(
            "SELECT source_name, post_external_id, total_tokens FROM llm_usage"
        ):
            usage_by_post_key[(u["source_name"], u["post_external_id"])] += int(
                u["total_tokens"] or 0
            )

        rows = conn.execute(
            """
            SELECT
                p.id, p.source_id, p.external_id, p.raw_url, p.raw_title,
                p.title_vi, p.summary_vi, p.matched_watch_slugs, p.relevance_score,
                p.delivery_status,
                s.type AS source_type,
                COALESCE(NULLIF(s.title, ''), s.identifier) AS source_name,
                s.preferred_thread_id
            FROM posts p
            JOIN sources s ON s.id = p.source_id
            WHERE p.delivery_status != 'cold_start'
            ORDER BY p.id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    per_source: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "dropped": 0, "sent_active": 0, "sent_active_kept": 0}
    )
    rss_rd_total = 0
    rss_rd_dropped = 0
    rss_rd_sent_active = 0
    rss_rd_sent_active_kept = 0
    rss_rd_misses: list[dict] = []

    tg_total = 0
    tg_dropped_title_only = 0
    tg_sent_active = 0
    tg_sent_kept_title_only = 0
    tg_sent_kept_with_summary = 0
    tg_misses_summary: list[dict] = []

    tok_total_logged = 0
    tok_saved_logged = 0

    for r in rows:
        src_type = r["source_type"]
        src_name = r["source_name"]
        try:
            slugs = json.loads(r["matched_watch_slugs"] or "[]")
            if not isinstance(slugs, list):
                slugs = []
        except json.JSONDecodeError:
            slugs = []

        is_sent_active = r["delivery_status"] in ("sent", "queued_digest") and any(
            s in active_slugs for s in slugs
        )
        is_open_pref = is_open_preferred_source_topic(
            r["preferred_thread_id"],
            watch_by_slug,
            category_routes,
            disabled_cats,
        )

        post = RawPost(
            source_id=r["source_id"],
            source_type=src_type,
            source_name=src_name,
            external_id=r["external_id"],
            title=r["raw_title"] or "",
            content="",
            url=r["raw_url"] or "",
            preferred_thread_id=r["preferred_thread_id"],
        )
        dec = evaluate_rule_filter(
            post=post,
            watches=watches,
            mode="enforce",
            filter_mode="strict",
            allow_sources=allow_sources,
            is_open_preferred_topic=is_open_pref,
        )

        st = per_source[f"[{src_type}] {src_name}"]
        st["total"] += 1
        if dec.would_drop:
            st["dropped"] += 1

        tok = usage_by_post_key.get((src_name, r["external_id"]), 0)
        tok_total_logged += tok
        if dec.would_drop:
            tok_saved_logged += tok

        if src_type in ("rss", "reddit"):
            rss_rd_total += 1
            if dec.would_drop:
                rss_rd_dropped += 1
            if is_sent_active:
                rss_rd_sent_active += 1
                st["sent_active"] += 1
                if not dec.would_drop:
                    rss_rd_sent_active_kept += 1
                    st["sent_active_kept"] += 1
                else:
                    rss_rd_misses.append(
                        {
                            "id": r["id"],
                            "source": src_name,
                            "slugs": slugs,
                            "rel": r["relevance_score"],
                            "reason": dec.reason,
                            "title": r["raw_title"] or "",
                        }
                    )
        else:
            tg_total += 1
            if dec.would_drop:
                tg_dropped_title_only += 1
            if is_sent_active:
                tg_sent_active += 1
                st["sent_active"] += 1
                if not dec.would_drop:
                    tg_sent_kept_title_only += 1
                    tg_sent_kept_with_summary += 1
                    st["sent_active_kept"] += 1
                else:
                    enriched_post = post.model_copy(
                        update={
                            "content": f"{r['title_vi'] or ''}\n{r['summary_vi'] or ''}".strip()
                        }
                    )
                    dec_enriched = evaluate_rule_filter(
                        post=enriched_post,
                        watches=watches,
                        mode="enforce",
                        filter_mode="strict",
                        allow_sources=allow_sources,
                        is_open_preferred_topic=is_open_pref,
                    )
                    if not dec_enriched.would_drop:
                        tg_sent_kept_with_summary += 1
                    else:
                        tg_misses_summary.append(
                            {
                                "id": r["id"],
                                "source": src_name,
                                "slugs": slugs,
                                "rel": r["relevance_score"],
                                "reason": dec_enriched.reason,
                                "title": f"{r['raw_title'] or ''} || {r['title_vi'] or ''}",
                            }
                        )

    total_posts = rss_rd_total + tg_total
    total_dropped = rss_rd_dropped + tg_dropped_title_only

    print("=" * 80)
    print(f"RULE FILTER BACKTEST ({db_path})")
    print(f"Active/digest_only watches ({len(watches)}): {sorted(active_slugs)}")
    print("=" * 80)

    print("\n1) RSS & REDDIT CORPUS (full title+URL evaluation):")
    rss_drop_pct = (rss_rd_dropped / rss_rd_total * 100.0) if rss_rd_total else 0.0
    rss_recall = (
        (rss_rd_sent_active_kept / rss_rd_sent_active * 100.0)
        if rss_rd_sent_active
        else 100.0
    )
    print(f"   Total posts       : {rss_rd_total:,}")
    print(f"   Rule dropped      : {rss_rd_dropped:,} ({rss_drop_pct:.1f}%)")
    print(
        f"   Active sent kept  : {rss_rd_sent_active_kept} / {rss_rd_sent_active} "
        f"(Recall = {rss_recall:.2f}%, misses = {len(rss_rd_misses)})"
    )

    print("\n2) TELEGRAM SOURCES (note: radar.db only stores line-1 raw_title, not full body):")
    tg_drop_pct = (tg_dropped_title_only / tg_total * 100.0) if tg_total else 0.0
    tg_rec_title = (tg_sent_kept_title_only / tg_sent_active * 100.0) if tg_sent_active else 100.0
    tg_rec_sum = (tg_sent_kept_with_summary / tg_sent_active * 100.0) if tg_sent_active else 100.0
    print(f"   Total posts       : {tg_total:,}")
    print(f"   Dropped (line-1)  : {tg_dropped_title_only:,} ({tg_drop_pct:.1f}%)")
    print(
        f"   Active sent kept  : line-1={tg_sent_kept_title_only}/{tg_sent_active} ({tg_rec_title:.2f}%) | "
        f"w/ title_vi+summary_vi={tg_sent_kept_with_summary}/{tg_sent_active} ({tg_rec_sum:.2f}%)"
    )

    overall_drop_pct = (total_dropped / total_posts * 100.0) if total_posts else 0.0
    print("\n3) OVERALL & TOKEN SAVINGS (from llm_usage join):")
    print(f"   Overall dropped   : {total_dropped:,} / {total_posts:,} ({overall_drop_pct:.1f}%)")
    if tok_total_logged > 0:
        tok_pct = tok_saved_logged / tok_total_logged * 100.0
        print(
            f"   Logged tokens saved: {tok_saved_logged:,} / {tok_total_logged:,} ({tok_pct:.1f}%)"
        )
    else:
        print("   Logged tokens saved: (no overlapping post_external_id rows in llm_usage window)")

    print("\n4) PER-SOURCE SUMMARY:")
    print(f"{'Source':<48} {'Total':>6} {'Drop':>6} {'Drop%':>6} {'Sent':>5} {'Kept':>5}")
    print("-" * 80)
    for src, st in sorted(per_source.items(), key=lambda kv: -kv[1]["total"]):
        dp = (st["dropped"] / st["total"] * 100.0) if st["total"] else 0.0
        print(
            f"{src[:47]:<48} {st['total']:>6} {st['dropped']:>6} {dp:>5.1f}% "
            f"{st['sent_active']:>5} {st['sent_active_kept']:>5}"
        )

    if rss_rd_misses:
        print(f"\n5) RSS/REDDIT ACTIVE-WATCH MISSES ({len(rss_rd_misses)}):")
        for m in rss_rd_misses[:max_misses]:
            print(
                f"   [{m['id']}] ({m['source']}) rel={m['rel']} slugs={m['slugs']} "
                f"reason={m['reason']} | {m['title'][:105]}"
            )

    if tg_misses_summary:
        print(f"\n6) TELEGRAM MISSES EVEN WITH SUMMARY ({len(tg_misses_summary)}):")
        for m in tg_misses_summary[:max_misses]:
            print(
                f"   [{m['id']}] ({m['source']}) rel={m['rel']} slugs={m['slugs']} "
                f"reason={m['reason']} | {m['title'][:105]}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest Pre-AI Rule Filter on radar.db")
    parser.add_argument(
        "--db",
        default=str(PROJECT_ROOT / "data" / "radar.db"),
        help="Path to radar.db",
    )
    parser.add_argument("--max-misses", type=int, default=80)
    args = parser.parse_args()
    run_backtest(Path(args.db), max_misses=args.max_misses)


if __name__ == "__main__":
    main()
