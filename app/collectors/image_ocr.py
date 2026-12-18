"""Local CPU-friendly multi-language (VI/EN/ZH) ONNX OCR using RapidOCR PP-OCRv5."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import re
import threading
import time
from typing import TYPE_CHECKING, Any, Literal

from loguru import logger

from app.models.schemas import RawPost
from app.pipeline.rule_filter import count_non_url_alnum_cjk

if TYPE_CHECKING:
    from app.config import Settings

OCRLang = Literal["latin", "ch"]

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CH_SOURCE_HINTS = (
    "linuxdo",
    "linux.do",
    "geekwo",
    "geekicool",
    "v2ex",
    "羊毛",
    "福利",
)


@dataclass(slots=True)
class OCRResult:
    """Structured outcome returned after OCR extraction over a post's images."""

    text: str = ""
    lang: str = ""
    chars: int = 0
    duration_ms: int = 0
    images_processed: int = 0
    attempted: bool = False
    error: str = ""


def select_ocr_lang(source_name: str, text: str = "", url: str = "") -> OCRLang:
    """Choose 'ch' for Chinese sources/captions and 'latin' for Vietnamese/English."""
    if _CJK_RE.search(text or "") or _CJK_RE.search(source_name or ""):
        return "ch"
    hay = f"{source_name} {url}".lower()
    if any(hint in hay for hint in _CH_SOURCE_HINTS):
        return "ch"
    return "latin"


def _parse_rapidocr_output(output: Any, min_confidence: float) -> list[str]:
    """Extract cleaned lines passing confidence threshold from RapidOCR 3.x/2.x or test mocks."""
    if output is None:
        return []

    raw_pairs: list[tuple[str, float]] = []
    if hasattr(output, "txts"):
        txts = getattr(output, "txts", None)
        if not txts:
            return []
        scores = getattr(output, "scores", None) or ()
        for idx, txt in enumerate(txts):
            score = float(scores[idx]) if idx < len(scores) and scores[idx] is not None else 1.0
            raw_pairs.append((str(txt), score))
    else:
        items = output[0] if isinstance(output, tuple) and len(output) >= 1 else output
        if not items or not isinstance(items, (list, tuple)):
            return []
        for entry in items:
            if isinstance(entry, str):
                raw_pairs.append((entry, 1.0))
            elif isinstance(entry, (list, tuple)):
                if len(entry) >= 3:
                    raw_pairs.append((str(entry[1]), float(entry[2] or 0.0)))
                elif len(entry) == 2:
                    raw_pairs.append((str(entry[0]), float(entry[1] or 0.0)))

    lines: list[str] = []
    for raw_txt, conf in raw_pairs:
        if conf < min_confidence:
            continue
        cleaned = re.sub(r"\s+", " ", raw_txt).strip()
        if not cleaned:
            continue
        if lines and lines[-1] == cleaned:
            continue
        lines.append(cleaned)
    return lines


def _prepare_pil_image(path: Path, max_side: int) -> Any:
    """Open, EXIF-transpose, convert to RGB, and downscale large images cleanly."""
    from PIL import Image, ImageOps

    with Image.open(path) as opened:
        transposed = ImageOps.exif_transpose(opened)
        rgb = transposed.convert("RGB")
        if max_side > 0 and max(rgb.size) > max_side:
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
            rgb.thumbnail((max_side, max_side), resampling)
        else:
            rgb.load()
        return rgb


