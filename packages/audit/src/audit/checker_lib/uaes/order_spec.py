"""Read and locate the responsible signatures and acceptable imprints on a UAES order specification."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from documents.model_access import ModelUnavailable
from documents.original import Original

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clause_scope import ClauseScope
from audit.clauses import ClauseReadError, UnreadableOriginal, Verdict
from audit.contracts import AuditEvidence, AuditInput, EvidenceSource
from audit.engine.rule_engine.context import GuardStop
from audit.tools.compare import all_of, any_of
from audit.tools.visual import VisualFactsUnavailable, is_present, transcribe

# Facts, not a verdict: per-page coverage and located objects. A revision table has different signers.
_SIDE = {"supplier_slot": ("供方", "供应商", "supplier"), "customer_slot": ("需方", "采购方", "顾客", "客户", "customer", "purchaser", "uaes", "联合汽车电子")}


_KINDS = [*_SIDE, "controlled_stamp", "contract_seal", "unreadable_stamp"]


_BOX = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}


_OBJECT = {
    "type": "object",
    "properties": {"kind": {"type": "string", "enum": _KINDS}, "label": {"type": "string"}, "state": {"type": "string", "enum": ["signed", "blank", "visible", "unknown"]}, "bbox": _BOX},
    "required": ["kind", "label", "state", "bbox"],
    "additionalProperties": False,
}


_PAGE = {
    "type": "object",
    "properties": {"page": {"type": "integer"}, "slots_complete": {"type": "boolean"}, "seals_complete": {"type": "boolean"}, "objects": {"type": "array", "items": _OBJECT}},
    "required": ["page", "slots_complete", "seals_complete", "objects"],
    "additionalProperties": False,
}


_SCHEMA = {"type": "object", "properties": {"pages": {"type": "array", "items": _PAGE}}, "required": ["pages"], "additionalProperties": False}


_PROMPT = (
    "逐张观察这些订货规范原页，转写原页已有的签署栏与印迹，不判定合规。图像顺序对应原页号：{pages}。分别汇报每页是否已看清所有责任签署栏和印迹。"
    "签署栏只列有明确供方或需方标识的负责人签字栏，每栏独立列出，抄录当地角色栏题和在该栏能看到的实际签名(signed)、确实空白(blank)或看不清(unknown)。"
    "内部修订记录的编制、校对、审核、标准化、批准（包括横杠、空白行）不是供需双方责任签字栏；遇有分区不清的栏，不推测归属，slots_complete=false。"
    "只列真实印迹：controlled_stamp 抄印内受控标识；contract_seal 须能同时抄出本地供方签署栏标题和同栏合同章文字；"
    "确认存在疑似印迹但章内不可辨才列 unreadable_stamp。水印、印刷商标、空白盖章处、未定位或读取失败不是疑似印章。每项给包括标识和填写处的紧框，"
    "bbox=[x0,y0,x1,y1]相对本页0到1。某类区域太小/太糊或没查完，该类 complete=false，不能填空数组冒充未设。"
)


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
        if any(any(side in label_text(v) for group in _SIDE.values() for side in group) for col in header for v in col):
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
    return "第" + "、".join(map(str, sorted(numbers))) + "页"


_OFFICE_FIELDS = {
    "controlled": "文件上有实际盖的受控章。",
    "contract": "供方签署栏上盖有合同章。",
    "unreadable_imprint": "确实存在疑似印迹图形而印内标识不可辨。没有定位到印迹不算。",
    "blank": "明确的供方或需方责任签署栏已设但实际空白未签；内部修订会签栏不算。",
    "supplier": "明确的供方负责人签署栏有实际签字（不是内部修订会签人）。",
    "customer": "明确的需方负责人签署栏有实际签字（不是内部修订会签人）。",
}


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


def _unavailable(exc: Exception) -> bool:
    return isinstance(exc, VisualFactsUnavailable) or isinstance(exc, GuardStop) and exc.status == "UNABLE" or isinstance(exc, ModelUnavailable) and exc.code in ModelUnavailable.UNGRANTED


def _office_signatures(item: AuditInput) -> tuple[MarkInventory | Verdict, tuple[EvidenceSource, ...]]:
    reading, error = read_visual_fields(item, _OFFICE_FIELDS, native=False, existential_fields=tuple(_OFFICE_FIELDS))
    if error:
        return error, reading.sources
    marks = {name: is_present(reading.state(name), unreadable=None) for name in ("controlled", "contract", "supplier", "customer")}
    seal = any_of(marks[name] for name in ("controlled", "contract"))
    signed = all_of(marks[name] for name in ("supplier", "customer"))
    covered = reading.state("blank") == "absent"
    return MarkInventory(
        marks,
        covered,
        {True: "原件有受控章或供方签署栏合同章。", False: "原件未见受控章或供方签署栏合同章。", None: "原件印迹尚未核实。"}[seal],
        {True: "供需双方均有负责人签字。", False: "未见供需双方均有负责人签字；不能据此把内部修订栏记作已设未签栏。", None: "供需双方负责人签字尚未核实。"}[signed],
        "受控章或供方签署栏合同章已核实，供需双方均签字且无空白责任栏。" if covered and signed and seal else "供需双方责任签署栏尚未全部核实。",
        blank_slot="存在已设但空白未签的供需责任签署栏，签署不闭环。" if reading.state("blank") == "present" else "",
        unreadable_imprint="原件存在疑似印迹但章内标识不可辨，请人工复核。" if reading.state("unreadable_imprint") == "present" else "",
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
    # Pages the reading answered for, pages without an unconfirmed slot or imprint, pages whose slots it reported complete.
    looked: set[int] = set()
    slots_clear: set[int] = set()
    seals_clear: set[int] = set()
    slots_complete: set[int] = set()
    doubts: list[str] = []
    failures: list[Exception] = []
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
            native_roles[n] = [(v, fitz.Rect(b)) for v, b in spans if any(t in label_text(v) for group in _SIDE.values() for t in group)]
            for bbox, text in revisions:
                witness({"kind": "pdf_region", "page": n, "bbox": list(bbox), "fact": "内部修订记录"}, text)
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
                response = transcribe(images, _PROMPT.format(pages="、".join(map(str, numbers))), _SCHEMA, name="order_fields")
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
                    if not isinstance(obj, dict) or obj.get("kind") not in _KINDS:
                        doubt = [True, True]
                        continue
                    kind, state = obj["kind"], obj.get("state")
                    if kind not in _SIDE and state == "signed":
                        state = "visible"  # An imprint reported as applied is one seen there; its crop still confirms it.
                    box = located(page, obj.get("bbox"))
                    raw = obj.get("label")
                    label = label_text(raw) if isinstance(raw, str) else ""
                    domain = int(kind not in _SIDE)
                    if box is None:
                        doubt[domain] = True
                        continue
                    if kind in _SIDE:
                        # The local role must be visible, not invented from the document owner. An actual
                        # internally-labelled revision row cannot be reclassified as a supplier blank.
                        role = next((t for t in _SIDE[kind] if t in label), None)
                        if not role or state not in {"signed", "blank"} or any((rect & box).get_area() > 0.5 * box.get_area() for rect in internal[n]):
                            doubt[0] = True
                            continue
                        if not local_read(page, box, kind, state):
                            doubt[0] = True
                            continue
                    elif (
                        state != "visible"
                        or (kind == "controlled_stamp" and not any(t in label for t in ("受控", "controlled", "encontrol")))
                        or (kind == "contract_seal" and not (any(t in label for t in _SIDE["supplier_slot"]) and any(t in label for t in ("合同", "contract"))))
                    ):
                        doubt[1] = True
                        continue
                    elif kind in {"controlled_stamp", "contract_seal"} and seals:
                        continue  # An already located acceptable stamp needs no second example.
                    elif not local_read(page, box, kind, state):
                        doubt[1] = True
                        continue
                    witness({"kind": "pdf_region", "page": n, "bbox": list(box), "fact": kind}, f"{raw}：{state}", visual=True)
                    verified.append((kind, state, box))
                # Conflicting observations at the same located slot cannot prove it is signed OR blank.
                for kind, state, box in verified:
                    if kind in _SIDE:
                        if any(k == kind and s != state and (b & box).get_area() > 0.5 * min(b.get_area(), box.get_area()) for k, s, b in verified):
                            doubt[0] = True
                        elif state == "blank":
                            blanks.append(f"第{n}页{'供方' if kind == 'supplier_slot' else '需方'}责任签署栏空白未签")
                        else:
                            signed.add(kind)
                    else:
                        if kind == "unreadable_stamp":
                            suspect.append(n)
                        else:
                            seals.setdefault(kind, n)
                # A native role-labelled signature field that the visual inventory missed is an unconfirmed slot on this
                # page; mere mentions of suppliers in technical prose do not count.
                for text, rect in native_roles[n]:
                    if any(t in label_text(text) for t in ("签字", "签名", "签署", "signature")) and not any(kind in _SIDE and box.intersects(rect) for kind, _, box in verified):
                        doubt[0] = True
                for unsure, bucket in zip(doubt, (slots_clear, seals_clear)):
                    if not unsure:
                        bucket.add(n)
                if not doubt[0] and row.get("slots_complete") is True:
                    slots_complete.add(n)
                if doubt[0]:
                    doubts.append(f"第{n}页有未能核实的责任签署栏")
                if doubt[1]:
                    doubts.append(f"第{n}页有未能核实的印迹")
                witness({"kind": "pdf_page", "page": n}, f"本页已看过：责任签署栏{'有未核实处' if doubt[0] else '均已核实'}；印迹{'有未核实处' if doubt[1] else '均已核实'}", visual=True)
                if blanks or suspect:
                    break
            if blanks or suspect or failures:
                break
    note = "；" + "；".join(notes[-2:]) + "，不是供需责任签署栏" if notes else ""
    missing = [side for k, side in (("supplier_slot", "供方"), ("customer_slot", "需方")) if k not in signed]
    all_roles = bool(count and len(slots_clear) == count)
    seal_known = bool(count and len(seals_clear) == count)
    complete = bool(count and len(slots_complete) == count and not missing and seals)
    stamp_note = "" if seals else "；另：受控章或供应商签署栏合同章尚未从原件核实"
    unread = [n for n in range(1, count + 1) if n not in looked]
    gaps = [
        *([f"{pages_text(unread)}未能看过（扫描、旋转页或读取失败）"] if unread else []),
        *doubts[:6],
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
