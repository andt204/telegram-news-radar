"""URL canonicalization, blacklist filtering, and cross-source fuzzy deduplication."""

from dataclasses import dataclass
import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from rapidfuzz import fuzz

from app.models.schemas import RawPost

_TRACKING_PARAM_PREFIXES = ("utm_", "mtm_", "pk_")
_TRACKING_PARAM_EXACT = {
    "ref",
    "ref_src",
    "fbclid",
    "gclid",
    "igshid",
    "si",
    "mc_cid",
    "mc_eid",
    "yclid",
    "spm",
}


def canonicalize_url(url: str) -> str:
    """Normalize a URL by removing tracking params and standardizing casing/slashes."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return cleaned
    if not parsed.scheme or not parsed.netloc:
        return cleaned

    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")

    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith(_TRACKING_PARAM_PREFIXES)
        and k.lower() not in _TRACKING_PARAM_EXACT
    ]
    kept_params.sort(key=lambda item: (item[0], item[1]))
    query = urlencode(kept_params)

    return urlunparse((scheme, netloc, path, "", query, ""))


def extract_clean_title(post: RawPost) -> str:
    """Return post title or fallback to the first non-empty content line."""
    if post.title.strip():
        return re.sub(r"\s+", " ", post.title.strip())[:240]
    for line in post.content.splitlines():
        stripped = line.strip()
        if stripped:
            return re.sub(r"\s+", " ", stripped)[:240]
    return ""


def compute_title_hash(title: str) -> str:
    """Compute a short deterministic hash of a normalized title."""
    normalized = re.sub(r"\s+", " ", title.strip().lower())
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


@dataclass(slots=True)
class FilterDecision:
    """Result from pre-AI deduplication and noise filtering."""

    passed: bool
    reason: str
    canonical_url: str
    title_hash: str
    clean_title: str


def check_post_filter(
    post: RawPost,
    blocked_keywords: list[str],
    recent_posts: list[tuple[str, str]],
    similarity_threshold: int = 85,
) -> FilterDecision:
    """Run noise, keyword blacklist, canonical URL, and fuzzy title deduplication."""
    clean_title = extract_clean_title(post)
    canonical_url = canonicalize_url(post.url)
    title_hash = compute_title_hash(clean_title)

    combined_text = f"{post.title}\n{post.content}".strip()
    if len(combined_text) < 20 and not canonical_url and not post.media_paths:
        return FilterDecision(
            passed=False,
            reason="noi dung qua ngan/rong",
            canonical_url=canonical_url,
            title_hash=title_hash,
            clean_title=clean_title,
        )

    lowered = combined_text.lower()
    for kw in blocked_keywords:
        cleaned_kw = kw.strip().lower()
        if cleaned_kw and cleaned_kw in lowered:
            return FilterDecision(
                passed=False,
                reason=f"chua tu khoa chan '{cleaned_kw}'",
                canonical_url=canonical_url,
                title_hash=title_hash,
                clean_title=clean_title,
            )

    for prev_url, prev_title in recent_posts:
        if canonical_url and prev_url and canonical_url == prev_url:
            return FilterDecision(
                passed=False,
                reason="trung URL bai viet trong 48h",
                canonical_url=canonical_url,
                title_hash=title_hash,
                clean_title=clean_title,
            )
        if clean_title and prev_title and len(clean_title) >= 15 and len(prev_title) >= 15:
            score = fuzz.token_set_ratio(clean_title.lower(), prev_title.lower())
            if score >= similarity_threshold:
                return FilterDecision(
                    passed=False,
                    reason=f"trung tieu de ({score:.0f}%)",
                    canonical_url=canonical_url,
                    title_hash=title_hash,
                    clean_title=clean_title,
                )

    return FilterDecision(
        passed=True,
        reason="ok",
        canonical_url=canonical_url,
        title_hash=title_hash,
        clean_title=clean_title,
    )
