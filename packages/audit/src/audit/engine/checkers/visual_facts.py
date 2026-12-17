"""Rule-driven native facts and dedicated OCR Responses observations."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import fitz
from documents.files.printed import PrintedPage, printed_blocks
from documents.images import visible_rgb

from audit.engine.checkers.pdf_field_region import DISPOSITION_FIELDS as _DISPOSITION_FIELDS
from audit.engine.checkers.pdf_field_region import pdf_field_region
from audit.tools.visual import VisualFactsUnavailable, original_region_pixels

_SEAL_FIELDS = frozenset({"seal", "psw_stamp_present", "controlled_stamp"})
_NATIVE_DISPOSITION_TOKEN = re.compile(
    r"认可情况[：:]?|提交结果|供方声明|经授权的供方代表签字|这些结果均满足所有图纸和规范要求|[□☐☑☒✓✔√■](?:条件批准|批准|拒绝|尺寸测量|外观标准|材料和功能试验|统计过程数据|是)"
)


def _native_disposition_texts(page):
    """Use original character geometry; never attach an isolated nearby mark."""
    entries = []
    blocks = list(printed_blocks(page, raw=True))
    all_chars = [char for block in blocks for line in block["lines"] for span in line["spans"] for char in span["chars"]]
    overlays = []
    for drawing in page.get_drawings():
        rect = fitz.Rect(drawing["rect"])
        padding = max(0.5, float(drawing.get("width") or 0) / 2)
        overlays.append(rect + (-padding, -padding, padding, padding))
    overlays.extend(fitz.Rect(image["bbox"]) for image in page.get_image_info())
    overlays.extend(annotation.rect for annotation in (page.annots() or ()))
    widgets = [widget.rect for widget in (page.widgets() or ())]
    overlays.extend(widgets)
    for block in blocks:
        for line in block.get("lines", []):
            direction = line.get("dir", (1, 0))
            if abs(direction[0] - 1) > 0.01 or abs(direction[1]) > 0.01:
                continue
            chars = [char for span in line.get("spans", []) for char in span.get("chars", []) if not char["c"].isspace()]
            if any(len(char["c"]) != 1 for char in chars):
                continue
            text = "".join(char["c"] for char in chars)
            for match in _NATIVE_DISPOSITION_TOKEN.finditer(text):
                selected = chars[match.start() : match.end()]
                boxes = [char["bbox"] for char in selected]
                if match[0][0] in "□☐☑☒✓✔√■":
                    mark = fitz.Rect(boxes[0])
                    if match[0][0] == "■":
                        # A printed square alone cannot decide a separate interactive control beside this option.
                        option = (mark | fitz.Rect(boxes[-1])) + (-mark.height, 0, mark.height, 0)
                        if any(option.intersects(widget) for widget in widgets):
                            continue
                    other_ink = (fitz.Rect(char["bbox"]) for char in all_chars if char is not selected[0] and char not in selected[1:] and char["c"].strip())
                    if any(not (mark & overlay).is_empty for overlay in overlays) or any(not (mark & box).is_empty for box in other_ink):
                        # A text-layer empty glyph can have a separate tick on
                        # top. Text alone cannot establish the rendered state.
                        continue
                # The attached glyph and its label must be physically adjacent.
                if any(b[0] < a[0] - 1 or b[0] - a[2] > 1.5 * max(a[3] - a[1], b[3] - b[1]) for a, b in zip(boxes, boxes[1:])):
                    continue
                entries.append(
                    {
                        "index": len(entries),
                        "text": match[0],
                        "source": "native_pdf",
                        "pdf_bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)],
                    }
                )
    return entries


_EXISTENCE_FIELDS = frozenset({"seal", "controlled_stamp", "authorization_table_present", "authorization_company_stamp_present", "before", "during", "after"})


_MAX_SUBMISSION_OPTIONS = 12


def _submission_option_regions(page, section):
    """Each reason's box with its label: forms exported from Excel keep these boxes as tiny images, unreadable in the whole section."""
    boxes: list[fitz.Rect] = []
    for item in page.get_image_info():
        mark = fitz.Rect(item["bbox"])
        if not (4 <= mark.width <= 16 and 4 <= mark.height <= 16 and mark.intersects(section)):
            continue
        if not any(abs(mark.x0 - box.x0) < 3 and abs(mark.y0 - box.y0) < 3 for box in boxes):
            boxes.append(mark)
    return [fitz.Rect(box.x0 - 3, box.y0 - 3, box.x1 + 70, box.y1 + 3) & section for box in sorted(boxes, key=lambda box: (box.x0, box.y0))]


def _is_neutral(rgb):
    return rgb is None or max(rgb) - min(rgb) < 0.02


