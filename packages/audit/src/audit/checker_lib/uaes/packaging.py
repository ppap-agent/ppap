"""UAES U09 clause checks."""

from __future__ import annotations

import re
from typing import Literal

from documents.original import Original
from openpyxl.utils.cell import coordinate_to_tuple
from pydantic import BaseModel, ConfigDict, ValidationError

from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.materials import revision_head, sign_key
from audit.checker_lib.uaes.scoped_text import read_facts
from audit.engine.rule_engine import ReadAbort
from audit.tools.compare import compact
from audit.tools.read import FormText

BLOCKS = ("零件基础信息", "供应商基础信息", "包装设计的基本要求", "针对该零件包装的特殊要求", "包装方案信息", "包装材料清单")


def revision_records(form: FormText, doc: Original) -> set[int]:
    """id() of each located text inside a revision record: a head row with a revision and a date column, and the rows
    directly below it across the head's columns (a Word table to its end). Its 编制/作成/Made by name revisers."""
    inside: set[int] = set()
    for (kind, _number), lines in form.rows_by_part().items():
        if kind not in {"sheet", "table"}:
            continue
        rows: dict[int, list[tuple[str, dict]]] = {}
        for (row, _line), entries in lines.items():
            rows.setdefault(row, []).extend(entries)

        def column(entry: tuple[str, dict]) -> int:
            loc = entry[1]
            return loc["column"] if loc["kind"] == "docx_cell" else coordinate_to_tuple(loc["cell"])[1]

        for head in sorted(rows):
            if not revision_head(text for text, _loc in rows[head]):
                continue
            left, right = min(map(column, rows[head])), max(map(column, rows[head]))
            row = head
            while within := [entry for entry in rows.get(row, ()) if left <= column(entry) <= right]:
                inside.update(id(loc) for _text, loc in within)
                row += 1
    if doc.path.suffix.lower() == ".pdf":
        inside |= _pdf_revision_blocks(form, doc)
    return inside


def _pdf_revision_blocks(form: FormText, doc: Original) -> set[int]:
    """Text blocks inside a ruled PDF table whose head row names a revision and a date column (cf. order_spec.revision_rows)."""
    import fitz

    boxes: dict[int, list] = {}
    with fitz.open(doc.path) as pdf:
        for page in pdf:
            for table in page.find_tables().tables:
                head = (table.extract() or [[]])[0]
                if revision_head(line for cell in head if cell for line in cell.splitlines()):
                    boxes.setdefault(page.number + 1, []).append(fitz.Rect(table.bbox))
    if not boxes:
        return set()
    blocks = {page["page"]: page.get("blocks", []) for page in doc.snapshot.get("pages", [])}
    inside = set()
    for _value, loc in form.entries:
        if loc["kind"] != "pdf_block" or loc["page"] not in boxes:
            continue
        x0, y0, x1, y1 = blocks[loc["page"]][loc["block"] - 1]["bbox"]
        if any(box.contains(fitz.Point((x0 + x1) / 2, (y0 + y1) / 2)) for box in boxes[loc["page"]]):
            inside.add(id(loc))
    return inside


def supplier_roles(form: FormText, reads: OriginalReads, doc: Original) -> list[str]:
    found: set[str] = set()
    revised = revision_records(form, doc)
    for text, locator in form.entries:
        if id(locator) in revised:
            continue
        for line in text.splitlines():
            # A customer approval field can stay blank at supplier submission.
            if re.search(r"客户|顾客|uaes|customer", line, re.I):
                continue
            # A Chinese label is a word; an English one is a whole phrase between separators ("Made by:").
            for label in (*re.split(r"[:：/\s]+", line), *re.split(r"[:：/]|\s{2,}", line)):
                role = signer(label)
                if role and role not in found:
                    reads.record(locator, line)
                    found.add(role)
    return [role for role in SIGNERS if role in found]


# The supplier's sign-off columns the clause names; UAES's approval column may stay blank and is not read.
SIGNERS = ("编制", "审核", "批准")


SEAL = (
    "供应商的编制、审核、批准签署区（含共用盖章处）至少有一处真实的受控印章或公章（电子签章图层也算）；只有“盖章处”文字或空白不算；"
    "只盖普通部门专用章（如“质量部专用章”）、章面没有“受控”字样且不是公章的，不算。"
)


def signer(text: str) -> str | None:
    """A sign-off label: the name alone, with 人/者 or English, or a whole English phrase ("Made by"); never a sentence
    that mentions it."""
    bare = sign_key(text, prefix=r"^(?:供应商|供方)")
    return next((name for name in SIGNERS if bare in {name, name + "人", name + "者"}), None)


def sign_fields(names: list[str]) -> dict[str, str]:
    fields = {f"sign_{index}": f"供应商侧“{name}”签署栏有手写签字或电子手写签名图层；纯打印体姓名、空白为false。" for index, name in enumerate(names)}
    return {**fields, "seal": SEAL}


