"""Decode only explicitly declared photo inputs, with bounded work and no content judgment."""

from __future__ import annotations

import re
import warnings
from io import BytesIO
from pathlib import Path

import fitz
from PIL import Image, UnidentifiedImageError

from documents.input_formats import PHOTO_SUFFIXES, PICTURE_FORMATS

_MAX_SOURCE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_MAX_DIMENSION = 16384
_MAX_IMAGE_PIXELS = 32_000_000
_MAX_TOTAL_PIXELS = 128_000_000
_MAX_PDF_PAGES = 256
_MAX_IMAGES = 256


class _PhotoLimit(Exception):
    pass


def _check(label: str, value: int, maximum: int, unit: str, *, cumulative: bool = False) -> None:
    if value <= maximum:
        return
    bound = "至少 " if cumulative else ""
    limit = f"{maximum:,} {unit}"
    if unit == "字节":
        limit += f"（{maximum / 1024**2:g} MiB）"
    action = "请降低单张图片的分辨率或大小" if label in ("单图大小", "单边长度", "单图像素") else "请分成多份提交"
    raise _PhotoLimit(f"样品照片的{label}为{bound}{value:,} {unit}，上限 {limit}。{action}。扫描报告请改选普通文档。")


def _dimensions(width: int, height: int) -> int:
    if width <= 0 or height <= 0:
        raise ValueError("empty image")
    _check("单边长度", max(width, height), _MAX_DIMENSION, "像素")
    _check("单图像素", width * height, _MAX_IMAGE_PIXELS, "像素")
    return width * height


def _decode(content: bytes, expected: str | None = None) -> int:
    _check("单图大小", len(content), _MAX_IMAGE_BYTES, "字节")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(content)) as picture:
            if expected is not None and picture.format != expected:
                raise ValueError("image carrier mismatch")
            pixels = _dimensions(*picture.size)
            if getattr(picture, "n_frames", 1) != 1:
                raise ValueError("photo input requires one frame")
            # verify() alone does not decode all image data.
            picture.load()
            return pixels


def _failure(reason: str, state: str = "invalid") -> dict:
    return {"state": state, "reasons": [reason], "image_count": 0}


def validate_photo_input(filename: str, content: bytes) -> dict:
    """Return valid/invalid/error without a business judgment or external IO."""
    suffix = Path(filename).suffix.casefold()
    if suffix not in PHOTO_SUFFIXES:
        formats = "、".join(dict.fromkeys(PICTURE_FORMATS.values()))
        return _failure(f"样品照片仅支持 {formats} 或含照片的 PDF。照片集合请逐文件上传。")
    try:
        _check("原件大小", len(content), _MAX_SOURCE_BYTES, "字节")
        if suffix in PICTURE_FORMATS:
            _decode(content, PICTURE_FORMATS[suffix])
            count = 1
        else:
            count = pixels = 0
            seen = set()
            with fitz.open(stream=content, filetype="pdf") as document:
                if document.needs_pass or document.is_encrypted:
                    return _failure("样品照片 PDF 已加密，请提供未加密的原件。")
                if not document.is_pdf or document.is_repaired or document.page_count == 0:
                    return _failure("样品照片 PDF 损坏或格式不符，请重新导出。")
                _check("PDF 页数", document.page_count, _MAX_PDF_PAGES, "页")
                for page in document:
                    images = page.get_images(full=True)
                    if not images:
                        return _failure(f"样品照片 PDF 第 {page.number + 1} 页没有内嵌照片。请改选普通文档或上传照片原件。")
                    for image in images:
                        xref, _mask, width, height = image[:4]
                        _dimensions(width, height)
                        if xref in seen:
                            continue
                        seen.add(xref)
                        count += 1
                        _check("内嵌图片数", count, _MAX_IMAGES, "张", cumulative=True)
                        decoded = document.extract_image(xref)
                        if not decoded or not decoded.get("image"):
                            raise ValueError("unreadable PDF image")
                        pixels += _decode(decoded["image"])
                        _check("累计像素", pixels, _MAX_TOTAL_PIXELS, "像素", cumulative=True)
                    scale = min(1.0, (2_000_000 / max(1, page.rect.width * page.rect.height)) ** 0.5, _MAX_DIMENSION / max(1, page.rect.width, page.rect.height))
                    if not page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).samples:
                        raise ValueError("empty rendered page")
                if document.is_repaired:
                    raise ValueError("repaired PDF")
    except _PhotoLimit as exc:
        return _failure(str(exc), "error")
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        # Pillow can stop before it returns the dimensions. Never expose a decoder message.
        measured = re.search(r"\(([\d,]+) pixels\)", str(exc))
        if measured:
            try:
                _check("单图像素", int(measured[1].replace(",", "")), _MAX_IMAGE_PIXELS, "像素")
            except _PhotoLimit as limit:
                return _failure(str(limit), "error")
        return _failure(f"样品照片的单图像素超过安全读取限制，上限 {_MAX_IMAGE_PIXELS:,} 像素。请降低图片分辨率。", "error")
    except OSError as exc:
        if isinstance(exc, UnidentifiedImageError) or "truncated" in str(exc).casefold() or "broken data stream" in str(exc).casefold():
            return _failure("样品照片内容不完整或格式不符，请重新导出原件。")
        return _failure("样品照片暂时无法读取，请稍后重试。", "error")
    except (ValueError, fitz.FileDataError):
        return _failure("样品照片损坏或格式不符，请核对文件格式后重新导出为单帧图片或含照片的 PDF。")
    except Exception:
        return _failure("样品照片暂时无法读取，请稍后重试。", "error")
    return {"state": "valid", "reasons": [], "image_count": count}