def _region_may_hold_stamp(page: fitz.Page, region: fitz.Rect) -> bool:
    """A stamp is an image, annotation, curve or coloured mark; black or white rectangles and text are form structure."""
    marks = [fitz.Rect(item["bbox"]) for item in page.get_image_info()]
    marks.extend(item.rect for item in (*(page.annots() or ()), *(page.widgets() or ())))
    if any(mark.intersects(region) for mark in marks):
        return True
    for drawing in page.get_drawings():
        if fitz.Rect(drawing["rect"]).intersects(region) and (any(item[0] != "re" for item in drawing["items"]) or not _is_neutral(drawing.get("fill")) or not _is_neutral(drawing.get("color"))):
            return True
    obscured: list[fitz.Rect] = []
    spans = (span for block in printed_blocks(page, clip=region, obscured=obscured) for line in block["lines"] for span in line["spans"])
    return any(not _is_neutral(fitz.sRGB_to_pdf(span["color"])) for span in spans) or any(region.intersects(box) for box in obscured)


def _pdf_images(audit, pages: Sequence[int], digest: str, fields=None, *, detail_region: fitz.Rect | None = None):
    from audit.engine.checkers.ocr_visual_facts import OcrImage

    images = []
    context = {}
    with fitz.open(audit.file_url) as document:
        if document.needs_pass or len(pages) > 10 or any(type(page) is not int or not 1 <= page <= len(document) for page in pages):
            raise VisualFactsUnavailable("原页范围或访问权限尚不能确认。")
        for number in pages:
            page = document[number - 1]
            # Render in the original, unrotated PDF coordinate frame. Only this
            # private in-memory document is changed; source bytes stay frozen.
            page.set_rotation(0)
            requested = set(fields or ())
            view = PrintedPage(page)
            primary = pdf_field_region(page, fields, view=view)
            context[f"pdf:{number}"] = view.text(None if primary == page.rect else primary)
            regions = [(primary, True)]
            psw_fields = {"psw_stamp_present", "psw_stamp_ending_text", "authorized_signature_present"}
            labels = {}
            if requested.intersection(psw_fields):
                labels["经授权的供方代表签字"] = 70
            if requested.intersection(_DISPOSITION_FIELDS):
                labels["认可情况"] = 20
            if requested.intersection({"approval_date", "comments_present"}):
                labels["认可情况"] = 70
            if requested.intersection({"dimensional_checked", "appearance_checked", "material_functional_checked", "statistical_checked", "requirements_yes_checked"}):
                labels["提交结果"] = 70
            if requested.intersection({"submission_any_checked", "submission_other_present"}):
                labels["提交原因"] = 70
            if any(field.startswith("authorization_") for field in requested):
                labels["部门章授权声明"] = 200
            located_regions = []
            for label, height in labels.items():
                for found in view.search(label):
                    margin_above = 25 if label == "经授权的供方代表签字" else 8
                    clip = fitz.Rect(max(0, found.x0 - 12), max(0, found.y0 - margin_above), page.rect.x1, min(page.rect.y1, found.y1 + height))
                    if not clip.is_empty:
                        regions.append((clip, False))
                        located_regions.append(clip)
            for image in page.get_image_info():
                bounds = fitz.Rect(image["bbox"]) & page.rect
                if not 400 <= bounds.width * bounds.height <= page.rect.width * page.rect.height / 5:
                    continue
                # Local source-composite views only improve requested regions.
                # Shape chooses a magnification crop, never a seal verdict.
                if primary != page.rect and not bounds.intersects(primary):
                    continue
                if labels and primary == page.rect and not any(bounds.intersects(region) for region in located_regions):
                    continue
                if requested.intersection(psw_fields) and not 0.8 <= bounds.width / bounds.height <= 1.25:
                    continue
                if requested and not labels and not requested.issubset(_SEAL_FIELDS):
                    continue
                crop = bounds + (-2, -2, 2, 2) & page.rect
                if requested and requested.issubset(_SEAL_FIELDS):
                    # A clipped edge stamp may be only a narrow strip. Preserve
                    # adjacent page context in a square view instead of sending
                    # an extreme aspect ratio to the image reader.
                    side = max(crop.width, crop.height)
                    x = max(0, min((crop.x0 + crop.x1 - side) / 2, page.rect.width - side))
                    y = max(0, min((crop.y0 + crop.y1 - side) / 2, page.rect.height - side))
                    crop = fitz.Rect(x, y, min(page.rect.width, x + side), min(page.rect.height, y + side))
                regions.append((crop, False))
            # Every planned page keeps its full context; local views share a
            # finite total pixel allocation rather than multiplying it.
            page_regions = [(primary, True)] if primary != page.rect else regions[:7]
            if primary != page.rect and requested.issubset(_DISPOSITION_FIELDS):
                # Keep each option and its preceding checkbox together. A long
                # row makes the small marks unreadable after image scaling.
                conditional = view.search("条件批准")
                option_regions = []
                for label in ("批准", "条件批准", "拒绝"):
                    matches = [box for box in view.search(label) if box.intersects(primary)]
                    if label == "批准":
                        matches = [box for box in matches if not any(box.intersects(other) for other in conditional)]
                    for box in matches:
                        option_regions.append((fitz.Rect(max(primary.x0, box.x0 - box.height * 4), primary.y0, min(primary.x1, box.x1 + box.height), primary.y1), True))
                if len(option_regions) == 3:
                    page_regions = option_regions
            option_views = []
            if primary != page.rect and requested.issubset({"submission_any_checked", "submission_other_present"}):
                option_views = _submission_option_regions(page, primary)[:_MAX_SUBMISSION_OPTIONS]
                page_regions = [*page_regions, *((region, False) for region in option_views)]
            if detail_region is not None:
                if len(pages) != 1 or detail_region.is_empty or not page.rect.contains(detail_region):
                    raise VisualFactsUnavailable("原页局部图超出已定位的范围。")
                page_regions = [(page.rect, True), (detail_region, True)]
            pixel_budget = min(12_000_000, 32_000_000 / len(pages) / len(page_regions))
            for bounds, complete in page_regions:
                area = bounds.width * bounds.height
                if not math.isfinite(area) or area <= 0:
                    raise VisualFactsUnavailable("原页区域尺寸无效。")
                local_scale = 8 if requested and requested.issubset(_SEAL_FIELDS) else 12 if bounds in option_views else 4
                base_scale = 12 if detail_region is not None and bounds == detail_region else 1.5 if complete and primary == page.rect else local_scale
                scale = min(base_scale, math.sqrt(pixel_budget / area), 4096 / max(bounds.width, bounds.height))

                def render(page=page, scale=scale, bounds=bounds):
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=bounds, alpha=False)
                    return pixmap.tobytes("png"), pixmap.width, pixmap.height

                pixels, width, height = original_region_pixels(Path(audit.file_url), (digest, number, tuple(bounds), scale), render)
                images.append(
                    OcrImage(
                        pixels,
                        {
                            "kind": "pdf_region",
                            "page": number,
                            "bbox": list(bounds),
                            "coordinate_system": "pdf_points_unrotated",
                            "source_sha256": digest,
                            "file_version_id": audit.audit_id,
                            "scope": f"pdf:{number}",
                            "context": complete,
                            "located_region": True,
                        },
                        width,
                        height,
                    )
                )
    return images, context