SECTIONS = (
    (r"(?:零件|部件|产品)(?:基本|基础)?(?:信息|资料|概况|标识)", r"(?:零件|部件|产品)(?:号(?:码)?|图号|名称)"),
    (r"(?:供应商|供方|供货商|制造商)(?:基本|基础)?(?:信息|资料|概况)", r"(?:供应商|供方|供货商|制造商)(?:名称|代码|地址|联系人)"),
    (r"(?:包装|包装设计)(?:的)?(?:基本|基础|通用|一般|常规)(?:要求|原则|规范)", r"(?:包装|包装设计)(?:通用|基本|一般)(?:防护)?要求"),
    (
        r"(?:针对该零件包装的特殊要求|(?:本件|该零件|产品|零件)?(?:专用包装|包装特殊|特殊包装|包装专用)(?:要求|约束)|(?:零件|产品)特殊要求)",
        r"(?:本件|该零件|本零件)(?:专用|特殊)?(?:防护|包装)(?:要求|措施)",
    ),
    (r"(?:包装|装箱|装载)(?:方案|配置|方式|设计)(?:信息|明细|说明|参数|详情)?", r"(?:装箱(?:方式|数量)|每箱数量|每层数量|每托箱数|码放方式|包装方式)"),
    (r"(?:包材|包装材料|包装物料)(?:清单|明细|列表|一览表)", r"(?:包材|包装材料|包装物料)(?:名称|规格|型号|用量|编码)"),
)


EMPTY = {"待填", "待定", "未填", "待补", "tbd", "n/a", "na", "-", "/", "—", "□", "…"}


GENERIC_FIELDS = {"名称", "编号", "规格", "数量", "单位", "材质", "备注", "项目", "要求", "内容", "地址", "联系人", "电话"}


TITLE_FIELD = re.compile(r"^(?:文件(?:名称|标题)|文档(?:名称|标题)|标题)(?::(.*))?$")


def block_indices(label, index):
    return [i for i, pair in enumerate(SECTIONS) if re.fullmatch(pair[index], label)]


_KINDS = ("part_identity", "supplier_identity", "basic_requirements", "part_specific_protection", "packing_configuration", "packaging_materials")


class _BodyFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["part_identity", "supplier_identity", "basic_requirements", "part_specific_protection", "packing_configuration", "packaging_materials"]
    source: str
    value: str


class _BodyReading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    coverage: Literal["complete", "uncertain"]
    facts: list[_BodyFact]


def read_body_blocks(reads: OriginalReads, records, missing):
    """Read only otherwise-unclassified body records. Each value must occur in its cited row."""
    sources = {f"r{i}": " | ".join(v for v, _ in row) for i, row in enumerate(records)}
    if not sources:
        return set(), True
    try:
        result = _BodyReading.model_validate(
            read_facts(
                "uaes_packaging_body_facts",
                sources=sources,
                schema=_BodyReading.model_json_schema(),
                instructions=(
                    "只从这些正文记录提取实际填写或实际规定的内容，按字段含义标识事实；每项单独给出所在记录的source和原文中完整的具体取值或要求句。"
                    "不从目录、填表说明、示例、模板提示、标题、空栏推测。不得跨行拼接；多个格或段落在同一编号内以 | 分隔。"
                    "basic_requirements是包装通用要求，part_specific_protection必须是针对该零件的特定包装约束而不是通用建议，"
                    "packing_configuration是实际包装方案，packaging_materials是实际包材明细。只需提取以下种类：" + ", ".join(_KINDS[i] for i in sorted(missing))
                ),
            )
        )
    except ReadAbort as exc:
        if exc.status != "UNABLE":
            raise
        return set(), False
    except ValidationError:
        return set(), False
    if result.coverage != "complete":
        return set(), False
    found = set()
    for observation in result.facts:
        kind = _KINDS.index(observation.kind)
        if kind not in missing or observation.source not in sources or not observation.value.strip() or compact(observation.value) in EMPTY | GENERIC_FIELDS:
            return set(), False
        row = records[int(observation.source[1:])]
        matches = [value for value, _ in row if observation.value.strip() in {value.strip(), re.split("[:：]", value, maxsplit=1)[-1].strip()}]
        if len(matches) != 1:
            return set(), False
        # Retain the original record, including the heading when it identifies the value's role.
        for value, loc in row:
            reads.record(loc, value)
        found.add(kind)
    # Only an identified substantive record proves presence. Unclassified prose cannot prove absence.
    return found, missing <= found


