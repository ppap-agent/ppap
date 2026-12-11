"""Read and locate the responsible signatures and acceptable imprints on a UAES order specification."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from documents.model_access import ModelUnavailable
from documents.original import Original

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.resources.order_spec import (
    IMPRINT_ROLES,
    OBJECT_KINDS,
    OFFICE_FIELDS,
    PAGE_INVENTORY_PROMPT,
    PAGE_INVENTORY_SCHEMA,
    SIGNATURE_ROLES,
    SIGNER_LABELS,
)
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clause_scope import ClauseScope
from audit.clauses import ClauseReadError, UnreadableOriginal, Verdict
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource
from audit.engine.rule_engine.context import GuardStop
from audit.tools.audit_diagnostics import visual_witnesses
from audit.tools.compare import all_of, any_of
from audit.tools.visual import VisualFactsUnavailable, is_present, transcribe


def label_text(label: str) -> str:
    return "".join(label.casefold().split())


def located(page, values):
    import fitz

    if not isinstance(values, list) or len(values) != 4 or not all(type(v) in {float, int} for v in values):
        return None
    x, y, r, b = values
    if not (0 <= x < r <= 1 and 0 <= y < b <= 1) or (r - x) * (b - y) >= 0.9:
        return None
    return fitz.Rect(x * page.rect.width, y * page.rect.height, r * page.rect.width, b * page.rect.height)


def upright(page):
    return [
        (s["text"].strip(), s["bbox"])
        for b in page.get_text("dict", flags=0)["blocks"]
        for line in b.get("lines", [])
        if line["dir"][0] > 0.99
        for s in line["spans"]
        if s["text"].strip() and s.get("alpha", 255)
    ]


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


def pages_text(numbers) -> str:
    """Every page, consecutive pages as a range: 第1–5、9、17页."""
    runs: list[list[int]] = []
    for n in sorted(set(numbers)):
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return "第" + "、".join(f"{run[0]}–{run[-1]}" if len(run) > 2 else "、".join(map(str, run)) for run in runs) + "页"


@dataclass(frozen=True)
class MarkInventory:
    marks: dict[str, bool | None]
    slots_complete: bool
    seal_basis: str
    signature_basis: str
    coverage_basis: str
    blank_slot: str = ""
    unreadable_imprint: str = ""
    all_roles_inventoried: bool = False
    failure: str = ""
    witnesses: dict[str, tuple[EvidenceSource, ...]] = field(default_factory=dict)


def _unavailable(exc: Exception) -> bool:
    return isinstance(exc, VisualFactsUnavailable) or isinstance(exc, GuardStop) and exc.status == "UNABLE" or isinstance(exc, ModelUnavailable) and exc.code in ModelUnavailable.UNGRANTED


def _office_signatures(item: AuditInput) -> tuple[MarkInventory | Verdict, tuple[EvidenceSource, ...]]:
    reading, error = read_visual_fields(item, OFFICE_FIELDS, native=False, existential_fields=tuple(OFFICE_FIELDS))
    if error:
        return error, reading.sources
    marks = {name: is_present(reading.state(name), unreadable=None) for name in (*IMPRINT_ROLES, *SIGNATURE_ROLES)}
    seal = any_of(marks[name] for name in IMPRINT_ROLES)
    signed = all_of(marks[name] for name in SIGNATURE_ROLES)
    covered = reading.state("blank") == "absent"
    return MarkInventory(
        marks,
        covered,
        {True: "原件有受控章或供方签署栏合同章。", False: "原件未见受控章或供方签署栏合同章。", None: "原件印迹尚未核实。"}[seal],
        {True: "供需双方均有负责人签字。", False: "未见供需双方均有负责人签字；不能据此把内部修订栏记作已设未签栏。", None: "供需双方负责人签字尚未核实。"}[signed],
        "受控章或供方签署栏合同章已核实，供需双方均签字且无空白责任栏。" if covered and signed and seal else "供需双方责任签署栏尚未全部核实。",
        blank_slot="存在已设但空白未签的供需责任签署栏，签署不闭环。" if reading.state("blank") == "present" else "",
        unreadable_imprint="原件存在疑似印迹但章内标识不可辨，请人工复核。" if reading.state("unreadable_imprint") == "present" else "",
        witnesses={key: visual_witnesses(reading, key, val) for key, val in {**{name: False for name in (*IMPRINT_ROLES, *SIGNATURE_ROLES)}, "blank": True, "unreadable_imprint": True}.items()},
    ), reading.sources


def confirm_box(page, box, kind, state):
    import fitz

    scale = min(3, 1400 / max(box.width, box.height))
    image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=box, alpha=False).tobytes("png")
    desc = {
        "supplier_slot": "明确供方标记的负责人签字栏",
        "customer_slot": "明确需方标记的负责人签字栏",
        "controlled_stamp": "真实受控印迹，章内受控标识可读，不是表格标签或商标",
        "contract_seal": "写有合同字样的真实印章，且在图中可见的供方签署栏",
        "unreadable_stamp": "确实有疑似实体印迹图形，但印内标识客观不可辨，不是空栏、商标、水印或裁切不全",
    }
    states = {"signed": "栏内有人签名", "blank": "整个签署格可见且空白未签", "visible": "印迹可见"}
    try:
        raw = transcribe(
            [image],
            f"只查本局部是否能直接看到：{desc[kind]}，{states[state]}。不清楚填null。",
            {"type": "object", "properties": {"visible": {"type": ["boolean", "null"]}}, "required": ["visible"], "additionalProperties": False},
        )
    except (GuardStop, ModelUnavailable, VisualFactsUnavailable) as exc:
        if not _unavailable(exc):
            raise
        return False
    return isinstance(raw, dict) and raw.get("visible") is True


def _page_signatures(path: Path, witness) -> MarkInventory:
    import fitz

    signed: set[str] = set()
    blanks: list[str] = []
    seals: dict[str, int] = {}
    suspect: list[int] = []
    notes: list[str] = []
    # Seeing a page is distinct from fully inventorying each type of object on it.
    looked: set[int] = set()
    seals_clear: set[int] = set()
    slots_complete: set[int] = set()
    # Pages with an unconfirmed [responsibility slot, imprint].
    doubted: tuple[list[int], list[int]] = ([], [])
    failures: list[Exception] = []
    blank_sources, unclear_imprints, slot_pages, seal_pages = [], [], [], []
    with fitz.open(path) as doc:
        count = len(doc)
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
            for bbox, text in revisions:
                witness({"kind": "pdf_region", "page": n, "bbox": list(bbox), "coordinate_system": "pdf_points_unrotated"}, text)
                notes.append(f"第{n}页内部修订记录（{text}）")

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
                response = transcribe(images, PAGE_INVENTORY_PROMPT.format(pages="、".join(map(str, numbers))), PAGE_INVENTORY_SCHEMA, name="order_fields")
            except Exception as exc:
                failures.append(exc)
                # A failed grant or service is not expected to recover within this clause: the rest stays unread.
                break
            if not isinstance(response, dict) or not isinstance(response.get("pages"), list):
                continue
            for n in numbers:
                matches = [r for r in response["pages"] if isinstance(r, dict) and type(r.get("page")) is int and r["page"] == n]
                if len(matches) != 1 or not isinstance(matches[0].get("objects"), list):
                    continue
                row, page = matches[0], doc[n - 1]
                looked.add(n)
                # Whether an object located on this page was left unconfirmed: [responsibility slots, imprints].
                doubt = [False, False]
                verified = []
                for obj in row["objects"]:
                    if not isinstance(obj, dict) or obj.get("kind") not in OBJECT_KINDS:
                        doubt = [True, True]
                        continue
                    kind, state = obj["kind"], obj.get("state")
                    if kind not in SIGNER_LABELS and state == "signed":
                        state = "visible"  # An imprint reported as applied is one seen there; its crop still confirms it.
                    box = located(page, obj.get("bbox"))
                    raw = obj.get("label")
                    label = label_text(raw) if isinstance(raw, str) else ""
                    domain = int(kind not in SIGNER_LABELS)
                    if box is None:
                        doubt[domain] = True
                        continue
                    if kind in SIGNER_LABELS:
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
                        or (kind == "controlled_stamp" and not any(t in label for t in ("受控", "controlled", "encontrol")))
                        or (kind == "contract_seal" and not (any(t in label for t in SIGNER_LABELS["supplier_slot"]) and any(t in label for t in ("合同", "contract"))))
                    ):
                        doubt[1] = True
                        continue
                    elif kind in {"controlled_stamp", "contract_seal"} and seals:
                        continue  # An already located acceptable stamp needs no second example.
                    elif not local_read(page, box, kind, state):
                        doubt[1] = True
                        continue
                    source = witness({"kind": "pdf_region", "page": n, "bbox": list(box), "coordinate_system": "pdf_points_unrotated"}, f"{raw}：{state}", visual=True)
                    verified.append((kind, state, box, source))
                # Conflicting observations at the same located slot cannot prove it is signed OR blank.
                for kind, state, box, source in verified:
                    if kind in SIGNER_LABELS:
                        if any(k == kind and s != state and (b & box).get_area() > 0.5 * min(b.get_area(), box.get_area()) for k, s, b, _ in verified):
                            doubt[0] = True
                        elif state == "blank":
                            blank_sources.append(source)
                            blanks.append(f"第{n}页{'供方' if kind == 'supplier_slot' else '需方'}责任签署栏空白未签")
                        else:
                            signed.add(kind)
                    else:
                        if kind == "unreadable_stamp":
                            suspect.append(n)
                            unclear_imprints.append(source)
                        else:
                            seals.setdefault(kind, n)
                # A native role-labelled signature field that the visual inventory missed is an unconfirmed slot on this
                # page; mere mentions of suppliers in technical prose do not count.
                for text, rect in native_roles[n]:
                    if any(t in label_text(text) for t in ("签字", "签名", "签署", "signature")) and not any(kind in SIGNER_LABELS and box.intersects(rect) for kind, _, box, _ in verified):
                        doubt[0] = True
                # The page's slots are inventoried only by "absent" with no slot listed, or "present" with slots
                # listed (each confirmed above); "unclear", another answer or a contradiction stays unconfirmed.
                party = row.get("party_slots")
                listed = any(isinstance(obj, dict) and obj.get("kind") in SIGNER_LABELS for obj in row["objects"])
                doubt[0] |= party not in {"present", "absent"} or (party == "absent") == listed
                doubt[1] |= row.get("seals_complete") is not True
                for unsure, bucket, pages in zip(doubt, (slots_complete, seals_clear), doubted, strict=True):
                    if unsure:
                        pages.append(n)
                    else:
                        bucket.add(n)
                slots = "有未核实处" if doubt[0] else "未设" if party == "absent" else "均已核实"
                page_source = witness({"kind": "pdf_page", "page": n}, f"本页已看过：供需责任签署栏{slots}；印迹{'有未核实处' if doubt[1] else '均已核实'}", visual=True)
                if not doubt[0]:
                    slot_pages.append(page_source)
                if not doubt[1]:
                    seal_pages.append(page_source)
                if blanks or suspect:
                    break
            if blanks or suspect or failures:
                break
    note = "；" + "；".join(notes[-2:]) + "，不是供需责任签署栏" if notes else ""
    missing = [side for k, side in (("supplier_slot", "供方"), ("customer_slot", "需方")) if k not in signed]
    all_roles = bool(count and len(slots_complete) == count)
    seal_known = bool(count and len(seals_clear) == count)
    complete = bool(count and len(slots_complete) == count and not missing and seals)
    stamp_note = "" if seals else "；另：受控章或供应商签署栏合同章尚未从原件核实"
    unread = [n for n in range(1, count + 1) if n not in looked]
    gaps = [
        *([f"{pages_text(unread)}未能看过（扫描、旋转页或读取失败）"] if unread else []),
        *([f"{pages_text(doubted[0])}有未能核实的责任签署栏"] if doubted[0] else []),
        *([f"{pages_text(doubted[1])}有未能核实的印迹"] if doubted[1] else []),
        *([f"{pages_text(looked - slots_complete)}的责任签署栏未报告看全，不能据此认定签署闭环"] if seals and not missing and looked - slots_complete else []),
    ]
    incomplete_basis = f"原件共{count}页，已看过{len(looked)}页；" + ("已有定位的有效印迹；" if seals else "") + "；".join(gaps or ["证据不全"]) + "，不能据此判定无章、未签或全部签齐" + note + "。"
    role_state = True if not missing else False if all_roles else None
    seal_basis = incomplete_basis
    if seals:
        seal_basis = f"第{next(iter(seals.values()))}页有受控章或供方签署栏合同章。"
    elif seal_known:
        seal_basis = f"已逐页看过原件全部{count}页，未见受控章或供应商签署栏合同章（原件图像目视识读，请对照原件核实）。"
    role_basis = incomplete_basis
    if role_state is True:
        role_basis = "供需双方责任签署栏均已定位到签字。"
    elif role_state is False:
        role_basis = f"已逐页看过原件全部{count}页，未见{'、'.join(missing)}责任签署栏的负责人签字（未见设栏，不是已设栏空白；原件图像目视识读，请对照原件核实）{stamp_note}" + note + "。"
    return MarkInventory(
        marks={
            "supplier": True if "supplier_slot" in signed else (False if all_roles else None),
            "customer": True if "customer_slot" in signed else (False if all_roles else None),
            # Once one acceptable imprint was located the reader did not need to inventory its alternatives.
            "controlled": True if "controlled_stamp" in seals else (False if not seals and seal_known else None),
            "contract": True if "contract_seal" in seals else (False if not seals and seal_known else None),
        },
        slots_complete=bool(count and len(slots_complete) == count),
        seal_basis=seal_basis,
        signature_basis=role_basis,
        coverage_basis=f"第{next(iter(seals.values()))}页有受控章或供方签署栏合同章；已核过全部{count}页，供需双方责任签署栏均有签字且无空白栏。" if complete else incomplete_basis,
        blank_slot="；".join(blanks) + "，签署不闭环" + note + "。" if blanks else "",
        unreadable_imprint=f"第{suspect[0]}页已定位疑似印迹，章内受控或合同标识不可辨，请人工复核。" if suspect else "",
        all_roles_inventoried=all_roles,
        witnesses={
            "blank": tuple(blank_sources),
            "unreadable_imprint": tuple(unclear_imprints),
            **{key: tuple(seal_pages) for key in IMPRINT_ROLES if seal_known},
            **{key: tuple(slot_pages) for key in SIGNATURE_ROLES if all_roles},
        },
        failure="原件图像请求失败，未据此判定无章或未签" + note + "。" if failures and not _unavailable(failures[0]) else "",
    )


def read_signatures(doc: Original, item: AuditInput) -> tuple[MarkInventory | Verdict, AuditEvidence, ClauseScope]:
    reads = OriginalReads(doc)
    if doc.path.suffix.lower() == ".pdf":
        try:
            facts: MarkInventory | Verdict = _page_signatures(doc.path, reads.record)
        except (OSError, RuntimeError, ValueError) as exc:
            if not reads.sources:
                raise UnreadableOriginal("无法读取PDF原件，未取得审核结论。", reads.evidence) from exc
            raise ClauseReadError("ORD:1 无法完成PDF原件读取，未取得审核结论。", reads.evidence, scope=reads.scope, priority="P1") from exc
    else:
        facts, observed = _office_signatures(item)
        reads.include(observed)
    return facts, reads.evidence, reads.scope
