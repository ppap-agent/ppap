"""Read and locate the responsible signatures and acceptable imprints on a UAES order specification."""

from __future__ import annotations

from pathlib import Path

from documents.files.printed import PrintedPage, printed_blocks
from documents.model_access import ModelUnavailable
from documents.original import Original

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.order_spec import (
    OFFICE_FIELDS,
    PAGE_INVENTORY_PROMPT,
    SIGNER_LABELS,
    CropObservation,
    PageInventory,
    SignatureSlot,
)
from audit.checker_lib.uaes.visual import controlled_label
from audit.clauses import ClauseReadError, UnreadableOriginal
from audit.contracts import AuditInput
from audit.engine.rule_engine.context import ReadAbort
from audit.models import PdfPage
from audit.tools.signatures import Mark, PageMarks, SignatureFacts
from audit.tools.visual import VisualFactsUnavailable, read_visual_fields, transcribe, visual_frame


def label_text(label: str) -> str:
    return "".join(label.casefold().split())


def located(page, values: list[float]):
    import fitz

    x, y, r, b = values
    if not (0 <= x < r <= 1 and 0 <= y < b <= 1) or (r - x) * (b - y) >= 0.9:
        return None
    return fitz.Rect(x * page.rect.width, y * page.rect.height, r * page.rect.width, b * page.rect.height)


def stamp_crop(page, box):
    """Include a clipped edge only when the proposed crop isolates one printed image."""
    import fitz

    box_area = box.get_area()
    if box_area <= 0:
        return box
    images = [fitz.Rect(rect) & page.rect for kind, rect in page.get_bboxlog() if kind == "fill-image"]
    candidates = [
        image
        for image in images
        if image.get_area() > 0
        and ((image & box).get_area() > 0.5 * max(image.get_area(), box_area) or ((image & box).get_area() >= 0.75 * box_area and (image & box).get_area() >= 0.2 * image.get_area()))
    ]
    if len(candidates) > 1:

        def iou(rect):
            inter = (rect & box).get_area()
            union = rect.get_area() + box_area - inter
            return inter / union if union > 0 else 0.0

        smallest = min(candidates, key=lambda rect: rect.get_area())
        others = [rect for rect in candidates if rect is not smallest]
        if all(smallest.get_area() < 0.8 * other.get_area() and iou(smallest) > iou(other) for other in others):
            candidates = [smallest]
    return candidates[0] | box if len(candidates) == 1 else box


def upright(page):
    return [(s["text"].strip(), s["bbox"]) for b in printed_blocks(page) for line in b.get("lines", []) if line["dir"][0] > 0.99 for s in line["spans"] if s["text"].strip()]


def revision_rows(page, spans):
    """Read filled revision rows from their actual grid. Keep watermark text outside the cells' evidence."""
    import fitz

    names = ("修订", "日期", "编制", "校对", "审核", "标准化", "批准")
    if not {"修订", "编制", "校对"}.issubset({v for v, _ in spans}):
        return [], []
    boxes, notes = [], []
    for table in page.find_tables().tables:

        def contents(cell):
            if cell is None:
                return []
            rect = fitz.Rect(cell)
            return [v for v, (x, y, r, b) in spans if rect.contains(fitz.Point((x + r) / 2, (y + b) / 2))]

        if not table.rows:
            continue
        header = [contents(c) for c in table.rows[0].cells]
        if any(any(side in label_text(v) for group in SIGNER_LABELS.values() for side in group) for col in header for v in col):
            continue
        index = {name: i for i, labels in enumerate(header) for name in names if name in labels}
        if not {"修订", "编制", "校对"}.issubset(index):
            continue
        boxes.append(fitz.Rect(table.bbox))
        for row in table.rows[1:]:
            values = {k: " ".join(contents(row.cells[i])) for k, i in index.items()}
            if values["修订"] and values["编制"]:
                notes.append((row.bbox, "，".join(f"{k}：{v}" for k, v in values.items() if v)))
    return boxes, notes


