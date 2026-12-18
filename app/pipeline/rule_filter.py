"""Multi-language (VI/EN/ZH) deterministic pre-AI rule filter and Watchlist Signal Gate."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import unicodedata
from urllib.parse import urlparse

from typing import Any

from rapidfuzz import fuzz

from app.models.schemas import (
    FilterMode,
    RawPost,
    RuleAction,
    RuleMode,
    WatchItemRecord,
    WatchRuleProfile,
)

# Sources already pre-filtered cleanly upstream by topic/intent; fast-pass when any Watchlist is on.
DEFAULT_FAST_PASS_SOURCES: tuple[str, ...] = (
    "geekwo",
    "free-for-dev",
    "free-ai-apis",
)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ALNUM_OR_CJK_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")

_LINUXDO_DIGEST_RE = re.compile(
    r"(?:最新话题|热门话题|福利羊毛)\s*[-–—]\s*\d{4}年.*摘要|摘要\s*\(近\d+小时\)"
)
_META_THREAD_PHRASES: tuple[str, ...] = (
    "who is hiring",
    "who wants to be hired",
    "monthly who is",
    "weekly discussion",
    "daily discussion",
    "daily thread",
    "weekly thread",
    "monthly thread",
    "megathread",
    "stickied thread",
    "moderator announcement",
    "mod post",
)
_VI_CHATTER_STUBS: tuple[str, ...] = (
    "keo dang con",
    "sep nao can thi lum",
    "pang pang pang",
    "anh chup man hinh don bi huy",
    "xin anh chup man hinh",
    "phan anh voi san",
    "san chua nha",
    "check ib",
    "cham hongs",
    "len don nao",
)

_GENERIC_OFFER_TERMS: tuple[str, ...] = (
    "free",
    "always free",
    "free tier",
    "credit",
    "credits",
    "quota",
    "grant",
    "promo",
    "promotion",
    "coupon",
    "voucher",
    "discount",
    "giveaway",
    "trial",
    "student",
    "edu",
    "education",
    "pricing",
    "cheaper",
    "unlimited",
    "byok",
    "$0",
    "0$",
    "% off",
    "off",
    "sale",
    "deal",
    "deals",
    "mien phi",
    "tang",
    "uu dai",
    "giam gia",
    "ma giam",
    "gia re",
    "re hon",
    "sinh vien",
    "khuyen mai",
    "san sale",
    "flash sale",
    "免费",
    "白嫖",
    "公益",
    "福利",
    "额度",
    "羊毛",
    "优惠",
    "折扣",
    "赠送",
    "抽奖",
    "送小鸡",
    "白拿",
    "0元",
    "offer",
    "offers",
    "offering",
    "claim",
    "benefit",
    "benefits",
    "pack",
)

_AI_ENTITIES: tuple[str, ...] = (
    "ai",
    "llm",
    "llms",
    "gpt",
    "chatgpt",
    "openai",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "gemini",
    "aistudio",
    "ai studio",
    "antigravity",
    "vertex",
    "cursor",
    "windsurf",
    "copilot",
    "perplexity",
    "openrouter",
    "deepseek",
    "qwen",
    "glm",
    "zhipu",
    "kimi",
    "moonshot",
    "grok",
    "xai",
    "mistral",
    "cohere",
    "groq",
    "cerebras",
    "nvidia nim",
    "nim",
    "workers ai",
    "kado",
    "xkiro",
    "9router",
    "codex",
    "qoder",
    "muse",
    "poe",
    "huggingface",
    "hugging face",
    "siliconflow",
    "modelscope",
    "dashscope",
    "volcengine",
    "minimax",
    "ernie",
    "llama",
    "gemma",
    "seedream",
    "sora",
    "midjourney",
    "runway",
    "elevenlabs",
    "replicate",
    "together",
    "fireworks",
    "modal",
    "trae",
    "kiro",
    "augment",
    "open models",
    "open model",
    "通义",
    "豆包",
    "智谱",
    "硅基流动",
    "魔搭",
    "公益站",
    "反重力",
    "大模型",
)

_AI_OFFER_TERMS: tuple[str, ...] = (
    *_GENERIC_OFFER_TERMS,
    "api key",
    "api keys",
    "token",
    "tokens",
    "plus",
    "pro",
    "ultra",
    "max",
    "team",
    "business",
    "enterprise",
    "plan",
    "plans",
    "subscription",
    "subscriptions",
    "billing",
    "paywall",
    "limit",
    "limits",
    "usage",
    "allowance",
    "subsidize",
    "subsidizes",
    "subsidy",
    "reset",
    "reduction",
    "reduced",
    "self-host",
    "share",
    "家庭组",
    "订阅",
    "榨干",
    "兑换码",
    "激活码",
    "体验",
    "席位",
    "月卡",
    "积分",
    "抽",
    "送",
    "goi",
    "dang ky",
    "tai khoan",
)

_AI_STRONG_COMPOUNDS: tuple[str, ...] = (
    "free api",
    "free deepseek api",
    "api credit",
    "api credits",
    "free credit",
    "free credits",
    "free tier",
    "free model",
    "free models",
    "free token",
    "free tokens",
    "free quota",
    "free llm",
    "chatgpt plus",
    "chatgpt business",
    "claude pro",
    "claude max",
    "cursor pro",
    "windsurf pro",
    "copilot pro",
    "perplexity pro",
    "student plan",
    "edu plan",
    "github student",
    "developer pack",
    "github models",
    "github education",
    "openrouter/free",
    ":free",
    "-free",
    "workers ai",
    "ai gateway",
    "tang credit",
    "api mien phi",
    "goi ai mien phi",
    "gemini api",
    "公益站",
    "ai福利",
    "免费api",
    "免费 api",
    "免费额度",
    "白嫖api",
    "谷歌反重力",
)

_VPS_ENTITIES: tuple[str, ...] = (
    "vps",
    "kvm",
    "lxc",
    "openvz",
    "cloud",
    "server",
    "servers",
    "vm",
    "hosting",
    "colocation",
    "oracle cloud",
    "oci",
    "aws",
    "gcp",
    "azure",
    "cloudflare",
    "serv00",
    "fly.io",
    "railway",
    "render",
    "digitalocean",
    "vultr",
    "linode",
    "hetzner",
    "ovh",
    "racknerd",
    "hosthatch",
    "greencloud",
    "lowendbox",
    "lowendtalk",
    "contabo",
    "ionos",
    "kamatera",
    "v6",
    "ipv6",
    "nat",
    "小鸡",
    "家宽",
    "nat鸡",
    "云主机",
    "服务器",
    "鸡店",
)

_VPS_DEAL_TERMS: tuple[str, ...] = (
    *_GENERIC_OFFER_TERMS,
    "yearly",
    "/yr",
    "/year",
    "/mo",
    "per month",
    "per year",
    "month",
    "year",
    "black friday",
    "cyber monday",
    "usd",
    "eur",
    "$",
    "€",
    "gb",
    "tb",
    "ram",
    "vcpu",
    "epyc",
    "ryzen",
    "nvme",
    "re",
    "gia re",
)

_VPS_STRONG_COMPOUNDS: tuple[str, ...] = (
    "free vps",
    "always free",
    "free cloud",
    "vps mien phi",
    "cloud mien phi",
    "serv00",
    "always-free",
    "github student",
    "developer pack",
    "送小鸡",
    "免费小鸡",
    "免费v6",
    "免费vps",
    "白嫖小鸡",
    "oracle cloud",
    "free tier",
)

_GEMINI_ENTITIES: tuple[str, ...] = (
    "gemini",
    "ai studio",
    "aistudio",
    "google ai",
    "antigravity",
    "vertex",
    "google one ai",
    "谷歌",
    "反重力",
    "谷歌反重力",
)

_GEMINI_SIGNAL_TERMS: tuple[str, ...] = (
    *_GENERIC_OFFER_TERMS,
    "pro",
    "ultra",
    "plus",
    "plan",
    "tier",
    "api",
    "byok",
    "tip",
    "tips",
    "trick",
    "tricks",
    "hack",
    "family",
    "guide",
    "app",
    "agent",
    "warning",
    "deprecation",
    "hong kong",
    "macau",
    "家庭组",
    "订阅",
    "榨干",
    "香港",
    "澳门",
    "meo",
    "thu thuat",
    "goi",
    "share",
)

_GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "ba",
        "bao",
        "ban",
        "bi",
        "bo",
        "by",
        "cac",
        "can",
        "chi",
        "cho",
        "chua",
        "co",
        "con",
        "cua",
        "cung",
        "da",
        "dang",
        "de",
        "den",
        "di",
        "do",
        "duoc",
        "for",
        "free",
        "from",
        "gia",
        "giam",
        "goi",
        "hang",
        "hay",
        "hoac",
        "hon",
        "in",
        "is",
        "it",
        "khong",
        "ko",
        "la",
        "lai",
        "lam",
        "len",
        "loai",
        "ma",
        "mat",
        "may",
        "mien",
        "moi",
        "mua",
        "nay",
        "neu",
        "ngay",
        "nhieu",
        "nho",
        "nhu",
        "nhung",
        "noi",
        "of",
        "on",
        "or",
        "phai",
        "phi",
        "pro",
        "qua",
        "re",
        "roi",
        "sale",
        "san",
        "se",
        "so",
        "su",
        "tat",
        "thang",
        "the",
        "thi",
        "thong",
        "tin",
        "to",
        "tren",
        "trong",
        "tu",
        "tuc",
        "va",
        "ve",
        "vi",
        "vo",
        "voi",
        "with",
        "xem",
    }
)


@dataclass(slots=True)
class RuleDecision:
    """Result from multi-language deterministic pre-AI filtering."""

    action: RuleAction
    would_drop: bool
    stage: str
    reason: str
    matched_signals: list[str] = field(default_factory=list)


def fold_vietnamese_ascii(text: str) -> str:
    """Lowercase and strip Vietnamese diacritics (including đ->d) for accent-insensitive search."""
    if not text:
        return ""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFKD", replaced)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped.lower()).strip()


def normalize_text(text: str) -> tuple[str, str]:
    """Return ``(lowered_unicode, folded_ascii)`` for multi-language matching."""
    lowered = re.sub(r"\s+", " ", (text or "").lower()).strip()
    return lowered, fold_vietnamese_ascii(text or "")


_WORD_BOUNDARY_CACHE: dict[str, re.Pattern[str]] = {}


def _word_regex(term: str) -> re.Pattern[str]:
    cached = _WORD_BOUNDARY_CACHE.get(term)
    if cached is not None:
        return cached
    pat = re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")
    _WORD_BOUNDARY_CACHE[term] = pat
    return pat


def match_term(lowered: str, folded: str, term: str) -> bool:
    """Match a token or phrase safely across CJK substrings, short ASCII tokens, and VI/EN phrases."""
    raw = (term or "").strip().lower()
    if not raw:
        return False
    if _CJK_CHAR_RE.search(raw):
        return raw in lowered

    t = fold_vietnamese_ascii(raw)
    if not t:
        return False

    # Short ASCII word tokens require boundaries so "ai" does not match "email" or "daily".
    is_plain_ascii_token = bool(re.fullmatch(r"[a-z0-9]+", t))
    if is_plain_ascii_token and len(t) <= 5:
        return bool(_word_regex(t).search(folded))
    if " " not in t and re.fullmatch(r"[a-z0-9_-]+", t) and not t.startswith((":", "-")):
        return bool(_word_regex(t).search(folded))
    return t in folded


def any_term_matches(lowered: str, folded: str, terms: tuple[str, ...] | list[str]) -> str | None:
    """Return the first matching term or None."""
    for term in terms:
        if match_term(lowered, folded, term):
            return term
    return None


def count_non_url_alnum_cjk(text: str) -> int:
    """Count alphanumeric and CJK characters excluding HTTP/HTTPS URLs."""
    non_url = _URL_RE.sub("", text or "")
    return len(_ALNUM_OR_CJK_RE.findall(non_url))


def _count_alnum_cjk(text: str) -> int:
    return len(_ALNUM_OR_CJK_RE.findall(text))


def _has_useful_external_url(url: str, source_type: str) -> bool:
    """Return True if URL points to a substantive article/deal page rather than pure Telegram post stub."""
    cleaned = (url or "").strip().lower()
    if not cleaned:
        return False
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return False
    host = (parsed.netloc or "").lower()
    if not host:
        return False
    if source_type == "telegram" and host in {"t.me", "telegram.me", "www.t.me"}:
        return False
    return True


def _matches_source_allowlist(post: RawPost, allow_sources: list[str]) -> str | None:
    src_hay = f"{post.source_name} {post.url}".lower()
    for pat in (*DEFAULT_FAST_PASS_SOURCES, *(p.strip().lower() for p in allow_sources if p.strip())):
        if pat and pat in src_hay:
            return pat
    return None


def _is_negative_example_hit(clean_title: str, watch: WatchItemRecord) -> bool:
    if not clean_title or not watch.negative_examples:
        return False
    _, title_folded = normalize_text(clean_title)
    if len(title_folded) < 10:
        return False
    for neg in watch.negative_examples:
        _, neg_folded = normalize_text(neg)
        if not neg_folded or len(neg_folded) < 8:
            continue
        if title_folded == neg_folded or fuzz.token_set_ratio(title_folded, neg_folded) >= 92:
            return True
    return False


def _match_ai_plans(lowered: str, folded: str) -> list[str]:
    if _is_clear_job_posting_without_promo(lowered, folded):
        return []
    comp = any_term_matches(lowered, folded, _AI_STRONG_COMPOUNDS)
    if comp:
        return [f"ai_compound:{comp}"]
    if any_term_matches(lowered, folded, ("credit", "credits")) and any_term_matches(
        lowered, folded, ("team account", "billing", "subscription", "plan", "quota", "allowance")
    ):
        return ["ai_credit_account"]
    if any_term_matches(lowered, folded, ("model", "models")) and any_term_matches(
        lowered, folded, ("allowance", "subsidize", "subsidizes", "subsidy")
    ):
        return ["ai_model_plan"]
    ent = any_term_matches(lowered, folded, _AI_ENTITIES)
    if not ent:
        return []
    off = any_term_matches(lowered, folded, _AI_OFFER_TERMS)
    if off:
        return [f"ai_entity:{ent}", f"ai_offer:{off}"]
    return []


def _match_free_vps(lowered: str, folded: str) -> list[str]:
    if _is_clear_job_posting_without_promo(lowered, folded):
        return []
    comp = any_term_matches(lowered, folded, _VPS_STRONG_COMPOUNDS)
    if comp:
        return [f"vps_compound:{comp}"]
    ent = any_term_matches(lowered, folded, _VPS_ENTITIES)
    if not ent:
        return []
    deal = any_term_matches(lowered, folded, _VPS_DEAL_TERMS)
    if deal:
        return [f"vps_entity:{ent}", f"vps_deal:{deal}"]
    return []


def _match_goi_gemini(lowered: str, folded: str) -> list[str]:
    if _is_clear_job_posting_without_promo(lowered, folded):
        return []
    ent = any_term_matches(lowered, folded, _GEMINI_ENTITIES)
    if not ent:
        return []
    if ent in {"谷歌反重力", "antigravity", "ai studio", "aistudio"}:
        return [f"gemini_entity:{ent}"]
    sig = any_term_matches(lowered, folded, _GEMINI_SIGNAL_TERMS)
    if sig:
        return [f"gemini_entity:{ent}", f"gemini_signal:{sig}"]
    return []


_JOB_SOURCE_HINTS: tuple[str, ...] = (
    "linkedin jobs",
    "linkedin posts: ai / llm engineer",
    "linkedin posts: full-stack",
    "itviec",
    "topdev",
    "topcv",
    "weworkremotely",
    "jobicy",
)
_JOB_INTENT_TERMS: tuple[str, ...] = (
    "tuyen dung",
    "tuyen gap",
    "can tuyen",
    "dang tuyen",
    "mo tuyen",
    "tin tuyen",
    "viec lam",
    "hiring",
    "we're hiring",
    "we are hiring",
    "job opening",
    "job openings",
    "job description",
    "job posting",
    "job alert",
    "job offer",
    "job opportunity",
    "job hn",
    "job hanoi",
    "hot job",
    "hot jobs",
    "it jobs",
    "open role",
    "open roles",
    "open position",
    "open positions",
    "careers",
    "career opportunity",
    "jd",
    "ung tuyen",
    "apply now",
    "apply here",
    "apply via",
    "apply at",
    "how to apply",
    "recruiting",
    "recruitment",
    "headhunt",
    "thu nhap",
    "muc luong",
    "luong thang",
    "luong up to",
    "luong thoa thuan",
    "salary",
    "compensation",
    "phuc loi",
    "full-time",
    "remote-jobs",
    "linkedin.com/jobs",
    "itviec",
    "topdev",
    "topcv",
    "weworkremotely",
    "jobicy",
    "vi tri tuyen dung",
    "can tim",
    "co hoi nghe nghiep",
    "gui cv",
    "nop cv",
    "send cv",
    "onsite",
    "onsite/hybrid",
    "onsite / hybrid",
    "hybrid work",
    "hybrid working",
    "lam viec hybrid",
    "hinh thuc hybrid",
)
_JOB_DIRECT_TITLE_RE = re.compile(
    r"(?<![a-z0-9])tuyen\s+(?:(?:gap|dung|them)\s+)?"
    r"(?:(?:\d{1,2}|cac|nhieu)\s+)?"
    r"(?:(?:ban|vi tri|nhan su)\s+)?"
    r"(?:dev|developer|engineer|ky su|lap trinh|"
    r"ai|backend|back-end|fullstack|full-stack|python|java|angular|react|middle|junior|senior|intern|fresher)\b"
)
_JOB_YOE_JUNIOR_MID_RE = re.compile(
    r"(?<![0-9])[12]\s*[-–+]\s*(?:[234]\s*)?(?:nam|years?|yrs?)(?![a-z0-9])"
)
_JOB_PROMO_OVERRIDE_TERMS: tuple[str, ...] = (
    "free api",
    "free credit",
    "free credits",
    "free tier",
    "api credit",
    "api credits",
    "free vps",
    "always free",
    "coupon",
    "voucher",
    "giveaway",
    "promo code",
    "giam gia",
    "khuyen mai",
    "workers ai",
    "ai gateway",
    "白嫖",
    "公益站",
    "免费额度",
    "免费api",
    "免费vps",
    "送小鸡",
)
_JOB_PROMO_GUARD_CUES: tuple[str, ...] = (
    "tuyen dung",
    "ung tuyen",
    "viec lam",
    "we're hiring",
    "we are hiring",
    "recruiting",
    "recruitment",
    "headhunt",
    "linkedin.com/jobs",
    "itviec",
    "weworkremotely",
    "jobicy",
    "lpa",
    "ctc",
    "fresher",
    "thuc tap",
    "mid-level",
    "senior",
    "tech lead",
    "software engineer",
    "ai engineer",
    "backend engineer",
    "fullstack engineer",
    "full-stack engineer",
)
_JOB_EXPLICIT_MID_SIGNALS: tuple[str, ...] = (
    "middle",
    "mid-level",
    "mid level",
    "intermediate",
    "mid/senior",
    "middle/senior",
    "middle, senior",
    "middle - senior",
    "2+ nam",
    "2-4 nam",
    "2 - 4 nam",
    "3+ nam",
    "2+ years",
    "2-4 years",
    "2 - 4 years",
    "2 to 4 years",
    "3+ years",
)
_JOB_JUNIOR_MID_SIGNALS: tuple[str, ...] = (
    "junior",
    *_JOB_EXPLICIT_MID_SIGNALS,
)
_JOB_INTERN_FRESHER_TERMS: tuple[str, ...] = (
    "intern",
    "internship",
    "thuc tap",
    "thuc tap sinh",
    "fresher",
    "trainee",
    "graduate program",
)
_JOB_LEAD_HIGH_EXP_TERMS: tuple[str, ...] = (
    "principal",
    "staff engineer",
    "staff software",
    "distinguished",
    "director",
    "head of",
    "vp of",
    "cto",
    "engineering manager",
    "tech lead",
    "tech leader",
    "team lead",
    "team leader",
    "technical lead",
    "truong nhom",
    "lead engineer",
    "lead developer",
    "ai lead",
    "solution architect",
    "solutions architect",
    "software architect",
    "enterprise architect",
    "5+ years",
    "6+ years",
    "7+ years",
    "8+ years",
    "10+ years",
    "5+ nam",
    "6+ nam",
    "7+ nam",
)
_JOB_SENIOR_TERMS: tuple[str, ...] = ("senior", "sr")
_JOB_FOREIGN_GEO_LOCKS: tuple[str, ...] = (
    "lpa",
    "ctc",
    "bangalore",
    "bengaluru",
    "hyderabad",
    "pune",
    "mumbai",
    "gurugram",
    "gurgaon",
    "noida",
    "chennai",
    "india only",
    "us only",
    "usa only",
    "u.s. only",
    "uk only",
    "eu only",
    "europe only",
    "canada only",
    "poland",
    "germany only",
    "us citizens",
    "us citizen",
    "w2 only",
    "must reside in the us",
    "must be based in the us",
    "us-based only",
    "united states only",
    "latam only",
    "emea only",
    "north america only",
    "americas only",
    "european union",
)
_JOB_VN_HOME_TERMS: tuple[str, ...] = ("ha noi", "hanoi", "bac ninh", "vietnam", "viet nam")
_JOB_NON_HANOI_ONSITE: tuple[str, ...] = (
    "ho chi minh",
    "tphcm",
    "tp.hcm",
    "tp hcm",
    "hcm",
    "hcmc",
    "sai gon",
    "saigon",
    "da nang",
    "danang",
    "binh duong",
    "can tho",
    "hai phong",
    "nha trang",
    "vung tau",
    "dong nai",
    "singapore",
    "malaysia",
    "thailand",
    "philippines",
    "japan",
    "tokyo",
    "osaka",
)
_JOB_ALLOWED_LOCATIONS: tuple[str, ...] = (
    "ha noi",
    "hanoi",
    "hn",
    "bac ninh",
    "remote",
    "wfh",
    "work from home",
    "lam viec tu xa",
    "anywhere",
    "worldwide",
    "global",
)
_JOB_NON_DEV_TERMS: tuple[str, ...] = (
    "business analyst",
    "product owner",
    "scrum master",
    "project manager",
    "data entry",
    "hr recruiter",
    "talent acquisition",
    "sales executive",
    "digital marketing",
    "graphic designer",
    "ui/ux designer",
    "blender",
    "3d artist",
    "game artist",
    "animator",
    "sap consultant",
    "erp consultant",
)
_JOB_DEV_ROLE_GUARDS: tuple[str, ...] = (
    "engineer",
    "developer",
    "lap trinh",
    "backend",
    "back-end",
    "back end",
    "fullstack",
    "full-stack",
    "full stack",
    "software",
    "ai engineer",
    "llm",
    "rag",
)
_JOB_AI_STRONG_ROLES: tuple[str, ...] = (
    "ai engineer",
    "applied ai",
    "llm engineer",
    "rag engineer",
    "genai engineer",
    "generative ai engineer",
    "ai agent",
    "agentic ai",
    "agentic",
    "mlops",
    "machine learning engineer",
    "nlp engineer",
    "ky su ai",
    "lap trinh vien ai",
)
_JOB_AI_STACK_TERMS: tuple[str, ...] = (
    "llm",
    "rag",
    "langchain",
    "langgraph",
    "llamaindex",
    "qdrant",
    "vector db",
    "vectordb",
    "ollama",
    "openai api",
    "gemini api",
    "genai",
    "generative ai",
    "ai builder",
    "prompt engineer",
    "machine learning",
    "deep learning",
    "nlp",
)
_JOB_AI_DEV_PAIR_TERMS: tuple[str, ...] = (
    "engineer",
    "developer",
    "python",
    "fastapi",
    "backend",
    "back-end",
    "back end",
    "fullstack",
    "full-stack",
    "full stack",
    "lap trinh",
)
_JOB_FS_STACK_TERMS: tuple[str, ...] = (
    "java",
    "spring boot",
    "springboot",
    "spring framework",
    "spring mvc",
    "spring cloud",
    "java/spring",
    "java spring",
    "python",
    "fastapi",
    "c#",
    "dotnet",
    "asp.net",
    "angular",
    "react",
    "reactjs",
    "typescript",
)
_JOB_DOTNET_RE = re.compile(r"(?<![a-z0-9])\.net(?![a-z])")
_JOB_FS_ROLE_TERMS: tuple[str, ...] = (
    "fullstack",
    "full-stack",
    "full stack",
    "backend",
    "back-end",
    "back end",
    "software engineer",
    "software developer",
    "web developer",
    "lap trinh vien",
    "developer",
    "engineer",
    "dev",
)


def _has_job_intent(lowered: str, folded: str, source_name_lower: str = "") -> bool:
    if source_name_lower and any(h in source_name_lower for h in _JOB_SOURCE_HINTS):
        return True
    if _JOB_DIRECT_TITLE_RE.search(folded):
        return True
    return any_term_matches(lowered, folded, _JOB_INTENT_TERMS) is not None


def _is_clear_job_posting_without_promo(
    lowered: str, folded: str, source_name_lower: str = ""
) -> bool:
    if not _has_job_intent(lowered, folded, source_name_lower):
        return False
    if any_term_matches(lowered, folded, _JOB_PROMO_OVERRIDE_TERMS):
        return False
    return any_term_matches(lowered, folded, _JOB_PROMO_GUARD_CUES) is not None


def _passes_job_level(lowered: str, folded: str) -> bool:
    has_yoe_mid = bool(_JOB_YOE_JUNIOR_MID_RE.search(folded))
    has_explicit_mid = has_yoe_mid or (
        any_term_matches(lowered, folded, _JOB_EXPLICIT_MID_SIGNALS) is not None
    )
    has_junior_mid = has_yoe_mid or (
        any_term_matches(lowered, folded, _JOB_JUNIOR_MID_SIGNALS) is not None
    )
    if any_term_matches(lowered, folded, _JOB_INTERN_FRESHER_TERMS) and not has_explicit_mid:
        return False
    if any_term_matches(lowered, folded, _JOB_LEAD_HIGH_EXP_TERMS) and not has_junior_mid:
        return False
    if any_term_matches(lowered, folded, _JOB_SENIOR_TERMS) and not has_junior_mid:
        return False
    return True


def _passes_job_location(lowered: str, folded: str) -> bool:
    if any_term_matches(lowered, folded, _JOB_FOREIGN_GEO_LOCKS):
        if not any_term_matches(lowered, folded, _JOB_VN_HOME_TERMS):
            return False
    if any_term_matches(lowered, folded, _JOB_NON_HANOI_ONSITE):
        if not any_term_matches(lowered, folded, _JOB_ALLOWED_LOCATIONS):
            return False
    return True


def _is_non_dev_job_only(lowered: str, folded: str) -> bool:
    if not any_term_matches(lowered, folded, _JOB_NON_DEV_TERMS):
        return False
    return any_term_matches(lowered, folded, _JOB_DEV_ROLE_GUARDS) is None


def _passes_job_common_gates(lowered: str, folded: str, source_name_lower: str = "") -> bool:
    if not _has_job_intent(lowered, folded, source_name_lower):
        return False
    if not _passes_job_level(lowered, folded):
        return False
    if not _passes_job_location(lowered, folded):
        return False
    if _is_non_dev_job_only(lowered, folded):
        return False
    return True


def _match_job_ai_engineer(lowered: str, folded: str, source_name_lower: str = "") -> list[str]:
    if not _passes_job_common_gates(lowered, folded, source_name_lower):
        return []
    role = any_term_matches(lowered, folded, _JOB_AI_STRONG_ROLES)
    if role:
        return [f"job_ai_role:{role}"]
    stack = any_term_matches(lowered, folded, _JOB_AI_STACK_TERMS)
    if stack:
        dev = any_term_matches(lowered, folded, _JOB_AI_DEV_PAIR_TERMS)
        if dev:
            return [f"job_ai_stack:{stack}", f"job_ai_dev:{dev}"]
    return []


def _match_job_fullstack_be(lowered: str, folded: str, source_name_lower: str = "") -> list[str]:
    if not _passes_job_common_gates(lowered, folded, source_name_lower):
        return []
    stack = any_term_matches(lowered, folded, _JOB_FS_STACK_TERMS)
    if not stack and _JOB_DOTNET_RE.search(folded):
        stack = ".net"
    if not stack:
        return []
    role = any_term_matches(lowered, folded, _JOB_FS_ROLE_TERMS)
    if role:
        return [f"job_fs_stack:{stack}", f"job_fs_role:{role}"]
    return []


def _match_consumer_watch(slug: str, lowered: str, folded: str) -> list[str]:
    if slug == "quan_ao_tap_gym":
        t1 = any_term_matches(
            lowered, folded, ("gym", "the thao", "tap luyen", "activewear", "sportswear")
        )
        t2 = any_term_matches(
            lowered,
            folded,
            ("ao", "quan", "do tap", "bo tap", "legging", "jogger", "short", "tank", "bra", "compression"),
        )
        return [f"gym:{t1}", f"item:{t2}"] if (t1 and t2) else []

    if slug == "kinh_cuong_luc_dien_thoai":
        if "s24 ultra" in folded or "samsung s24" in folded:
            if any_term_matches(lowered, folded, ("cuong luc", "kinh", "dan man", "tempered glass", "screen protector")):
                return ["s24_ultra_glass"]
        glass = any_term_matches(
            lowered, folded, ("kinh cuong luc", "cuong luc", "tempered glass", "screen protector")
        )
        if not glass:
            return []
        non_s24_only = any_term_matches(
            lowered, folded, ("iphone", "ipad", "macbook", "apple watch", "pixel", "xiaomi")
        )
        if non_s24_only and "s24" not in folded and "samsung" not in folded:
            return []
        return [f"glass:{glass}"]

    if slug == "ao_coc_tay":
        hit = any_term_matches(
            lowered,
            folded,
            ("ao coc", "ao thun", "ao phong", "ao polo", "t-shirt", "tshirt", "polo"),
        )
        if hit:
            return [f"shirt:{hit}"]
        if match_term(lowered, folded, "ao") and any_term_matches(lowered, folded, ("cotton", "tee", "coc tay", "ngan tay")):
            return ["shirt:ao+cotton"]
        return []

    if slug == "man_hinh_may_tinh":
        disp = any_term_matches(lowered, folded, ("man hinh", "gaming monitor", "monitor"))
        if not disp:
            return []
        if "man hinh may tinh" in folded:
            return ["monitor:exact"]
        spec = any_term_matches(
            lowered,
            folded,
            (
                "2k",
                "qhd",
                "wqhd",
                "1440p",
                "27",
                "27inch",
                '27"',
                "120hz",
                "144hz",
                "165hz",
                "180hz",
                "240hz",
                "ips",
                "oled",
                "mini led",
                "lg",
                "dell",
                "asus",
                "aoc",
                "msi",
                "samsung",
                "xiaomi",
                "viewsonic",
                "acer",
                "ktc",
                "gigabyte",
                "lenovo",
                "hkc",
                "philips",
                "sale",
                "deal",
                "giam",
            ),
        )
        return [f"monitor:{disp}", f"spec:{spec}"] if spec else []

    if slug == "mat_na_duong_sang_da":
        mask = any_term_matches(lowered, folded, ("mat na", "sheet mask", "sleeping mask"))
        if not mask:
            return []
        skin = any_term_matches(
            lowered,
            folded,
            (
                "duong",
                "sang da",
                "trang da",
                "cap am",
                "phuc hoi",
                "niacinamide",
                "vitamin c",
                "glutathione",
                "collagen",
                "pdrn",
                "skincare",
                "naruko",
                "biodance",
                "mediheal",
                "banobagi",
                "loreal",
                "l'oreal",
                "garnier",
                "cocoon",
            ),
        )
        return [f"mask:{mask}", f"skin:{skin}"] if skin else []

    if slug == "ban_chai_dien":
        hit = any_term_matches(
            lowered,
            folded,
            ("ban chai dien", "electric toothbrush", "oral-b", "oral b", "sonicare", "usmile", "soocas"),
        )
        return [f"toothbrush:{hit}"] if hit else []

    if slug == "sac_du_phong":
        hit = any_term_matches(
            lowered,
            folded,
            ("sac du phong", "pin du phong", "power bank", "powerbank", "anker", "cuktech", "baseus", "ugreen", "magsafe"),
        )
        if hit:
            if hit in {"anker", "cuktech", "baseus", "ugreen", "magsafe"}:
                p2 = any_term_matches(lowered, folded, ("sac", "pin", "mah", "w", "pd"))
                return [f"pb:{hit}", f"spec:{p2}"] if p2 else []
            return [f"pb:{hit}"]
        return []

    if slug == "mat_hang_sale_gia_re":
        hit = any_term_matches(
            lowered,
            folded,
            ("50%", "60%", "70%", "80%", "90%", "giam sau", "sale soc", "half price", "1/2 gia", "dong gia"),
        )
        return [f"deep_sale:{hit}"] if hit else []

    return []


def _extract_meaningful_tokens(text: str) -> list[str]:
    folded = fold_vietnamese_ascii(text)
    raw_tokens = re.findall(r"[a-z0-9]{2,}", folded)
    seen: set[str] = set()
    ordered: list[str] = []
    for tok in raw_tokens:
        if tok in _GENERIC_STOPWORDS or tok in _GENERIC_OFFER_TERMS:
            continue
        if tok not in seen:
            seen.add(tok)
            ordered.append(tok)
    return ordered


def _match_dynamic_watch(watch: WatchItemRecord, lowered: str, folded: str) -> list[str]:
    """Generic fallback matcher for watches added later via /watch add or /deal."""
    name_folded = fold_vietnamese_ascii(watch.name)
    if name_folded and len(name_folded) >= 5 and name_folded in folded:
        return [f"watch_name:{watch.slug}"]

    name_tokens = _extract_meaningful_tokens(watch.name)
    desc_tokens = _extract_meaningful_tokens(watch.description)
    all_tokens = list(dict.fromkeys([*name_tokens, *desc_tokens]))
    if not all_tokens:
        return []

    # Check bigrams from watch.name first
    name_words = [t for t in re.findall(r"[a-z0-9]{2,}", name_folded) if t not in _GENERIC_STOPWORDS]
    for i in range(len(name_words) - 1):
        bigram = f"{name_words[i]} {name_words[i + 1]}"
        if bigram in folded:
            return [f"watch_bigram:{bigram}"]

    hits = [tok for tok in all_tokens if match_term(lowered, folded, tok)]
    if len(all_tokens) == 1 and hits:
        return [f"watch_token:{hits[0]}"]
    if len(hits) >= 2:
        return [f"watch_tokens:{'+'.join(hits[:3])}"]
    return []


_CURATED_MATCHERS = {
    "ai_plans": _match_ai_plans,
    "free_vps": _match_free_vps,
    "goi_gemini": _match_goi_gemini,
    "job_ai_engineer": _match_job_ai_engineer,
    "job_fullstack_be": _match_job_fullstack_be,
}

CURATED_WATCH_SLUGS = frozenset(_CURATED_MATCHERS.keys())

_CONSUMER_SLUGS = frozenset(
    {
        "quan_ao_tap_gym",
        "kinh_cuong_luc_dien_thoai",
        "ao_coc_tay",
        "man_hinh_may_tinh",
        "mat_na_duong_sang_da",
        "ban_chai_dien",
        "sac_du_phong",
        "mat_hang_sale_gia_re",
    }
)


def is_image_only_post(post: RawPost, title_override: str | None = None) -> bool:
    """Return True when post has image media and <40 alphanumeric/CJK characters of text."""
    if post.ocr_used or post.ocr_empty:
        return False
    if not post.media_paths:
        return False
    raw_title = (title_override if title_override is not None else post.title) or ""
    raw_content = post.content or ""
    combined_raw = f"{raw_title}\n{raw_content}".strip()
    non_url_text = _URL_RE.sub("", combined_raw).strip()
    return _count_alnum_cjk(non_url_text) < 40


def _match_compiled_profile(
    profile: WatchRuleProfile | dict[str, Any], lowered: str, folded: str
) -> list[str]:
    """Evaluate an LLM-compiled rule profile: exclude_terms first, then strong_phrases or entities+signals."""
    prof = (
        profile
        if isinstance(profile, WatchRuleProfile)
        else WatchRuleProfile.model_validate(profile)
    )
    if prof.exclude_terms and any_term_matches(lowered, folded, prof.exclude_terms):
        return []
    strong = any_term_matches(lowered, folded, prof.strong_phrases)
    if strong:
        return [f"compiled_strong:{strong}"]
    ent = any_term_matches(lowered, folded, prof.entities)
    if ent:
        sig = any_term_matches(lowered, folded, prof.signals)
        if sig:
            return [f"compiled_entity:{ent}", f"compiled_signal:{sig}"]
    return []


def _match_watch(
    watch: WatchItemRecord, lowered: str, folded: str, source_name_lower: str = ""
) -> list[str]:
    slug = watch.slug.strip().lower()
    if slug in {"job_ai_engineer", "job_fullstack_be"}:
        return _CURATED_MATCHERS[slug](lowered, folded, source_name_lower)
    if slug in _CURATED_MATCHERS:
        if _is_clear_job_posting_without_promo(lowered, folded, source_name_lower):
            return []
        return _CURATED_MATCHERS[slug](lowered, folded)
    if watch.rule_profile is not None and watch.rule_profile.is_usable():
        return _match_compiled_profile(watch.rule_profile, lowered, folded)
    if slug in _CONSUMER_SLUGS:
        return _match_consumer_watch(slug, lowered, folded)
    return _match_dynamic_watch(watch, lowered, folded)


def evaluate_rule_filter(
    *,
    post: RawPost,
    watches: list[WatchItemRecord],
    mode: RuleMode = "shadow",
    filter_mode: FilterMode = "strict",
    allow_sources: list[str] | None = None,
    is_open_preferred_topic: bool = False,
    title_override: str | None = None,
    drop_empty_image_posts: bool = True,
) -> RuleDecision:
    """Evaluate pre-AI hygiene, source policy, and multi-language Watchlist Signal Gate."""
    if mode == "off":
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="bypass",
            reason="rules_off",
        )

    if post.force_reprocess:
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="bypass",
            reason="bypass:force_reprocess",
        )

    raw_title = (title_override if title_override is not None else post.title) or ""
    raw_content = post.content or ""
    combined_raw = f"{raw_title}\n{raw_content}".strip()
    non_url_text = _URL_RE.sub("", combined_raw).strip()

    # Layer 0: Image-only Telegram/feed deal cards pass straight to AI/vision.
    if is_image_only_post(post, title_override=title_override):
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="bypass",
            reason="bypass:image_post",
        )

    # For text-only URL analysis (or full content), include URL path tokens cleanly in search hay.
    url_hint = ""
    if post.url:
        try:
            p = urlparse(post.url)
            url_hint = f"{p.netloc} {p.path.replace('/', ' ').replace('-', ' ').replace('_', ' ')}"
        except ValueError:
            url_hint = ""

    lowered, folded = normalize_text(f"{combined_raw}\n{url_hint}")

    def _drop(stage: str, reason: str) -> RuleDecision:
        action: RuleAction = "drop" if mode == "enforce" else "shadow_drop"
        return RuleDecision(
            action=action,
            would_drop=True,
            stage=stage,
            reason=reason,
        )

    # Layer 1: Hygiene (noise/digest/chatter) applies regardless of strict vs broad.
    if post.ocr_empty and drop_empty_image_posts:
        return _drop("hygiene", "hygiene:ocr_empty_image")

    if _LINUXDO_DIGEST_RE.search(combined_raw):
        return _drop("hygiene", "hygiene:linuxdo_digest")

    meta_hit = any_term_matches(lowered, folded, _META_THREAD_PHRASES)
    if meta_hit and not any_term_matches(lowered, folded, ("free", "credit", "promo", "coupon")):
        return _drop("hygiene", f"hygiene:meta_thread:{meta_hit}")

    alnum_count = _count_alnum_cjk(non_url_text)
    if alnum_count < 8 and not post.media_paths and not _has_useful_external_url(post.url, post.source_type):
        return _drop("hygiene", "hygiene:chatter_stub")

    if len(folded) <= 140 and not _has_useful_external_url(post.url, post.source_type):
        stub_hit = any_term_matches(lowered, folded, _VI_CHATTER_STUBS)
        if stub_hit:
            return _drop("hygiene", f"hygiene:vi_chatter:{stub_hit}")

    if filter_mode == "broad":
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="bypass",
            reason="bypass:broad_mode",
        )

    if is_open_preferred_topic:
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="bypass",
            reason="bypass:open_preferred_topic",
        )

    if not watches:
        return _drop("signal_gate", "no_active_watch")

    # Layer 2: Source Policy (high-signal curated sources bypass keyword gating).
    fast_src = _matches_source_allowlist(post, allow_sources or [])
    if fast_src:
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="source_fast_pass",
            reason=f"source_fast_pass:{fast_src}",
            matched_signals=[fast_src],
        )

    # Layer 3: Multi-Language Watchlist Signal Gate
    clean_title = raw_title.strip() or (non_url_text.splitlines()[0].strip() if non_url_text else "")
    matched_watch_slugs: list[str] = []
    matched_signals: list[str] = []
    neg_rejected_any = False

    source_name_lower = (post.source_name or "").strip().lower()
    for watch in watches:
        signals = _match_watch(watch, lowered, folded, source_name_lower)
        if not signals:
            continue
        if _is_negative_example_hit(clean_title, watch):
            neg_rejected_any = True
            continue
        matched_watch_slugs.append(watch.slug)
        matched_signals.extend(signals)

    if matched_watch_slugs:
        return RuleDecision(
            action="pass",
            would_drop=False,
            stage="signal_gate",
            reason=f"signal_match:{matched_watch_slugs[0]}",
            matched_signals=matched_signals[:6],
        )

    if neg_rejected_any:
        return _drop("signal_gate", "signal_gate:negative_example")

    return _drop("signal_gate", "no_signal:strict_gate")