def _source_identity(audit, cache):
    path = Path(audit.file_url)
    if path.suffix.casefold() not in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
        raise VisualFactsUnavailable("这份原件没有能定位的页面图片证据，需人工核对。")
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    expected = (audit.file_metadata or {}).get("source_sha256") or (audit.file_metadata or {}).get("sha256")
    key = ("frozen_source", audit.audit_id)
    if (expected and expected != digest) or (key in cache and cache[key] != digest):
        raise ValueError("Frozen PDF identity changed")
    cache[key] = digest
    return digest


def _ocr_pdf_facts(audit, fields, witness, *, pages, cache, detail_region=None):
    from documents.ocr.env import ocr_policy_identity

    from audit.engine.checkers.ocr_visual_facts import observe_ocr_images
    from audit.engine.rule_engine import ReadAbort

    digest = _source_identity(audit, cache)
    policy = ocr_policy_identity()
    identity_key = ("ocr_policy", audit.audit_id)
    if identity_key in cache and cache[identity_key] != policy:
        raise ValueError("OCR configuration changed during the audit")
    cache[identity_key] = policy
    key = ("ocr_visual", digest, tuple(pages), tuple(sorted(fields.items())), tuple(detail_region) if detail_region is not None else None)
    if key not in cache:
        observations = []
        try:
            images, context = _pdf_images(audit, pages, digest, fields, detail_region=detail_region)
            facts = observe_ocr_images(
                images,
                fields,
                lambda *args, **kwargs: observations.append((args, kwargs)),
                context_by_scope=context,
                any_fields=_EXISTENCE_FIELDS,
                request_cache=cache,
            )
            _source_identity(audit, cache)
            cache[key] = (facts, observations)
        except ReadAbort as exc:
            cache[key] = VisualFactsUnavailable(exc.message) if exc.status == "UNABLE" else exc
        except Exception as exc:
            cache[key] = exc
    value = cache[key]
    if isinstance(value, Exception):
        raise value
    facts, observations = value
    for args, kwargs in observations:
        witness(*args, **kwargs)
    return dict(facts)


