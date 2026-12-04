# Telegram News Radar

[![CI](https://github.com/andt204/telegram-news-radar/actions/workflows/ci.yml/badge.svg)](https://github.com/andt204/telegram-news-radar/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-26A5E4?style=flat-square&logo=telegram&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?style=flat-square&logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=flat-square&logo=docker&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)

An asynchronous, multi-source Telegram news and deal aggregator that collects posts across **Telegram channels, RSS/Atom feeds, Hacker News Algolia, and Reddit**, deduplicates across sources, scores relevance using a **multi-provider LLM pipeline with circuit-breaker failover**, summarizes into concise Vietnamese, and routes alerts into dedicated **Telegram Supergroup Forum Topics**.

> 📘 **Vietnamese User Manual:** [HUONG_DAN_SU_DUNG.md](HUONG_DAN_SU_DUNG.md)

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Collectors
        TG["Public Telegram (t.me/s) &amp; Telethon Userbot"]
        RSS["RSS / Atom &amp; GitHub Feeds"]
        RD["Reddit + ArcticShift Fallback"]
        HN["Hacker News Algolia API"]
    end

    Queue["asyncio.PriorityQueue<br/>(Manual Scan &amp; Priority Boost)"]
    Dedup["3-Layer Deduplicator<br/>Blocked Keywords · Canonical URL · RapidFuzz"]
    LLM["Multi-Provider LLM Router<br/>OpenAI-Compatible / Gemini + 429 Circuit Breaker"]
    Router["Dynamic Watchlist &amp; Topic Router<br/>STRICT / BROAD Per-Category Overrides"]
    Out["Telegram Forum Topics &amp; Daily Digest<br/>Feedback Loop + FSM Wizards"]

    TG --> Queue
    RSS --> Queue
    RD --> Queue
    HN --> Queue
    Queue --> Dedup --> LLM --> Router --> Out
```

---

## Key Engineering Highlights

- **Resilient Multi-Provider LLM Pipeline:** Supports both OpenAI-compatible endpoints (OpenRouter, DeepSeek, custom routers) and Google Gemini with per-model `429` cooldown circuit breaking, global request-pacing locks, compact JSON schema prompting, null-safe Pydantic coercion, and automatic multi-model fallback.
- **Multi-Source Ingestion with Automatic Fallbacks:** Polls RSS/Atom feeds (with ETag/Last-Modified caching and `trafilatura` full-article extraction), Hacker News Algolia JSON search, public Telegram web previews (or optional Telethon userbot for private channels & albums), and Reddit with automatic ArcticShift mirror fallback when direct Reddit requests are rate-limited or blocked.
- **Noise Reduction & Cold-Start Protection:** Filters blocked keywords, canonicalizes tracking parameters (`utm_*`, `ref`), performs 48-hour fuzzy title deduplication via `rapidfuzz`, and baselines newly added feeds (`cold_start`) to prevent backfill floods.
- **Priority Scheduling & Dynamic Routing:** Uses `asyncio.PriorityQueue` so 1-tap manual per-source scans and Topic-prioritized sources jump ahead of background polling. Supports per-category `STRICT`/`BROAD` overrides, an `aiogram` FSM wizard for creating Watchlists & Deal trackers without syntax memorization, and unified `UTC+7` (`Asia/Ho_Chi_Minh`) timestamps across storage, scheduling, and logs.
- **Interactive Feedback Loop:** Inline `Relevant` / `Off-target` feedback buttons record negative examples directly into SQLite Watchlist prompts to refine future scoring.

---

## Project Structure

```text
telegram-news-radar/
├── app/
│   ├── bot/            # aiogram admin handlers, FSM deal wizard, keyboards, publishers
│   ├── collectors/     # FeedPoller (RSS, HN, ArcticShift, t.me/s), Telethon userbot, extractor
│   ├── models/         # Async SQLite (WAL) manager, schema migrations, Pydantic schemas
│   ├── pipeline/       # Worker, AIProcessor (circuit breaker & fallback), Deduplicator, Router
│   ├── repositories/   # Posts, Sources, WatchItems, and AppSettings persistence
│   ├── scheduler/      # APScheduler periodic polling & daily digest jobs
│   ├── config.py       # Pydantic settings & .env loader
│   ├── main.py         # Application composition root & graceful shutdown
│   └── time_utils.py   # Unified UTC+7 conversion & formatting helpers
├── data/
│   └── seed_sources.yaml
├── scripts/
│   └── auth_telethon.py
├── tests/              # Automated pytest suite covering pipeline, router, DB, UI & fallback
├── .github/workflows/ci.yml
├── docker-compose.yml
├── Dockerfile
└── pyproject.toml
```

---

## Quick Start

### 1. Configure Environment
Copy `.env.example` to `.env` and set your Telegram Bot token (`@BotFather`), target Supergroup ID (with **Forum Topics** enabled), admin user IDs, and LLM API credentials:

```bash
cp .env.example .env
```

Key settings in `.env.example`:
- **Telegram:** `BOT_TOKEN`, `TARGET_GROUP_ID`, `ADMIN_USER_IDS` *(optional `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` for private Telethon channel ingestion)*
- **AI Provider:** `AI_PROVIDER` (`openai` or `gemini`), `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_FALLBACK_MODELS`, or `GEMINI_API_KEY` / `GEMINI_MODEL`
- **Pipeline Tuning:** `WORKER_CONCURRENCY`, `AI_MIN_INTERVAL_SEC`, `AI_QUOTA_COOLDOWN_SEC`, `TIMEZONE=Asia/Ho_Chi_Minh`

### 2. Run Locally (Python 3.11+)
```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
python -m app.main
```

### 3. Run with Docker Compose
```bash
docker compose up -d --build
# Optional self-hosted RSSHub bridge:
docker compose --profile rsshub up -d
```

---

## Core Bot Controls (Telegram Admin)

| Command | Purpose |
|---|---|
| `/start`, `/status` | Open inline dashboard and inspect pipeline / model health |
| `/watch`, `/deal` | Manage dynamic Watchlist items or launch the guided FSM Deal Wizard |
| `/source` | Add/toggle Telegram, Reddit, RSS sources, set Topic priority, or trigger 1-tap scans |
| `/topic` | Bind Watchlist or broad categories to Forum Topics and toggle per-topic `STRICT`/`BROAD` |
| `/mode strict\|broad`, `/threshold <1-10>` | Tune global filtering strictness |

*(Forwarding any Telegram post directly to the bot in private chat auto-detects the source channel for 1-tap subscription.)*

---

## Testing

```bash
pytest -q
```

---

## License

MIT — see [LICENSE](LICENSE).