def _unavailable(exc: Exception) -> bool:
    return isinstance(exc, VisualFactsUnavailable) or isinstance(exc, ReadAbort) and exc.status == "UNABLE" or isinstance(exc, ModelUnavailable) and exc.code in ModelUnavailable.UNGRANTED


def confirm_box(page, box, kind, state):
    import fitz

    scale = min(3, 1400 / max(box.width, box.height))
    image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=box, alpha=False).tobytes("png")
    desc = {
        "supplier_slot": "明确供方标记的负责人签字栏",
        "customer_slot": "明确需方标记的负责人签字栏",
        "controlled_stamp": "受控章印迹（含半透明电子受控章，即使与表格线或工程图线条叠压），章内受控标识（如受控、CONTROLLED、EN 受控、EN CONTROL）可辨认，不是普通表格标签、账号水印或商标",
        "contract_seal": "写有合同字样的真实印章，且在图中可见的供方签署栏",
        "unreadable_stamp": "确实有疑似实体印迹图形，但印内标识客观不可辨，不是空栏、商标、水印或裁切不全",
    }
    states = {"signed": "栏内有人签名", "blank": "整个签署格可见且空白未签", "visible": "印迹可见"}
    try:
        raw = transcribe(
            [image],
            f"只查本局部是否能直接看到：{desc[kind]}，{states[state]}。不清楚填null。",
            CropObservation,
            frames=(visual_frame(PdfPage(page=page.number + 1, region=tuple(box))),),
        )
    except (ReadAbort, ModelUnavailable, VisualFactsUnavailable) as exc:
        if not _unavailable(exc):
            raise
        return False
    return raw.visible is True