def missing_sections(form: FormText, reads: OriginalReads) -> tuple[list[str], bool, bool]:
    """Read the native document title and local heading/field-value rows, never a flattened keyword list.

    Returns the missing items, whether the verdict is decidable, and whether every content block was assessed.
    """
    titles, explicit, seen = [], [], set()
    unresolved = []

    def cite(entry):
        value, loc = entry
        reads.record(loc, value)

    def column(entry):
        loc = entry[1]
        return loc.get("column") or re.sub(r"\d+$", "", loc.get("cell", ""))

    def data(value):
        value = compact(value)
        return value and value not in EMPTY | GENERIC_FIELDS and not block_indices(value, 0) and not block_indices(value, 1) and not signer(value)

    for (kind, number), source_rows in form.rows_by_part().items():
        active = None
        orphan_heading = None
        positions = sorted(source_rows)
        rows = [source_rows[k] for k in positions]
        claimed = set()
        for pos, row in enumerate(rows):
            texts = [compact(value) for value, _ in row]
            for j, (value, loc) in enumerate(row):
                title = TITLE_FIELD.fullmatch(compact(value))
                if title:
                    if title[1]:
                        explicit.append((value, loc))
                    elif j + 1 < len(row):
                        explicit.append(row[j + 1])
            if pos == 0 and (kind != "page" or number == 1):
                # The document heading is distinct from a body section called 包装方案信息.
                # For Word, leading paragraphs are title-bearing; tables also can have an explicit title field.
                if len(row) == 1 and (not block_indices(texts[0], 0) or texts[0] == "包装方案") and not TITLE_FIELD.fullmatch(texts[0]):
                    titles.append((kind, row[0]))
                    continue
            if any(signer(t) or re.fullmatch(r"(?:uaes|客户)(?:签字|审批|批准)", t) for t in texts):
                active = orphan_heading = None
                continue
            # A contents/index row naming several sections supplies no block values.
            starts = [(j, ids[0]) for j, t in enumerate(texts) if (ids := block_indices(re.sub(r"^(?:\d+[.、)）]|[一二三四五六]+、)", "", re.split("[:：]", t, maxsplit=1)[0]), 0))]
            if len(starts) > 1:
                active = orphan_heading = None
                continue
            if starts:
                j, active = starts[0]
                cite(row[j])
                suffix = re.split("[:：]", texts[j], maxsplit=1)
                if len(suffix) == 2 and data(suffix[1]):
                    seen.add(active)
            # New unrecognised inline labels or later rows are not automatically values of a preceding block.
            unknown = []
            for j, entry in enumerate(row):
                if (starts and starts[0][0] == j) or id(entry) in claimed:
                    continue
                t = texts[j]
                label, sep, inline = t.partition(":")
                fields = block_indices(label, 1)
                if fields:
                    candidate = (inline, entry[1]) if sep and inline else row[j + 1] if j + 1 < len(row) else None
                    if not (candidate and data(candidate[0])) and pos + 1 < len(rows) and positions[pos + 1][0] == positions[pos][0] + 1 and column(entry):
                        candidate = next((x for x in rows[pos + 1] if column(x) == column(entry)), None)
                    if candidate and data(candidate[0]):
                        # A filled part-number field remains part data even if it is printed
                        # beneath a materials heading. Do not double-count its value.
                        if not inline:
                            claimed.add(id(candidate))
                        seen.update(fields)
                        cite(entry)
                        if candidate[1] != entry[1]:
                            cite(candidate)
                elif data(t) and not TITLE_FIELD.fullmatch(t):
                    if active is not None and (starts or (active not in seen and not sep)):
                        seen.add(active)
                        cite(entry)
                    else:
                        unknown.append(entry)
            if unknown:
                # A standalone unrecognised heading can introduce the next nearby statement or value.
                within = pos and positions[pos][0] <= positions[pos - 1][0] + 1
                if orphan_heading is not None and within:
                    unresolved.append(orphan_heading + unknown)
                else:
                    unresolved.append(unknown)
                orphan_heading = unknown
            else:
                orphan_heading = None
    # A Word document title belongs to its opening body, not to each later table.
    primary = [item for kind, item in titles if kind == "body"]
    allowed_titles = explicit or primary or [item for _kind, item in titles]
    has_title = next((entry for entry in allowed_titles if "包装方案" in compact(entry[0])), None)
    for entry in [has_title] if has_title else allowed_titles:
        cite(entry)
    complete = True
    if has_title and len(seen) < len(BLOCKS):
        supplements, complete = read_body_blocks(reads, unresolved, set(range(len(BLOCKS))) - seen)
        seen.update(supplements)
    # Without a title the unclassified records are not read after the proved failure, so their blocks' absence is unproven
    # unless the structure already showed every block.
    assessed = bool(has_title) or not unresolved or len(seen) == len(BLOCKS)
    missing = ([] if has_title else ["含“包装方案”的文件内容标题"]) + ([f"“{block}”实质内容" for i, block in enumerate(BLOCKS) if i not in seen] if assessed else [])
    return missing, complete and not form.unread, assessed
