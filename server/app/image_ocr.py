"""Local, opt-in OCR for staff reviewing a single case."""
import io
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from threading import BoundedSemaphore

from fastapi import HTTPException

from . import config

MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 8_000_000
_SLOTS = BoundedSemaphore(2)
FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG"}


def settings():
    if config.DEMO_MODE or config.env("CASE_OCR_ENABLED") != "1":
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    executable = shutil.which(config.env("CASE_OCR_EXECUTABLE", "tesseract"))
    languages = config.env("CASE_OCR_LANGUAGES", "eng")
    if not executable or not re.fullmatch(r"[a-z_]{2,16}(\+[a-z_]{2,16}){0,2}", languages):
        return None
    return executable, languages, Image


def recognize(raw, mime):
    configured = settings()
    if not configured:
        raise HTTPException(404, "图片识别未配置")
    if mime not in FORMATS:
        raise HTTPException(415, "只支持 PNG 或 JPEG")
    if not 0 < len(raw) <= MAX_BYTES:
        raise HTTPException(413, "图片大小需在 5 MB 以内")
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(503, "图片识别当前繁忙", headers={"Retry-After": "2"})
    executable, languages, image = configured
    try:
        try:
            with image.open(io.BytesIO(raw), formats=[FORMATS[mime]]) as original:
                if original.width * original.height > MAX_PIXELS or getattr(original, "n_frames", 1) != 1:
                    raise HTTPException(413, "只支持单帧、800 万像素以内的图片")
                clean = io.BytesIO()
                raster = original.convert("L")
                raster.info.clear()
                raster.save(clean, format="PNG")
        except (OSError, ValueError, image.DecompressionBombError):
            raise HTTPException(415, "无法读取此图片") from None
        with tempfile.TemporaryDirectory(prefix="case-ocr-") as directory:
            output = Path(directory, "result")
            try:
                subprocess.run([executable, "stdin", str(output), "-l", languages, "--psm", "6"],
                               input=clean.getvalue(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               cwd=directory, timeout=10, check=True)
                with output.with_suffix(".txt").open(encoding="utf-8", errors="replace") as result:
                    text = result.read(12_001).strip()
            except (OSError, subprocess.SubprocessError):
                raise HTTPException(503, "图片识别暂不可用") from None
        return {"text": text[:12_000], "truncated": len(text) > 12_000, "status": "needs_human_review"}
    finally:
        _SLOTS.release()