class LocalImageOCR:
    """Lazy-loading, serialized CPU ONNX RapidOCR wrapper for short/image-only posts."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        trigger_max_text_chars: int = 80,
        max_images_per_post: int = 2,
        min_confidence: float = 0.55,
        max_image_side: int = 1280,
        intra_op_threads: int = 4,
        engine_factory: Callable[[OCRLang], Any] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.trigger_max_text_chars = max(0, int(trigger_max_text_chars))
        self.max_images_per_post = max(1, int(max_images_per_post))
        self.min_confidence = max(0.0, min(1.0, float(min_confidence)))
        self.max_image_side = max(128, int(max_image_side))
        self.intra_op_threads = max(1, int(intra_op_threads))
        self._engine_factory = engine_factory
        self._engines: dict[str, Any] = {}
        self._init_lock = threading.Lock()
        self._async_sem = asyncio.Semaphore(1)

    @classmethod
    def from_settings(cls, settings: Settings) -> LocalImageOCR:
        return cls(
            enabled=settings.ocr_enabled,
            trigger_max_text_chars=settings.ocr_trigger_max_text_chars,
            max_images_per_post=settings.ocr_max_images_per_post,
            min_confidence=settings.ocr_min_confidence,
            max_image_side=settings.ocr_max_image_side,
        )

    def should_ocr(self, post: RawPost, *, title_override: str | None = None) -> bool:
        """Return True when OCR is enabled, post has images, and existing text is short."""
        if not self.enabled or not post.media_paths:
            return False
        raw_title = (title_override if title_override is not None else post.title) or ""
        return count_non_url_alnum_cjk(f"{raw_title}\n{post.content or ''}") < self.trigger_max_text_chars

    def _build_default_engine(self, lang: OCRLang) -> Any:
        from rapidocr import EngineType, LangCls, LangDet, LangRec, ModelType, OCRVersion, RapidOCR

        # Empirically, PP-OCRv5 latin rec drops base letters under stacked Vietnamese
        # diacritics, whereas PP-OCRv5 ch rec retains base Latin chars for ASCII folding
        # while reading Chinese natively, allowing one shared engine in RAM.
        del lang
        params = {
            "Global.log_level": "warning",
            "Global.text_score": self.min_confidence,
            "EngineConfig.onnxruntime.intra_op_num_threads": self.intra_op_threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            "Det.engine_type": EngineType.ONNXRUNTIME,
            "Det.lang_type": LangDet.MULTI,
            "Det.model_type": ModelType.MOBILE,
            "Det.ocr_version": OCRVersion.PPOCRV5,
            "Cls.engine_type": EngineType.ONNXRUNTIME,
            "Cls.lang_type": LangCls.CH,
            "Cls.model_type": ModelType.MOBILE,
            "Cls.ocr_version": OCRVersion.PPOCRV5,
            "Rec.engine_type": EngineType.ONNXRUNTIME,
            "Rec.lang_type": LangRec.CH,
            "Rec.model_type": ModelType.MOBILE,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
        }
        return RapidOCR(params=params)

    def _get_engine(self, lang: OCRLang) -> Any:
        cache_key: str = lang if self._engine_factory is not None else "shared"
        engine = self._engines.get(cache_key)
        if engine is not None:
            return engine
        with self._init_lock:
            engine = self._engines.get(cache_key)
            if engine is None:
                engine = (
                    self._engine_factory(lang)
                    if self._engine_factory is not None
                    else self._build_default_engine(lang)
                )
                self._engines[cache_key] = engine
            return engine

    def _extract_sync(self, paths: list[str], lang: OCRLang) -> OCRResult:
        t0 = time.monotonic()
        existing = [Path(p) for p in paths if p and Path(p).is_file()][: self.max_images_per_post]
        if not existing:
            return OCRResult(text="", lang=lang, chars=0, duration_ms=0, images_processed=0, attempted=False)

        try:
            engine = self._get_engine(lang)
        except Exception as exc:
            dur = int((time.monotonic() - t0) * 1000)
            logger.warning("LocalImageOCR init failed (lang={}, fail-open): {}", lang, exc)
            return OCRResult(
                lang=lang,
                duration_ms=dur,
                attempted=True,
                error=f"{type(exc).__name__}: {str(exc)[:180]}",
            )

        all_lines: list[str] = []
        processed = 0
        last_err = ""
        for img_path in existing:
            try:
                pil_img = _prepare_pil_image(img_path, self.max_image_side)
                output = engine(pil_img)
                processed += 1
                all_lines.extend(_parse_rapidocr_output(output, self.min_confidence))
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:160]}"
                logger.warning("OCR failed for '{}' (lang={}, fail-open): {}", img_path.name, lang, exc)

        joined = "\n".join(all_lines).strip()
        dur = int((time.monotonic() - t0) * 1000)
        return OCRResult(
            text=joined,
            lang=lang,
            chars=len(joined),
            duration_ms=dur,
            images_processed=processed,
            attempted=True,
            error="" if processed > 0 else last_err,
        )

    async def extract_text_from_paths(
        self, paths: list[str], *, lang: OCRLang = "latin"
    ) -> OCRResult:
        """Run OCR sequentially off the asyncio loop with fail-open error handling."""
        existing = [p for p in paths if p and Path(p).is_file()][: self.max_images_per_post]
        if not existing:
            return OCRResult(lang=lang, attempted=False)

        async with self._async_sem:
            return await asyncio.to_thread(self._extract_sync, existing, lang)