def _raster_visual_facts(audit, fields, witness, cache):
    from io import BytesIO

    from PIL import Image

    from audit.engine.checkers.ocr_visual_facts import OcrImage, observe_ocr_images

    digest = _source_identity(audit, cache)
    key = ("ocr_raster", digest, tuple(sorted(fields.items())))
    if key not in cache:
        observations = []
        try:
            with Image.open(audit.file_url) as image:
                if getattr(image, "n_frames", 1) != 1:
                    raise VisualFactsUnavailable("多帧图像尚无明确逐帧范围。")
                width, height = image.size
                if width * height > 12_000_000:
                    raise VisualFactsUnavailable("原始图像像素超出本次有界读取范围。")
                image.load()
                resized = visible_rgb(image)
                resized.thumbnail((4096, 4096))
                if resized.width * resized.height > 12_000_000:
                    factor = math.sqrt(12_000_000 / (resized.width * resized.height))
                    resized = resized.resize((max(1, int(resized.width * factor)), max(1, int(resized.height * factor))))
                output = BytesIO()
                resized.save(output, format="PNG")
            frames = [
                OcrImage(
                    output.getvalue(),
                    {
                        "kind": "image_region",
                        "scope": "image:1",
                        "context": True,
                        "bbox": [0, 0, width, height],
                        "coordinate_system": "image_pixels",
                        "file_version_id": audit.audit_id,
                        "source_sha256": digest,
                    },
                    resized.width,
                    resized.height,
                )
            ]
            facts = observe_ocr_images(frames, fields, lambda *args, **kwargs: observations.append((args, kwargs)), any_fields=_EXISTENCE_FIELDS)
            _source_identity(audit, cache)
            cache[key] = (facts, observations)
        except Exception as exc:
            cache[key] = exc
    value = cache[key]
    if isinstance(value, Exception):
        raise value
    facts, observations = value
    for args, kwargs in observations:
        witness(*args, **kwargs)
    return dict(facts)


def read_original_pdf_visual_facts(
    audit,
    fields: dict[str, str],
    witness,
    *,
    operation="v4_original_visual_facts",
    cache: dict[Any, Any] | None = None,
    source_pages: Sequence[int] | None = None,
    detail_region: fitz.Rect | None = None,
) -> dict[str, Any]:
    """Native facts first, then dedicated OCR observations.

    Callers may supply explicitly planned original page numbers. Otherwise the
    small source is covered as separate page scopes, with no guessed page role.
    """
    cache = {} if cache is None else cache
    if Path(audit.file_url).suffix.casefold() in {".png", ".jpg", ".jpeg", ".webp"}:
        if source_pages is not None and list(source_pages) != [1]:
            raise VisualFactsUnavailable("单张图像没有该原页范围。")
        return _raster_visual_facts(audit, fields, witness, cache)
    digest = _source_identity(audit, cache)
    with fitz.open(audit.file_url) as document:
        if source_pages is not None:
            pages = sorted(set(source_pages))
        elif len(document) <= 10:
            pages = list(range(1, len(document) + 1))
        else:
            return dict.fromkeys(fields)
        if not pages or len(pages) > 10 or any(type(number) is not int or not 1 <= number <= len(document) for number in pages):
            raise VisualFactsUnavailable("原页计划无效或超出有界读取范围。")
        result: dict[str, bool | None] = dict.fromkeys(fields)
        if _DISPOSITION_FIELDS.intersection(fields):
            from documents.pdf.observations import valid_pdf_bbox

            from audit.engine.checkers.psw_checkbox_evidence import read_disposition_facts

            by_page = []
            for number in pages:
                page = document[number - 1]
                native = read_disposition_facts(
                    [item for item in _native_disposition_texts(page) if valid_pdf_bbox(item["pdf_bbox"], page.rect.width, page.rect.height)],
                    lambda locator, excerpt, **kwargs: witness({**locator, "file_version_id": audit.audit_id}, excerpt, **kwargs),
                    page=number,
                    source_sha256=digest,
                )
                by_page.append(native)
            for field in _DISPOSITION_FIELDS.intersection(fields):
                values = [value[field] for value in by_page]
                if all(value is not None for value in values) and len(set(values)) == 1:
                    result[field] = values[0]
    unresolved = {field: description for field, description in fields.items() if result[field] is None}
    if not unresolved:
        return result
    # Seals, signatures, checkboxes, photos and graphic semantics go to the dedicated OCR model.
    observed = _ocr_pdf_facts(audit, unresolved, witness, pages=pages, cache=cache, detail_region=detail_region)
    result.update({field: value if type(value) is bool else None for field, value in observed.items()})
    return result