def _page_signatures(path: Path, witness) -> tuple[tuple[PageMarks, ...], str]:
    import fitz

    pages: list[PageMarks] = []
    failures: list[Exception] = []
    with fitz.open(path) as doc:
        # Inventory every native page before any model call; never send a scanned or rotated page.
        legal, internal, native_roles = [], {}, {}
        for page in doc:
            n = page.number + 1
            spans = upright(page)
            if page.rotation or not spans or any(fitz.Rect(img["bbox"]).get_area() >= 0.9 * page.rect.get_area() for img in page.get_image_info()):
                continue
            legal.append(n)
            internal[n], revisions = revision_rows(page, spans)
            native_roles[n] = [(v, fitz.Rect(b)) for v, b in spans if any(t in label_text(v) for group in SIGNER_LABELS.values() for t in group)]
            if revisions:
                view = PrintedPage(page)
                for bbox, _ in revisions:
                    witness({"kind": "pdf_region", "page": n, "bbox": list(bbox), "coordinate_system": "pdf_points_unrotated"}, view.text(bbox))

        def local_read(page, box, kind, state):
            try:
                return confirm_box(page, box, kind, state)
            except Exception as exc:
                failures.append(exc)
                return False

        for i in range(0, len(legal), 4):
            numbers = legal[i : i + 4]
            images = []
            for n in numbers:
                p = doc[n - 1]
                scale = min(2.2, 1900 / max(p.rect.width, p.rect.height))
                images.append(p.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png"))
            try:
                response = transcribe(
                    images,
                    PAGE_INVENTORY_PROMPT.format(pages="、".join(map(str, numbers))),
                    PageInventory,
                    name="order_fields",
                    frames=tuple(visual_frame(PdfPage(page=page_number)) for page_number in numbers),
                )
            except Exception as exc:
                failures.append(exc)
                # A failed grant or service is not expected to recover within this clause: the rest stays unread.
                break
            for n in numbers:
                matches = [row for row in response.pages if row.page == n]
                if len(matches) != 1:
                    continue
                row, page = matches[0], doc[n - 1]
                # Whether an object located on this page was left unconfirmed: [responsibility slots, imprints].
                doubt = [False, False]
                verified = []
                for obj in row.objects:
                    kind, state = obj.kind, obj.state
                    box = located(page, obj.bbox)
                    label = label_text(obj.label)
                    domain = int(not isinstance(obj, SignatureSlot))
                    if box is None:
                        doubt[domain] = True
                        continue
                    if isinstance(obj, SignatureSlot):
                        # The local role must be visible, not invented from the document owner. An actual
                        # internally-labelled revision row cannot be reclassified as a supplier blank.
                        role = next((t for t in SIGNER_LABELS[kind] if t in label), None)
                        if not role or state not in {"signed", "blank"} or any((rect & box).get_area() > 0.5 * box.get_area() for rect in internal[n]):
                            doubt[0] = True
                            continue
                        if not local_read(page, box, kind, state):
                            doubt[0] = True
                            continue
                    elif (
                        state != "visible"
                        or (kind == "controlled_stamp" and not controlled_label(obj.label))
                        or (kind == "contract_seal" and not (any(t in label for t in SIGNER_LABELS["supplier_slot"]) and any(t in label for t in ("合同", "contract"))))
                    ):
                        doubt[1] = True
                        continue
                    else:
                        if kind == "controlled_stamp":
                            box = stamp_crop(page, box)
                        if not local_read(page, box, kind, state):
                            doubt[1] = True
                            continue
                    source = witness({"kind": "pdf_region", "page": n, "bbox": list(box), "coordinate_system": "pdf_points_unrotated"}, f"{obj.label}：{state}", visual=True)
                    verified.append((kind, state, box, source))
                # Conflicting observations at the same located slot cannot prove it is signed OR blank.
                marks = []
                for kind, state, box, source in verified:
                    if kind in SIGNER_LABELS and any(k == kind and s != state and (b & box).get_area() > 0.5 * min(b.get_area(), box.get_area()) for k, s, b, _ in verified):
                        doubt[0] = True
                    else:
                        marks.append(Mark(kind, state, source))
                # A native role-labelled signature field that the visual inventory missed is an unconfirmed slot on this
                # page; mere mentions of suppliers in technical prose do not count.
                for text, rect in native_roles[n]:
                    if any(t in label_text(text) for t in ("签字", "签名", "签署", "signature")) and not any(kind in SIGNER_LABELS and box.intersects(rect) for kind, _, box, _ in verified):
                        doubt[0] = True
                # The page's slots are inventoried only by "absent" with no slot listed, or "present" with slots
                # listed (each confirmed above); "unclear", another answer or a contradiction stays unconfirmed.
                party = row.party_slots
                listed = any(isinstance(obj, SignatureSlot) for obj in row.objects)
                doubt[0] |= party not in {"present", "absent"} or (party == "absent") == listed
                doubt[1] |= not row.seals_complete
                slots = "有未核实处" if doubt[0] else "未设" if party == "absent" else "均已核实"
                page_source = witness({"kind": "pdf_page", "page": n}, f"本页已看过：供需责任签署栏{slots}；印迹{'有未核实处' if doubt[1] else '均已核实'}", visual=True)
                pages.append(PageMarks(n, tuple(marks), None if doubt[0] else page_source, None if doubt[1] else page_source))
            if failures:
                break
    failure = "原件图像请求失败，未据此判定无章或未签。" if failures and not _unavailable(failures[0]) else ""
    return tuple(pages), failure


def read_signatures(doc: Original, item: AuditInput) -> SignatureFacts:
    reads = OriginalReads(doc)
    if doc.path.suffix.lower() == ".pdf":
        try:
            pages, failure = _page_signatures(doc.path, reads.record)
        except (OSError, RuntimeError, ValueError) as exc:
            if not reads.sources:
                raise UnreadableOriginal("无法读取PDF原件，未取得审核结论。", reads.evidence) from exc
            raise ClauseReadError("ORD:1 无法完成PDF原件读取，未取得审核结论。", reads.evidence, checks_performed=len(reads.sources), priority="P1") from exc
        return SignatureFacts(pages, reads.evidence, failure)
    reading, error = read_visual_fields(item, OFFICE_FIELDS, native=False, existential_fields=tuple(OFFICE_FIELDS))
    reads.include(reading.sources)
    return SignatureFacts(error or reading, reads.evidence)
