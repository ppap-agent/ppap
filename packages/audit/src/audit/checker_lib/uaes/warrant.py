"""UAES U17 clause checks."""

from __future__ import annotations

import hashlib
import math
import re
import struct
import unicodedata
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import fitz

from audit.checker_lib.excel_agent import rule
from audit.checker_lib.uaes.evidence import Place
from audit.checker_lib.uaes.reader import Reader
from audit.checker_lib.uaes.resources import combine
from audit.checker_lib.uaes.tables import HOLLOW, PLACEHOLDERS, cell_text, filled_cells, sheet_extent
from audit.engine.rule_engine import Decision, GuardStop, RuleContext, Sheet
from audit.engine.rule_engine.context import unable
from audit.tools.batch import original_name, version_of
from audit.tools.compare import compact

_OTHER = ("other", "其它", "其他")


# PSW:1: the exemption names these spellings as no value in 其他工程更改; elsewhere they leave a field unfilled.
_NO_VALUE = {compact(word) for word in ("N/A", "/", "-")}


# PSW:1: an explanation that only says nothing or points nowhere.
_NO_POINTER = {compact(word) for word in ("无", "见附件", "详见附页", "见附页", "详见附件")}


_REJECTED = ("不合格", "不满足", "ng")


_PSW_LEVEL = re.compile(r"(?:等级|level)\s*([1-5一二三四五])", re.I)


_CN_DIGITS = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5"}


_TEXT = {"type": ["string", "null"]}


_MARK = {"type": ["boolean", "null"]}


# Coordinates in the image supplied to this one request, not the PDF or an earlier view.
_BOX = {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 1000}, "minItems": 4, "maxItems": 4}


def _object(**properties: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(properties), "properties": properties}


_FIELD = _object(present=_MARK, value=_TEXT)


_CHOICE = _object(present=_MARK, options={"type": "array", "items": _object(label=_TEXT, checked=_MARK)})


IDENTITY = {
    "part_name": "零件名称（Part Name）",
    "customer_part_number": "客户零件号（Cust. Part Number）",
    "drawing_number": "图纸号（Shown on Drawing No.）",
    "organization_part_number": "供应商零件号（Org. Part Number）",
    "engineering_change_level": "工程更改级别（Engineering Change Level）",
    "engineering_change_level_date": "日期（编制，工程更改级别的日期 Dated）",
    "additional_engineering_changes": "其他工程更改（Additional Engineering Changes）",
    "additional_engineering_changes_date": "日期（修订，其他工程更改的日期 Dated）",
}


SAFETY = ("safety_government_regulation", "安全及政府条例（Safety and/or Government Regulation）")


WEIGHT = ("weight", "零件净重（Weight kg）")


ORDER = ("purchase_order", "采购订单号（Purchase Order No.）")


TOOLING = ("tooling_number", "模具/工装编号（Tool / Tooling No.）")


EXPLANATION = ("explanation", "说明/解释/备注（Explanation/Comments）")


SUPPLIER_AREA = ("organization_area", "供方制造厂资料（Organization Manufacturing Information）")


SUPPLIER_NAME = ("supplier_name", "公司名称（Supplier Name）")


CUSTOMER_AREA = ("customer_area", "买方资料（Customer Submittal Information）")


CUSTOMER = {
    "customer_name_division": "采购方及部门（Customer Name/Division）",
    "buyer_code": "采购方代码（Buyer/Buyer Code）",
    "application": "应用（Application）",
}


SUBSTANCES = ("substances_of_concern_reported", "是否报告了受客户关注的材料信息（Substances of Concern）")


IMDS = ("imds_submission", "以IMDS或者其它客户格式递交（Submitted by IMDS or other customer format）")


SIGNATURE = ("supplier_authorized_signature", "供方代表签字（Supplier Authorized Signature）")


CONTACT = {
    "print_name": "打印姓名（Print Name）",
    "title": "职务（Title）",
    "phone": "电话号码（Phone No.）",
    "email": "电子邮箱（E-mail）",
    "signed_date": "签署日期（签字栏旁的 Date）",
}


REASON = ("reason_for_submission", "提交原因（Reason for Submission）")


REASON_OTHER = ("reason_other_text", "“其它----请说明（Other - please specify）”旁边的说明")


LEVEL = ("requested_submission_level", "要求提交的等级（Requested Submission Level）")


RESULTS_AREA = ("results_area", "提交结果（Submission Results / Results）")


RESULTS = {
    "dimensional": "尺寸结果（Dimensional）",
    "material": "材料／性能结果（Material / Functional）",
    "appearance": "外观结果（Appearance）",
    "statistical": "统计过程数据（Statistical Process Package）",
}


MEETS = ("meets_requirements", "这些结果满足所有图样和规范要求（These results meet all drawing and specification requirements）")


SEAL = ("ink_seal", "页面上用印泥盖的实际印章")


# A result: whether it is printed, whether its box is checked, and any value written for it (OK/NG, 合格 …).
_RESULT = _object(present=_MARK, checked=_MARK, value=_TEXT)


SCHEMA = _object(
    **{name: _FIELD for name in IDENTITY},
    **{SAFETY[0]: _CHOICE, WEIGHT[0]: _FIELD, ORDER[0]: _FIELD, TOOLING[0]: _FIELD, EXPLANATION[0]: _FIELD},
    **{SUPPLIER_AREA[0]: _object(present=_MARK), SUPPLIER_NAME[0]: _FIELD, CUSTOMER_AREA[0]: _object(present=_MARK)},
    **{name: _FIELD for name in CUSTOMER},
    **{SUBSTANCES[0]: _CHOICE, IMDS[0]: _FIELD},
    **{SIGNATURE[0]: _object(present=_MARK, field_box={"anyOf": [_BOX, {"type": "null"}]})},
    **{name: _object(present=_MARK, value=_TEXT, role_as_written=_TEXT) if name == "title" else _FIELD for name in CONTACT},
    **{REASON[0]: _CHOICE, REASON_OTHER[0]: _FIELD, LEVEL[0]: _CHOICE},
    **{RESULTS_AREA[0]: _object(present=_MARK)},
    **{name: _RESULT for name in RESULTS},
    **{MEETS[0]: _CHOICE},
)


_LABELS = (
    *IDENTITY.items(),
    SAFETY,
    WEIGHT,
    ORDER,
    TOOLING,
    EXPLANATION,
    SUPPLIER_AREA,
    SUPPLIER_NAME,
    CUSTOMER_AREA,
    *CUSTOMER.items(),
    SUBSTANCES,
    IMDS,
    SIGNATURE,
    *CONTACT.items(),
    REASON,
    REASON_OTHER,
    LEVEL,
    RESULTS_AREA,
    *RESULTS.items(),
    MEETS,
)


PROMPT = (
    "这是一页零件提交保证书（PSW）的原件图像。请把图中可见内容按 JSON Schema 转写，只转写，不判断是否合格。\n"
    "present：表单上印有该栏位、区域或选项组的标签为 true，没有为 false，看不清为 null。\n"
    "value：照原样转写栏中填写的内容（打印或手写均可），栏位空白写空字符串，看不清写 null。\n"
    "options：按表单顺序列出该组的每一个选项；实际被勾选（√、×、涂黑等）为 true，明确未勾选为 false，看不清为 null。\n"
    "提交结果的四项（尺寸、材料/性能、外观、统计）：checked 为该项勾选框是否被勾选；value 转写该项旁写出的结论或数值，没有写空字符串。\n"
    "供方代表签字：field_box 只圈出包含供方签字标签及整条填写线的局部区域，不取顾客签字栏。按整张图左、上、右、下各 0–1000 标坐标；无法定位写 null。\n"
    "Title 的 value 照抄；role_as_written 只抄实际表示该人职务的原文字段内容，不从公司名、部门或邮箱推定职务；没有可辨识的职务写 null。\n"
    "字段与表单标签的对应：\n" + "\n".join(f"{name}: {label}" for name, label in _LABELS)
)


# A scanned warrant is transcribed in three requests over the same page image, one per region of the form. The whole
# schema in one request ran the image model past its fixed output limit (4096 tokens) before it answered.
PARTS = (
    (*IDENTITY, SAFETY[0], WEIGHT[0], ORDER[0], TOOLING[0], EXPLANATION[0]),
    (SUPPLIER_AREA[0], SUPPLIER_NAME[0], CUSTOMER_AREA[0], *CUSTOMER, SUBSTANCES[0], IMDS[0], SIGNATURE[0], *CONTACT),
    (REASON[0], REASON_OTHER[0], LEVEL[0], RESULTS_AREA[0], *RESULTS, MEETS[0]),
)


assert sorted(name for part in PARTS for name in part) == sorted(SCHEMA["properties"])


def part_request(names: tuple[str, ...]) -> tuple[str, dict[str, Any]]:
    """The prompt and schema for one region of the form: the shared instructions, only this region's labels."""
    head = PROMPT[: PROMPT.index("字段与表单标签的对应：")]
    labels = "\n".join(f"{name}: {label}" for name, label in _LABELS if name in names)
    return head + "本次只转写下列字段，字段与表单标签的对应：\n" + labels, _object(**{name: SCHEMA["properties"][name] for name in names})


# The locator proposes regions, not positive/negative business facts. The crop reader gets only actual local pixels.
_STAMP_SEARCH = _object(fully_examined=_MARK, candidates={"type": "array", "items": _BOX})


_STAMP_FIND = (
    "逐处查看本图，圈出每个可能的独立盖章印迹，不限颜色、形状、文字或盖章位置。"
    "无法区分是印迹、印刷标志、手写还是数字签名的也圈出待核。返回各图形本身的紧框 [左,上,右,下]，本图横纵轴各为0至1000。"
    "整片边缘均清楚且已完整检查、没有遗漏疑似印迹才填 fully_examined=true；未能检查全部填null。清楚且没有疑似印迹才返回空列表。不要作审核判断。"
)


_STAMP_LOCAL = _object(kind={"enum": ["imprint", "printed_logo", "handwriting", "digital_signature", "printed_text", "checkbox", "uncertain"]}, detail=_TEXT)


_STAMP_READ = (
    "只描述此局部图像本身。若能直接看见实际盖章印迹，kind=imprint，detail照录印文或描述具体可见的盖印痕迹。"
    "印刷商标、手写签字、数字签字框、打印文字和勾框分别归类，不是盖印。若图形不完整、图文关系不清、不能区别印章与标志，填 uncertain。"
    "不得根据文件类别或上下文推测，不作审核判断。"
)


_SIGN_LOCAL = _object(label=_TEXT, entire_field=_MARK, mark={"enum": ["handwriting", "digital_signature", "printed_text", "blank", "uncertain"]}, detail=_TEXT)


_SIGN_READ = (
    "只读本局部。label 照抄与笔迹或空白直接相连的签字栏标签；entire_field 是这条签字栏从标签到填写线终点是否在图内。"
    "mark 只描述该栏的填写内容：手写笔迹、数字签署、印刷体、空白或不确定，detail 写明看见的笔迹/字样或实际空白线。"
    "不得把邻栏、打印姓名或公司标志算到该栏。"
)


def _subbox(proposal: Any, bounds: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """Reject invalid and near-whole-image proposals: those are not local witnesses. Never infer absence from rejection."""
    if not isinstance(proposal, list) or len(proposal) != 4 or any(type(v) is not int or not 0 <= v <= 1000 for v in proposal):
        return None
    left, top, right, bottom = proposal
    if left >= right or top >= bottom or (right - left) * (bottom - top) > 500_000:
        return None
    x, y, w, h = bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1]
    box = (x + left * w // 1000, y + top * h // 1000, x + (right * w + 999) // 1000, y + (bottom * h + 999) // 1000)
    return box if box[2] > box[0] and box[3] > box[1] else None


def _local_image(image, box) -> bytes:
    out = BytesIO()
    image.crop(box).save(out, format="PNG")
    return out.getvalue()


_EMBEDDED_FORM = {"enum": ["imprint", "handwriting", "imprint_and_handwriting", "printed_logo", "digital_signature", "printed_text", "blank", "uncertain"]}


PICTURE_SCHEMA = _object(kind=_EMBEDDED_FORM, detail=_TEXT)


# The F-PU-206 Excel warrant: each field is found by the words of its printed label (all of them, in one cell).
# "right": the value is written right of the label on its row, up to the next label; "above": in the cell above.
XLS_FIELDS = {
    "part_name": (("零件名称",), "right"),
    "customer_part_number": (("客户零件号",), "right"),
    "drawing_number": (("图纸号",), "right"),
    "organization_part_number": (("供应商零件号",), "right"),
    "engineering_change_level": (("工程更改级别",), "right"),
    "additional_engineering_changes": (("其他工程更改",), "right"),
    "weight": (("重量",), "right"),
    "purchase_order": (("采购单号",), "right"),
    "explanation": (("解释/说明",), "right"),
    "supplier_name": (("公司名称",), "above"),
    "customer_name_division": (("采购方及部门",), "above"),
    "buyer_code": (("采购方代码",), "above"),
    "application": (("Application", "应用"), "above"),
    "imds_submission": (("以IMDS",), "right"),
    "print_name": (("打印体姓名",), "right"),
    "title": (("职务",), "right"),
    "phone": (("电话",), "right"),
    "email": (("电子邮件",), "right"),
}


XLS_TOOLING = (("模具编号",), ("工装编号",), ("模具号",))


XLS_DATES = {"engineering_change_level_date": "engineering_change_level", "additional_engineering_changes_date": "additional_engineering_changes"}


XLS_DATE = ("日期",)


XLS_AREAS = {SUPPLIER_AREA[0]: ("供方制造厂资料",), CUSTOMER_AREA[0]: ("买方资料",)}


XLS_CHOICES = {
    SAFETY[0]: (("安全及政府条例",), None),
    SUBSTANCES[0]: (("受客户关注的材料",), None),
    REASON[0]: (("提交原因",), ("要求提交的等级",)),
    LEVEL[0]: (("要求提交的等级",), ("提交结果",)),
}


XLS_SIGNATURE = ("供方代表签字",)


# PSW:6 names the results area with these spellings; the declaration closes it.
RESULT_AREA_NAMES = ("提交结果", "results", "提交检查结果", "提交结果说明")


RESULT_END = ("声明", "declaration")


RESULT_WORDS = {
    "dimensional": ("尺寸", "dimension"),
    "material": ("材料", "性能", "material", "function"),
    "appearance": ("外观", "appearance"),
    "statistical": ("统计", "statistical"),
}


@dataclass(eq=False)
class _Shape:
    kind: int
    anchor: tuple[int, int, int, int]
    checked: bool | None = None
    caption: str = ""
    picture: bytes | None = None


_CHECKBOX, _PICTURE = 0x0B, 0x08


def _records(stream: bytes):
    position = 0
    while position + 4 <= len(stream):
        kind, size = struct.unpack_from("<HH", stream, position)
        yield position, kind, stream[position + 4 : position + 4 + size]
        position += 4 + size


def _art(blob: bytes, start: int, end: int):
    while start + 8 <= end:
        header, kind, size = struct.unpack_from("<HHI", blob, start)
        yield header >> 4, kind, start + 8, min(start + 8 + size, end), header & 0xF == 0xF
        start += 8 + size


def _blips(blob: bytes) -> list[bytes | None]:
    found: list[bytes | None] = []

    def walk(start: int, end: int) -> None:
        for _instance, kind, begin, finish, container in _art(blob, start, end):
            if container:
                walk(begin, finish)
            elif kind == 0xF007 and finish - begin >= 36:
                name = blob[begin + 33]
                embedded = next(iter(_art(blob, begin + 36 + name, finish)), None)
                if embedded is None or embedded[1] not in (0xF01D, 0xF01E):
                    found.append(None)
                else:
                    instance, _kind, data, stop, _ = embedded
                    found.append(bytes(blob[data + 16 * (1 + (instance & 1)) + 1 : stop]))

    walk(0, len(blob))
    return found


def sheet_shapes(path: str, sheet: str) -> list[_Shape]:
    """Every drawing object of one worksheet of a BIFF8 workbook, in drawing order."""
    import olefile

    with olefile.OleFileIO(path) as document:
        stream = document.openstream("Workbook" if document.exists("Workbook") else "Book").read()
    names, group, previous = {}, bytearray(), None
    drawing, objects, current = bytearray(), [], None
    for position, kind, data in _records(stream):
        if kind == 0x0085:
            length, wide = data[6], data[7]
            names[struct.unpack_from("<I", data)[0]] = data[8 : 8 + length * (2 if wide else 1)].decode("utf-16-le" if wide else "latin-1")
        elif kind == 0x00EB or kind == 0x003C and previous == 0x00EB:
            group.extend(data)
        elif kind == 0x0809:
            current = names.get(position)
        elif kind == 0x000A:
            current = None
        elif current == sheet and kind == 0x00EC:
            drawing.extend(data)
        elif current == sheet and kind == 0x005D:
            subrecords, offset = {}, 0
            while offset + 4 <= len(data):
                code, size = struct.unpack_from("<HH", data, offset)
                subrecords[code] = data[offset + 4 : offset + 4 + size]
                offset += 4 + size
                if code in (0x0000, 0x0013):
                    break
            state = struct.unpack_from("<H", subrecords[0x0012])[0] if len(subrecords.get(0x0012, b"")) >= 2 else None
            objects.append([struct.unpack_from("<H", data, 4)[0], {0: False, 1: True}.get(state) if state is not None else None, ""])
        elif current == sheet and kind == 0x003C and previous == 0x01B6 and objects and data:
            objects[-1][2] = data[1:].decode("utf-16-le" if data[0] else "latin-1", "replace").strip()
        previous = None if kind == 0x003C and previous == 0x01B6 else previous if kind == 0x003C else kind
    store = _blips(bytes(group))
    shapes: list[tuple[tuple[int, int, int, int] | None, int | None]] = []

    def walk(start: int, end: int) -> None:
        for _instance, kind, begin, finish, container in _art(bytes(drawing), start, end):
            if kind == 0xF004:
                anchor, picture, client = None, None, False
                for _i, part, data, stop, inner in _art(bytes(drawing), begin, finish):
                    if inner:
                        walk(data, stop)
                    elif part == 0xF010 and stop - data >= 18:
                        _flag, left, _dx, top, _dy, right, _dx2, bottom, _dy2 = struct.unpack_from("<9H", drawing, data)
                        anchor = (top + 1, left + 1, bottom + 1, right + 1)
                    elif part == 0xF00B:
                        for index in range(_i):
                            code, value = struct.unpack_from("<HI", drawing, data + 6 * index)
                            if code & 0x3FFF == 0x0104:
                                picture = value
                    elif part == 0xF011:
                        client = True
                if client:
                    shapes.append((anchor, picture))
            elif container:
                walk(begin, finish)

    walk(0, len(drawing))
    if len(shapes) != len(objects) or any(anchor is None for anchor, _ in shapes):
        raise ValueError("drawing objects and their records do not pair")
    return [
        _Shape(kind, anchor, checked, caption, store[picture - 1] if kind == _PICTURE and picture and picture <= len(store) else None)
        for (anchor, picture), (kind, checked, caption) in zip(shapes, objects, strict=True)
        if anchor is not None
    ]


def _cell_name(row: int, column: int) -> str:
    from openpyxl.utils import get_column_letter

    return f"{get_column_letter(column)}{row}"


class _XlsWarrant:
    """The F-PU-206 warrant sheet of a binary Excel original: its cells, checkboxes and pictures, one-based."""

    def __init__(self, path: str):
        import xlrd

        book = xlrd.open_workbook(path, formatting_info=True)
        found = [sheet for sheet in book.sheets() if self._find(sheet, XLS_FIELDS["part_name"][0])]
        if len(found) != 1:
            raise unable("零件提交保证书工作簿中" + ("未找到" if not found else "有多张") + "保证书工作表，检查程序未能读取，需人工复核。")
        self.sheet, self.datemode = found[0], book.datemode
        self.extents = {sheet.name: (max(1, sheet.nrows), max(1, sheet.ncols)) for sheet in book.sheets()}
        self.shapes = sheet_shapes(path, self.sheet.name)
        labels = [words for words, _where in XLS_FIELDS.values()] + [XLS_DATE, XLS_SIGNATURE, *XLS_TOOLING]
        labels += [*XLS_AREAS.values(), *(words for words, _end in XLS_CHOICES.values())]
        labels += [("传真",), ("所有客户的工具",), ("顾客签字",)]
        self.labels = {cell for words in labels for cell in self._find(self.sheet, words)}

    @staticmethod
    def _find(sheet: Any, words: tuple[str, ...]) -> list[tuple[int, int]]:
        wanted = [compact(word) for word in words]
        return [(row + 1, column + 1) for row in range(sheet.nrows) for column in range(sheet.ncols) if (text := compact(sheet.cell_value(row, column))) and all(word in text for word in wanted)]

    def find(self, words: tuple[str, ...]) -> list[tuple[int, int]]:
        return self._find(self.sheet, words)

    def text(self, row: int, column: int) -> str:
        import xlrd

        if not (1 <= row <= self.sheet.nrows and 1 <= column <= self.sheet.ncols):
            return ""
        cell = self.sheet.cell(row - 1, column - 1)
        if cell.ctype == xlrd.XL_CELL_DATE:
            return xlrd.xldate_as_datetime(cell.value, self.datemode).date().isoformat()
        if cell.ctype == xlrd.XL_CELL_NUMBER:
            return f"{cell.value:g}" if cell.value != int(cell.value) else str(int(cell.value))
        return str(cell.value).strip()

    def right(self, row: int, column: int) -> tuple[str, tuple[int, int]]:
        cells = []
        for next_column in range(column + 1, self.sheet.ncols + 1):
            if (row, next_column) in self.labels:
                break
            if self.text(row, next_column):
                cells.append(next_column)
        return " ".join(self.text(row, cell) for cell in cells), (row, cells[0] if cells else column)

    def first_right(self, row: int, column: int) -> tuple[str, tuple[int, int]]:
        for next_column in range(column + 1, self.sheet.ncols + 1):
            if self.text(row, next_column):
                return self.text(row, next_column), (row, next_column)
        return "", (row, column)

    def above(self, row: int, column: int) -> tuple[str, tuple[int, int]]:
        for top, bottom, left, right in self.sheet.merged_cells:
            if top < row - 1 <= bottom - 1 and left < column <= right:
                return self.text(top + 1, left + 1), (top + 1, left + 1)
        return self.text(row - 1, column), (row - 1, column)

    def row_texts(self, first: int, last: int) -> list[tuple[int, int, str]]:
        return [(row, column, self.text(row, column)) for row in range(first, last) for column in range(1, self.sheet.ncols + 1) if self.text(row, column)]


class _Reading:
    """One clause's decision over the facts: definite violations, and what could not be read."""

    def __init__(self, agent: UaesWarrant):
        self.agent, self.facts = agent, agent.transcription()
        self.failed: list[str] = []
        self.unknown: list[str] = []

    def present(self, name: str, label: str) -> bool:
        present = (self.facts.get(name) or {}).get("present")
        if present is False:
            self.failed.append(f"缺少{label}字段")
        elif present is None:
            self.unknown.append(label)
        return present is True

    def field(self, name: str, label: str, *, empty: set[str] | None = None) -> str | None:
        """A filled field's value; a blank one, or one written only as a word of `empty`, is a failure."""
        if not self.present(name, label):
            return None
        value = self.facts[name].get("value")
        if value is None:
            self.unknown.append(label)
            return None
        self.agent.note(name, value or "空白")
        if not value.strip() or value.strip() in HOLLOW:
            self.failed.append(f"{label}为空")
            return None
        if empty and compact(value) in empty:
            self.failed.append(f"{label}填“{value.strip()}”，未填写内容")
            return None
        return value

    def choice(self, name: str, label: str) -> list[dict[str, Any]] | None:
        if not self.present(name, label):
            return None
        options = self.facts[name].get("options") or []
        if not options or any(option.get("checked") is None for option in options):
            self.unknown.append(f"{label}的勾选")
            return None
        checked = [option for option in options if option["checked"] is True]
        self.agent.note(name, "、".join(str(option.get("label") or "") for option in checked) or "未勾选")
        return checked

    def one_of(self, name: str, label: str) -> list[dict[str, Any]] | None:
        checked = self.choice(name, label)
        if checked is not None and len(checked) != 1:
            self.failed.append(f"{label}{'未勾选' if not checked else '勾选了多项'}")
        return checked

    def decided(self, passed: str) -> tuple[str, str]:
        if self.failed:
            return "NG", "零件提交保证书" + "；".join(self.failed) + "。"
        if self.unknown:
            raise unable(f"未能从零件提交保证书原件辨识{'、'.join(self.unknown)}，需人工复核。")
        return "PASS", passed


# The same-round control plan header (PSW:7): labels and the row that closes the header.
CP_PART_NUMBER = ("零件号", "零件编号", "partnumber", "partno")


CP_PART_NAME = ("零件名称", "产品名称", "partname")


CP_NOT_PART = ("客户", "供应商", "customer", "supplier", "控制计划编号", "controlplannumber")


CP_HEADING = ("工序名称", "产品特性", "过程特性", "processname", "characteristics")


CP_LABEL_WORDS = ("更改等级", "联系人", "电话", "小组", "批准", "日期", "编号", "名称", "零件号", "版本", "编制", "date", "number", "name")


_CP_KIND = "控制计划"


_APPROVAL_KINDS = ("E11", "顾客工程批准")


# A signing date, year first (2023-06-23, 2023年6月23日, 20230623) or day first (23.6.2023, 23/06/2023).
SIGNED_DATE = re.compile(r"\d{4}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}|\d{8}|(?<!\d)\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{4}")


_APPROVAL_NAMES = ("顾客工程批准", "工程批准", "偏差", "OTS", "认可")


def _identity(value: Any) -> str:
    """A part number as compared: width-folded, spaces removed, case-folded."""
    return "".join(unicodedata.normalize("NFKC", "" if value is None else str(value)).split()).casefold()


class _ScanFacts:
    """The facts of a scanned warrant, transcribed one region of the form at a time when a clause first reads it.

    Each region is one request (see PARTS) and is asked once: a failed request is kept and raised again, so only the
    clauses that read that region stop, and the others are still decided from the regions that were read."""

    def __init__(self, agent: UaesWarrant, image: bytes, page_size: tuple[float, float]):
        self.agent, self.image, self.page_size = agent, image, page_size
        self.parts: dict[int, Any] = {}

    def _part(self, name: str) -> dict[str, Any]:
        index = next((index for index, names in enumerate(PARTS) if name in names), None)
        if index is None:
            return {}
        if index not in self.parts:
            prompt, schema = part_request(PARTS[index])
            try:
                self.parts[index] = self.agent.transcribe(self.image, prompt, schema, "零件提交保证书")
            except GuardStop as stop:
                self.parts[index] = stop
        if isinstance(self.parts[index], GuardStop):
            raise self.parts[index]
        return self.parts[index]

    def get(self, name: str, default: Any = None) -> Any:
        return self._part(name).get(name, default)

    def __getitem__(self, name: str) -> Any:
        return self._part(name)[name]


# Candidate imprints read locally on one page: a bound on model reads, not an assumed number of marks on a warrant.
_STAMP_CROPS = 8


# What a candidate's local reading may show instead of an imprint; anything else ("uncertain") leaves the page open.
_NOT_IMPRINT = frozenset({"printed_logo", "handwriting", "digital_signature", "printed_text", "checkbox"})


# Only a value explicitly printed alongside its own identity label is read natively.
# Generic "date", "number", stacked fields, graphics and other layouts use the visual field reader.
_NATIVE: dict[str, str] = {}


for field, label in (*[(k, v) for k, v in IDENTITY.items() if not k.endswith("_date")], ORDER, TOOLING):
    zh, en = label.rstrip("）").split("（")
    for label in (zh, en, zh + " / " + en):
        _NATIVE[compact(label)] = field


for field, labels in {
    "customer_part_number": ("Customer Part Number",),
    "organization_part_number": ("Organization Part Number",),
    "drawing_number": ("Drawing Number",),
    "engineering_change_level_date": ("编制日期", "日期（编制）", "Date(编制)", "Engineering Change Level Date"),
    "additional_engineering_changes_date": ("修订日期", "其他工程更改日期", "日期（修订）", "Date(修订)", "Additional Engineering Changes Date"),
}.items():
    _NATIVE.update({compact(label): field for label in labels})


_WARRANT = r"(?:零件提交保证书|零件送样保证书|partsubmissionwarrant)(?:[（(](?:psw|partsubmissionwarrant)[）)])?"


_CONTINUATION = r"\s*[-/（(]?\s*(?:续页|续表|continued|continuation)\s*[）)]?"


_ANNEX = r"(?:部门章授权声明|department(?:al)?\s+seal\s+authorization\s+statement|(?:附件|附页|附录|appendix|annex|attachment)(?:\s*[a-z0-9一二三四五]+)?(?:[:：\s-]+.+)?)"


_TITLE_SCHEMA = _object(heading=_TEXT, bbox={"anyOf": [_BOX, {"type": "null"}]}, pagination=_TEXT)


def page_sequence(text):
    match = re.fullmatch(r"(?:page\s*(\d+)\s*(?:of|/)\s*(\d+)|第(\d+)页[，,/]?共(\d+)页)", text.strip(), re.I)
    if match:
        n, total = (int(v) for v in match.groups() if v is not None)
        if 1 <= n <= total <= 10:
            return (n, total)
    return None


def page_kind(heading: str) -> str | None:
    folded = compact(heading)
    if re.fullmatch(_WARRANT, folded):
        return "body"
    if re.fullmatch(_WARRANT + _CONTINUATION, folded):
        return "continuation"
    if re.fullmatch(_ANNEX, heading.strip(), re.I):
        return "annex"
    return None


def page_image(path, number):
    with fitz.open(path) as doc:
        page = doc[number - 1]
        page.set_rotation(0)
        rect = page.rect
        if rect.is_empty or not math.isfinite(rect.get_area()) or rect.get_area() <= 0:
            raise unable("保证书原页尺寸无效。")
        scale = min(200 / 72, 4096 / max(rect.width, rect.height), math.sqrt(10_000_000 / rect.get_area()))
        return page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png")


class DocumentPage(_ScanFacts):
    def __init__(self, agent, path, page):
        self.agent, self.path, self.number = agent, path, page.number + 1
        page.set_rotation(0)
        self.page_size = page.rect.width, page.rect.height
        super().__init__(agent, b"", self.page_size)
        self.bounds: dict[str, list[float]] = {}
        self.native: dict[str, list[tuple[str, list[float]]]] = {}
        titles: list[tuple[str, str, list[float]]] = []
        folios = set()
        self.role_visual = False
        inline = []
        labels = []
        incomplete = set()
        lines = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
        # Text behind a scanned image is an OCR layer, not independent native evidence.
        pictures = [fitz.Rect(image["bbox"]) for image in page.get_image_info()]
        for block in lines:
            for line in block.get("lines", []):
                spans = line["spans"]
                box = fitz.Rect(line["bbox"])
                if any(box.intersects(pic) for pic in pictures) or any(not span.get("alpha", 255) for span in spans):
                    continue
                text = "".join(s["text"] for s in spans).strip()
                if kind := page_kind(text):
                    titles.append((kind, text, list(box)))
                if sequence := page_sequence(text):
                    folios.add(sequence)
                if name := _NATIVE.get(compact(text)):
                    if text.endswith((":", "：")):
                        labels.append((name, box))
                    else:
                        incomplete.add(name)
                else:
                    inline.append((text, box))
                pair = re.fullmatch(r"([^：:]+)[：:]\s*([^：:]+)", text)
                if pair and (name := _NATIVE.get(compact(pair[1]))) and pair[2].strip():
                    self.native.setdefault(name, []).append((pair[2].strip(), list(box)))
        # Some word processors position the label and its value in two text runs instead.
        # Accept only a single adjacent run on the same baseline; do not walk into another column.
        for name, box in labels:
            peers = [(t, r) for t, r in inline if t and ":" not in t and "：" not in t and 0 <= r.x0 - box.x1 <= box.height * 1.5 and abs(r.y1 - box.y1) <= min(r.height, box.height) / 5]
            if len(peers) == 1 and not any(c.x0 >= box.x1 and c.x0 < peers[0][1].x0 and abs(c.y1 - box.y1) <= box.height / 5 for _, c in labels):
                value, bound = peers[0]
                self.native.setdefault(name, []).append((value, list(box | bound)))
            else:
                incomplete.add(name)
        for name in incomplete:
            self.native.pop(name, None)
        if not titles:
            prompt = (
                "逐字转写本页自己的文档标题（含“续页”、附件编号等），不是正文中引用的标题。"
                "bbox 仅圈出该标题（坐标范围0–1000）；pagination 只逐字抄如 Page 1 of 2 的页码。无法辨识填 null；不要推测文件类型。"
            )
            observation = agent.transcribe(self.render(), prompt, _TITLE_SCHEMA, f"第{self.number}页标题")
            title = observation.get("heading")
            box_n = self.normalized_box(observation.get("bbox"))
            if box_n and isinstance(title, str) and (kind := page_kind(title)):
                titles.append((kind, title, box_n))
                self.role_visual = True
            if sequence := page_sequence(observation.get("pagination") or ""):
                folios.add(sequence)
        self.folio = next(iter(folios)) if len(folios) == 1 else None
        self.kind = titles[0][0] if titles and len({t[0] for t in titles}) == 1 else None
        if self.kind:
            _, heading, self.bounds["page_role"] = titles[0]
            self.cite("page_role", heading)

    def normalized_box(self, proposal):
        box = _subbox(proposal, (0, 0, 1000, 1000))
        return [round(v * side / 1000, 3) for v, side in zip(box, self.page_size * 2, strict=True)] if box else None

    def render(self) -> bytes:
        if not self.image:
            self.image = page_image(self.path, self.number)
        return self.image

    def get(self, name, default=None):
        if name in self.native:
            found = self.native[name]
            if len(found) != 1:
                return {"present": None}
            value, self.bounds[name] = found[0]
            return {"present": True, "value": value}
        idx = next((i for i, part in enumerate(PARTS) if name in part), None)
        if idx is None:
            return default
        if idx not in self.parts:
            names = tuple(n for n in PARTS[idx] if n not in self.native)
            prompt, schema = part_request(names)
            # Each field has a source region, not a synthetic cell or a presumed first page.
            schema = _object(**{n: _object(**prop["properties"], bbox={"anyOf": [_BOX, {"type": "null"}]}) for n, prop in schema["properties"].items()})
            prompt += (
                "\n净重照抄数值和该栏自己明确声明的单位，不从其他栏目推断。"
                "每个存在的字段用 bbox 圈出它在本页的标签和对应值或整组选项（0–1000坐标），无法定位写null。没有字段时 present=false 仅表示在本页完整核实没有。"
            )
            try:
                self.parts[idx] = self.agent.transcribe(self.render(), prompt, schema, f"保证书正文第{self.number}页")
            except GuardStop as exc:
                self.parts[idx] = exc
        if isinstance(self.parts[idx], GuardStop):
            raise self.parts[idx]
        field = self.parts[idx].get(name) or {}
        if field.get("present") is True:
            # The signature's own line box locates it as well as the box around its label and value.
            box = self.normalized_box(field.get("bbox")) or self.normalized_box(field.get("field_box"))
            if box is None:
                return {"present": None}
            self.bounds[name] = box
        return field

    def cite(self, name, excerpt):
        native = (name == "page_role" and not self.role_visual) or name in self.native
        bbox = self.bounds.get(name)
        loc = {"page": self.number, "source_sha256": self.agent._digest, "engine": "native_pdf" if native else "ocr_llm", "fact": name}
        if bbox:
            loc.update(kind="pdf_region", bbox=bbox, coordinate_system="pdf_points_unrotated")
        else:
            loc.update(kind="pdf_page")
        self.agent.witness(loc, excerpt, visual=not native)


class WarrantDocument(_ScanFacts):
    """Combine only explicitly scoped pages. Two independent PSWs must never make one passing warrant."""

    def __init__(self, agent: UaesWarrant, path: Path):
        self.agent = agent
        self.selected: dict[str, DocumentPage] = {}
        with fitz.open(path) as doc:
            if doc.needs_pass or not 1 <= len(doc) <= 10:
                raise unable("保证书原件不能打开或超出本次核对的页数范围。")
            pages = [DocumentPage(agent, path, p) for p in doc]
        self.pages = pages
        self.body = [p for p in pages if p.kind in {"body", "continuation"}]
        # Repeated warrant titles are one body only with a unique and complete printed folio sequence.
        folios = [p.folio for p in self.body]
        numbered = bool(folios) and Counter(folios) == Counter((i, len(folios)) for i in range(1, len(folios) + 1))
        if (sum(p.kind == "body" for p in pages) != 1 and not numbered) or any(p.kind is None for p in pages) or not any(p.kind == "body" for p in pages):
            raise unable("未能将原件各页唯一归属到一份保证书正文、其续页或附件，不能跨页拼接字段。")
        if len(self.body) > 1:
            ids = [p.get("customer_part_number") or {} for p in self.body]
            written = {v["value"] for v in ids if v.get("present") is True and v.get("value")}
            id_bound = len(written) == 1 and all(v.get("present") is True and v.get("value") for v in ids)
            unread_id = any(v.get("present") is None or (v.get("present") is True and v.get("value") is None) for v in ids)
            if unread_id or len(written) > 1 or not (numbered or id_bound):
                raise unable("正文页之间件号不同，或没有可核对的完整分页或一致件号，不能跨页拼接字段。")
        self.annex = {p.number for p in pages if p.kind == "annex"}

    def get(self, name, default=None):
        observations = [(p, p.get(name) or {}) for p in self.body]
        if any(f.get("present") is None for _, f in observations):
            return default
        present = [(p, f) for p, f in observations if f.get("present") is True]
        if len(present) > 1 and name in IDENTITY:
            if all(isinstance(f.get("value"), str) and f["value"] == present[0][1].get("value") for _, f in present):
                for p, f in present[1:]:
                    p.cite(name, f["value"])
                present = present[:1]
        if len(present) == 1:
            self.selected[name], field = present[0]
            if set(field) <= {"present", "bbox"}:
                self.selected[name].cite(name, "原件设有该字段／区域")
            return field
        if not present:
            for page, _ in observations:
                page.cite(name, "本页未见该字段")
            return {"present": False}
        return default

    def __getitem__(self, name):
        return self.get(name) or {}

    def signature(self):
        field = self.get(SIGNATURE[0])
        page = self.selected.get(SIGNATURE[0])
        if not (page and field):
            return {}
        page.render()
        read = self.agent._scan_signature(page, dict(field))
        boxes = [b for b in (field.get("field_box"), field.get("bbox")) if isinstance(b, list) and len(b) == 4 and all(type(v) is int for v in b)]
        if read.get("handwritten") is None and boxes:
            # A signature line's box can miss its line by a row. Its boxes are read once more, joined and grown by one row
            # above and below; the local reading must still name the supplier's signature line, not a neighbouring row.
            row = max(10, boxes[0][3] - boxes[0][1])
            wider = [min(b[0] for b in boxes), max(0, min(b[1] for b in boxes) - row), max(b[2] for b in boxes), min(1000, max(b[3] for b in boxes) + row)]
            read = self.agent._scan_signature(page, {**field, "field_box": wider})
        return read

    def seal(self):
        """An ink seal anywhere in the warrant file: one located imprint is enough. Absence needs every page of the file
        looked at whole, in two overlapping halves, and every candidate located there read on its own crop as something other
        than an imprint; the product owner decided (2026-11-24) that a completely read original without a seal fails. A page
        with an unconfirmed candidate, or more candidates than the read budget, keeps the fact open."""
        unknown = False
        # The warrant's own pages first, then its annexes: a seal on any page of the file counts.
        for page in [*self.body, *(p for p in self.pages if p not in self.body)]:
            result = self.page_seal(page)
            if result is True:
                return True
            unknown |= result is None
        return None if unknown else False

    def page_seal(self, page: DocumentPage) -> bool | None:
        from PIL import Image

        agent = self.agent
        with Image.open(BytesIO(page.render())) as image:
            w, h = image.size
            crops: dict[tuple[int, int, int, int], dict] = {}
            cleared = True
            for panel in ((0, 0, w, (h * 55 + 99) // 100), (0, h * 45 // 100, w, h)):
                result = agent.transcribe(_local_image(image, panel), _STAMP_FIND, _STAMP_SEARCH, "印章全页分区定位")
                boxes = result.get("candidates")
                if not isinstance(boxes, list):
                    cleared = False
                    continue
                looked = True
                for proposal in boxes:
                    box = _subbox(proposal, panel)
                    if box is None:
                        looked = False
                        continue
                    # The mark with its surroundings, so it is read whole and in place (a header logo beside the form title,
                    # an imprint over a signing line), not as a clipped fragment.
                    pad_x, pad_y = max(16, (box[2] - box[0]) // 2), max(16, (box[3] - box[1]) // 2)
                    box = (max(0, box[0] - pad_x), max(0, box[1] - pad_y), min(w, box[2] + pad_x), min(h, box[3] + pad_y))
                    if len(set(image.crop(box).convert("L").getextrema())) == 1:
                        continue  # Blank paper: nothing is drawn there, so no imprint either.
                    if box not in crops:
                        if len(crops) >= _STAMP_CROPS:
                            looked = False
                            continue
                        crops[box] = agent.transcribe(_local_image(image, box), _STAMP_READ, _STAMP_LOCAL, "疑似印迹的原件局部")
                    local = crops[box]
                    kind, detail = local.get("kind"), local.get("detail")
                    if not isinstance(detail, str) or not detail.strip():
                        looked = False
                        continue
                    agent._scan_note(page, image, box, SEAL[0], f"{kind}：{detail}")
                    if kind == "imprint":
                        return True
                    if kind not in _NOT_IMPRINT:
                        looked = False
                if looked:
                    agent._scan_note(page, image, panel, SEAL[0], "本图区域已看过，所定位的图形均不是盖章印迹")
                cleared = cleared and looked
        return False if cleared else None


_IMAGE_PAGE = object()


# An embedded picture of an Excel warrant is read for two separate things it shows: a seal face and handwriting. Asking
# for one category that also said whether it was an actual ink impression made the same electronic seal graphic read as
# imprint, printed logo, digital signature or uncertain from run to run. A seal counts as its impression or its image
# (公章、专用章等的印迹或其图像), as the other UAES picture readings count it; who stamped it is not asked.
EMBEDDED_FACTS = _object(seal=_MARK, seal_text=_TEXT, handwriting=_MARK, detail=_TEXT)


EMBEDDED_READ = (
    "这是零件提交保证书工作表中嵌入的一张图片。只描述图片本身，不判断是否合格，不推断是谁签字盖章、是否在本文件上亲笔签署或当场盖章。\n"
    "seal：图中有单位印章的印面图形为 true，即公章、合同章、专用章、受控章等：有圆形、椭圆或方形边框，沿框或框内排着单位名称、章名等文字印文；"
    "不论它是盖出的印迹、扫描图还是电子章图形。商标或表头标志、打印文字或表格、二维码、没有文字印文的几何符号或图标、手写、勾选框、空白为 false。"
    "图形残缺或模糊到不能确定为 null。\n"
    "seal_text：照录印章上的文字印文；读不出或不是印章写 null。\n"
    "handwriting：图中有手写笔迹（签名或手写字）为 true，没有为 false，看不清为 null。\n"
    "detail：写出图中具体可见的内容。"
)


_EMBEDDED_CORRECTION = "仅输出 JSON 对象，包含 seal、seal_text、handwriting、detail 四个字段；seal 和 handwriting 只能是 true、false 或 null。不加解释或代码块。"


def submission_detail(text: str) -> bool:
    """Positive witnesses only, not an exhaustive definition of substantive Chinese or English prose."""
    if re.search(r"(?:[.][a-z]{2,6}\b|附件名|文件名|示例|上批|仅供参考|其他零件|上次提交|example)", text, re.I) or re.match(r"\s*(?:[=]|(?:详见|参见|见|see\b|refer to\b|附件|附页|附表))", text, re.I):
        return False
    return bool(
        re.search(r"(?:生产节拍|节拍|cycle time)\s*[:=：]?\s*\d+(?:[.]\d+)?\s*(?:秒|分|s\b|min\b)", text, re.I)
        or re.search(r"(?:[一二三四五六七八九十两\d]+模[一二三四五六七八九十两\d]+穴|(?:模腔数|工位数|cavities|stations)\s*[:=：]?\s*[1-9]\d*(?![\d.]))", text, re.I)
        or re.search(r"(?:基准版本|试装批次)\s*[:=：]\s*[A-Za-z0-9-]*\d[A-Za-z0-9-]*", text)
        or re.search(r"检具(?:状态)?\s*[:=：]?\s*已(?:检定|校准|停用|更换)", text)
    )


class UaesWarrant(Reader):
    """The reader and clause checks of this document type."""

    DOCUMENT = ((), (), ())

    EXTRA_RESOURCE = combine(DOCUMENT)

    SUPPORTED_EXTENSIONS = frozenset({".xlsx", ".xls", ".xlsm", ".docx", ".pdf"})

    TABLES = False

    def transcription(self) -> Any:
        if "_transcription" not in self.__dict__:
            try:
                self._transcription: Any = self._transcribe()
            except GuardStop as stop:
                self._transcription = stop
        if isinstance(self._transcription, GuardStop):
            raise self._transcription
        return self._transcription

    def _read_xls(self, path: str) -> dict[str, Any]:
        try:
            sheet = _XlsWarrant(path)
        except GuardStop:
            raise
        except Exception:
            raise unable("零件提交保证书工作簿未能完整读取，需人工复核。") from None
        self._sheet = sheet
        self._where: dict[str, tuple[dict[str, Any], bool]] = {}
        facts: dict[str, Any] = {}

        def place(name: str, start: tuple[int, int], end: tuple[int, int] | None = None, *, visual: bool = False) -> None:
            locator = {"kind": "xlsx_cell", "sheet": sheet.sheet.name, "cell": _cell_name(*start)}
            if end is not None and end != start:
                locator = {"kind": "xlsx_range", "sheet": sheet.sheet.name, "start": _cell_name(*start), "end": _cell_name(*end)}
            self._where[name] = (locator, visual)

        def one(words: tuple[str, ...]) -> tuple[bool | None, tuple[int, int] | None]:
            cells = sheet.find(words)
            return (True, cells[0]) if len(cells) == 1 else (None if cells else False, None)

        signature_rows = [row for row, _column in sheet.find(XLS_SIGNATURE)]

        def nearest(words: tuple[str, ...]) -> tuple[bool | None, tuple[int, int] | None]:
            # The signer's contact labels are the first ones under the supplier's signature line (the customer's repeat them).
            cells = sorted(cell for cell in sheet.find(words) if len(signature_rows) == 1 and cell[0] >= signature_rows[0])
            return (True, cells[0]) if cells else (None if sheet.find(words) else False, None)

        labels: dict[str, tuple[int, int]] = {}
        for name, (words, where) in XLS_FIELDS.items():
            present, cell = nearest(words) if name in CONTACT else one(words)
            facts[name] = {"present": present, "value": None}
            if cell is not None:
                labels[name] = cell
                facts[name]["value"], at = (sheet.right if where == "right" else sheet.above)(*cell)
                place(name, at)
        tooling = next((cells for words in XLS_TOOLING if (cells := sheet.find(words))), [])
        facts[TOOLING[0]] = {"present": bool(tooling) if len(tooling) <= 1 else None, "value": None}
        if len(tooling) == 1:
            facts[TOOLING[0]]["value"], at = sheet.right(*tooling[0])
            place(TOOLING[0], at)
        for name, field in XLS_DATES.items():
            owner = labels.get(field)
            dates = [cell for cell in sheet.find(XLS_DATE) if owner is not None and cell[0] == owner[0] and cell[1] > owner[1]]
            facts[name] = {"present": True if len(dates) == 1 else (None if dates or owner is None else False), "value": None}
            if len(dates) == 1:
                facts[name]["value"], at = sheet.right(*dates[0])
                place(name, at)
        for name, words in XLS_AREAS.items():
            facts[name] = {"present": one(words)[0]}
        for name, (words, until) in XLS_CHOICES.items():
            present, cell = one(words)
            facts[name] = {"present": present, "options": []}
            if cell is None:
                continue
            end = cell[0] + 1
            if until is not None:
                ends = [found for found in sheet.find(until) if found[0] > cell[0]]
                if len(ends) != 1:
                    facts[name]["present"] = None
                    continue
                end = ends[0][0]
            boxes = sorted((shape for shape in sheet.shapes if shape.kind == _CHECKBOX and cell[0] <= shape.anchor[0] < end), key=lambda shape: shape.anchor[:2])
            for box in boxes:
                label, at = (box.caption, (box.anchor[0], box.anchor[1])) if box.caption else sheet.first_right(box.anchor[0], box.anchor[1])
                facts[name]["options"].append({"label": label, "checked": box.checked, "cell": at})
            if boxes:
                place(name, cell, (end - 1, max(box.anchor[3] for box in boxes)))
        other = next((option for option in facts[REASON[0]]["options"] if any(word in compact(option["label"]) for word in _OTHER)), None)
        facts[REASON_OTHER[0]] = {"present": None if other is None else True, "value": None}
        if other is not None:
            facts[REASON_OTHER[0]]["value"], at = sheet.right(*other["cell"])
            place(REASON_OTHER[0], at)
        present, cell = one(XLS_SIGNATURE)
        facts[SIGNATURE[0]] = {"present": present, "handwritten": None, "value": sheet.right(*cell)[0] if cell else None}
        self._signature_cell = cell
        facts["signed_date"] = {"present": False, "value": None}
        if cell is not None:
            place(SIGNATURE[0], cell)
            dates = [found for found in sheet.find(XLS_DATE) if found[0] == cell[0] and found[1] > cell[1]]
            facts["signed_date"] = {"present": True if len(dates) == 1 else None, "value": None}
            if len(dates) == 1:
                facts["signed_date"]["value"], at = sheet.right(*dates[0])
                place("signed_date", at)
        self._read_results(sheet, facts, place)
        return facts

    def _read_results(self, sheet: _XlsWarrant, facts: dict[str, Any], place: Any) -> None:
        """The results area: the label row down to the declaration; its result and yes/no boxes by caption."""
        starts = [cell for words in RESULT_AREA_NAMES for cell in sheet.find((words,)) if cell[1] <= 3]
        facts[RESULTS_AREA[0]] = {"present": bool(starts)}
        for name in RESULTS:
            facts[name] = {"present": False if not starts else None, "checked": None, "value": ""}
        facts[MEETS[0]] = {"present": False if not starts else None, "options": []}
        if not starts:
            return
        first = min(row for row, _column in starts)
        ends = [row for words in RESULT_END for row, _column in sheet.find((words,)) if row > first]
        last = min(ends) if ends else first + 4
        boxes = [shape for shape in sheet.shapes if shape.kind == _CHECKBOX and first <= shape.anchor[0] < last]
        for name, words in RESULT_WORDS.items():
            found = [box for box in boxes if any(word in compact(box.caption) for word in words)]
            if len(found) == 1:
                facts[name] = {"present": True, "checked": found[0].checked, "value": ""}
                place(name, found[0].anchor[:2])
            else:
                written = [(row, column, text) for row, column, text in sheet.row_texts(first, last) if any(word in compact(text) for word in words)]
                facts[name] = {"present": True if written else False, "checked": None if written else None, "value": ""}
        meets = [cell for cell in sheet.find(("满足所有",)) if first <= cell[0] < last]
        if len(meets) == 1:
            row = meets[0][0]
            options = [box for box in boxes if box.anchor[0] <= row <= box.anchor[2] and compact(box.caption) in {"yes", "no", "是", "否"}]
            facts[MEETS[0]] = {"present": True, "options": [{"label": box.caption, "checked": box.checked} for box in sorted(options, key=lambda box: box.anchor[1])]}
            place(MEETS[0], meets[0])
        else:
            facts[MEETS[0]] = {"present": None if meets else False, "options": []}
        # Words written in the area besides the printed labels: a result written as NG / 不合格.
        self._results_text = [text for _row, _column, text in sheet.row_texts(first, last)]

    @staticmethod
    def _any(values: list[bool | None]) -> bool | None:
        return True if True in values else (False if all(value is False for value in values) else None)

    def _scan_signature(self, scan: _ScanFacts, field: dict[str, Any]) -> dict[str, Any]:
        from PIL import Image

        field["handwritten"] = None
        with Image.open(BytesIO(scan.image)) as image:
            box = _subbox(field.get("field_box"), (0, 0, *image.size))
            if box is None:
                return field
            local = self.transcribe(_local_image(image, box), _SIGN_READ, _SIGN_LOCAL, "供方签署栏局部")
            label = compact(local.get("label"))
            bound = re.search(r"(?:供方|供应商|供應商).*(?:签字|签名|簽名|簽字)|(?:supplier|organization).{0,32}signature", label)
            detail = local.get("detail")
            customer = re.search(r"customer|purchaser|buyer|客户|顧客|顾客|客戶", label)
            if not bound or customer or local.get("entire_field") is not True or not isinstance(detail, str) or not detail.strip():
                return field
            mark = local.get("mark")
            self._scan_note(scan, image, box, SIGNATURE[0], f"{local['label']}：{detail}")
            if mark in {"handwriting", "digital_signature", "printed_text", "blank"}:
                field["handwritten"] = mark == "handwriting"
        return field

    def _range(self, shape: _Shape, sheet_name: str | None = None) -> dict[str, Any]:
        top, left, bottom, right = shape.anchor
        return {"kind": "xlsx_range", "sheet": sheet_name or self._sheet.sheet.name, "start": _cell_name(top, left), "end": _cell_name(bottom, right)}

    def first_submission(self) -> bool:
        """Whether the reason checked is 首次提交 (Initial submission)."""
        options = (self.transcription().get(REASON[0]) or {}).get("options") or []
        return any(option.get("checked") is True and any(word in compact(option.get("label")) for word in ("首次提交", "initialsubmission")) for option in options)

    @rule("供方和买方资料材料申报及IMDS")
    def rule_2(self, ctx: RuleContext):
        reading = _Reading(self)
        if reading.present(*SUPPLIER_AREA):
            reading.field(*SUPPLIER_NAME)
        if reading.present(*CUSTOMER_AREA):
            for name, label in CUSTOMER.items():
                reading.field(name, label)
        reading.one_of(*SUBSTANCES)
        reading.field(*IMDS)
        return reading.decided("供方公司名称、买方三项资料、材料信息恰好勾选一项与IMDS均已填写。")

    @rule("提交原因选择与其它说明")
    def rule_4(self, ctx: RuleContext):
        reading = _Reading(self)
        name, label = REASON
        if (reading.facts.get(name) or {}).get("present") is False:
            self.note(name, "未见供方代表签字栏")
            return "NG", "零件提交保证书缺少“提交原因”字段。"
        checked = reading.choice(name, label)
        if checked is not None:
            if not checked:
                return "NG", "零件提交保证书“提交原因”没有勾选任何选项。"
            if any(word in compact(option.get("label")) for option in checked for word in _OTHER):
                reading.field(*REASON_OTHER)
        other = any(word in compact(option.get("label")) for option in checked or [] for word in _OTHER)
        return reading.decided("提交原因已勾选（" + "、".join(str(option.get("label") or "").strip() for option in checked or []) + "）" + ("，“其它”的说明已填写。" if other else "。"))

    @rule("提交等级同义合并后唯一勾选")
    def rule_5(self, ctx: RuleContext):
        reading = _Reading(self)
        name, label = LEVEL
        if (reading.facts.get(name) or {}).get("present") is False:
            self.note(name, "未见供方代表签字栏")
            return "NG", "零件提交保证书缺少“要求提交的等级”字段。"
        checked = reading.choice(name, label)
        if checked is None:
            return reading.decided("")
        if not checked:
            return "NG", "零件提交保证书“要求提交的等级”没有勾选任何等级。"
        # Synonyms count once: 等级3, Level 3 and 等级三 are one level.
        levels = set()
        for option in checked:
            text = unicodedata.normalize("NFKC", str(option.get("label") or ""))
            match = _PSW_LEVEL.search(text)
            levels.add(_CN_DIGITS.get(match.group(1), match.group(1)) if match else compact(text))
        if len(levels) != 1:
            return "NG", "零件提交保证书“要求提交的等级”同义合并后仍勾选了多项：" + "、".join(str(option.get("label") or "")[:20] for option in checked) + "。"
        return "PASS", f"要求提交的等级恰好勾选一项：{str(checked[0].get('label') or '')[:40]}。"

    def approvals(self) -> list[Any]:
        """Same-round customer engineering approvals or deviation permits."""
        return list({item.audit_id: item for item in [*self.batch_files(*_APPROVAL_KINDS), *self.named_files(_APPROVAL_NAMES)]}.values())

    @rule("提交结果四项结论与偏差依据")
    def rule_6(self, ctx: RuleContext):
        facts = self.transcription()
        area = facts.get(RESULTS_AREA[0]) or {}
        if area.get("present") is False:
            return "NG", "零件提交保证书没有“提交结果”区。"
        if area.get("present") is None:
            raise unable("未能从零件提交保证书原件辨识“提交结果”区，需人工复核。")
        missing, unknown, rejected = [], [], []
        for name, label in RESULTS.items():
            result = facts.get(name) or {}
            value = str(result.get("value") or "").strip()
            if result.get("present") is False:
                missing.append(f"{label}（未设该项）")
            elif value and any(word in compact(value) for word in _REJECTED):
                rejected.append(f"{label}“{value}”")
                self.note(name, value)
            elif result.get("checked") is True or (value and compact(value) not in PLACEHOLDERS):
                self.note(name, value or "已勾选")
            elif result.get("checked") is False:
                self.note(name, "未勾选")
                missing.append(f"{label}未勾选、无明确取值")
            else:
                unknown.append(label)
        rejected += [f"提交结果区写有“{text}”" for text in getattr(self, "_results_text", []) if compact(text) in {"ng", "不合格", "不满足"}]
        meets = facts.get(MEETS[0]) or {}
        verdict = None
        if meets.get("present") is False:
            missing.append("“这些结果满足所有图样和规范要求”一项（未设该项）")
        elif meets.get("present") is None or any(option.get("checked") is None for option in meets.get("options") or []):
            unknown.append("“这些结果满足所有图样和规范要求”的是/否勾选")
        else:
            checked = [compact(option.get("label")) for option in meets.get("options") or [] if option.get("checked") is True]
            self.note(MEETS[0], "、".join(checked) or "未勾选")
            if len(checked) != 1:
                missing.append("“这些结果满足所有图样和规范要求”" + ("未勾选“是”或“否”，结论缺失" if not checked else "同时勾选了“是”和“否”"))
            else:
                verdict = checked[0] in {"yes", "是"}
        if verdict is True and rejected:
            return "NG", "零件提交保证书结论与结果矛盾：勾选“是”（满足所有要求），但" + "、".join(rejected) + "。"
        if missing:
            return "NG", "零件提交保证书提交结果区不完整：" + "；".join(missing) + "。"
        if unknown:
            raise unable(f"未能从零件提交保证书原件辨识{'、'.join(unknown)}，需人工复核。")
        if verdict is False or rejected:
            approvals = self.approvals()
            if not approvals:
                self.need("顾客工程批准或偏差许可")
                return "NG", "零件提交保证书未获偏差即提交：" + ("勾选“否”（不满足所有要求）" if verdict is False else "、".join(rejected)) + "，同批次没有顾客工程批准或偏差许可。"
            raise unable(
                f"零件提交保证书{'勾选“否”' if verdict is False else '结果标有不合格'}"
                f"；同批次有{'、'.join(original_name(item) for item in approvals)}，检查程序未能核对其是否覆盖该不合格项，需人工复核。"
            )
        return "PASS", "提交结果区四项结果均已勾选或取值，结论勾选“是”，结果中没有不合格项。"

    def plan_header(self, ctx: RuleContext, item: Any) -> tuple[list[tuple[str, Place]], list[tuple[str, Place]]]:
        """(part numbers, part names) written in a control plan's header, with where each was read."""
        numbers: list[tuple[str, Place]] = []
        names: list[tuple[str, Place]] = []
        with self.reading(ctx, item, ((), (), ())):
            for ws in ctx.workbook.worksheets:
                sheet = Sheet(ctx, ws)
                rows, width = sheet_extent(sheet)
                cells = filled_cells(sheet)
                heading = min((cell.row_index for cell in cells if any(word in compact(cell_text(cell)) for word in CP_HEADING)), default=min(rows, 40))
                for cell in cells:
                    if cell.row_index >= heading:
                        continue
                    raw = cell_text(cell)
                    match = re.match(r"(.*?)[:：](.*)", raw, re.S)
                    label, after = (compact(match.group(1)), match.group(2).strip()) if match else (compact(raw), "")
                    if any(word in label for word in CP_NOT_PART):
                        continue
                    kind = numbers if any(word in label for word in CP_PART_NUMBER) else names if any(word in label for word in CP_PART_NAME) else None
                    if kind is None or len(label) > 40:
                        continue
                    value, at = after, (cell.row_index, cell.col_index)
                    if not value:
                        right = next((other for other in cells if other.row_index == cell.row_index and other.col_index > cell.col_index), None)
                        below = sheet.cell(cell.row_index + 1, cell.col_index)
                        if right is not None and right.col_index - cell.col_index <= 3 and not self.labelish(cell_text(right)):
                            value, at = cell_text(right), (right.row_index, right.col_index)
                        elif below.has_data() and not self.labelish(str(below.value())):
                            value, at = str(below.value()).strip(), (cell.row_index + 1, cell.col_index)
                    if value:
                        kind.append((value, Place.of(f"控制计划《{original_name(item)}》“{ws.title}”{_cell_name(*at)}", sheet, *at)))
        return numbers, names

    @staticmethod
    def labelish(value: str) -> bool:
        raw = str(value or "").strip()
        return raw.endswith((":", "：")) or any(word in compact(raw) for word in CP_LABEL_WORDS)

    @rule("PSW与同批控制计划表头零件号零件名称一致")
    def rule_7(self, ctx: RuleContext):
        plans = self.batch_files(_CP_KIND)
        if not plans:
            return "NA", "同批次未提交控制计划，本条不适用（缺件只在包级报告一次）。"
        reading = _Reading(self)
        number = reading.field("customer_part_number", IDENTITY["customer_part_number"])
        name = reading.field("part_name", IDENTITY["part_name"])
        if reading.unknown and not reading.failed:
            return reading.decided("")
        failures, unsure, matched = [f"零件提交保证书{item}" for item in reading.failed], [], []
        for plan in plans:
            if Path(str(plan.file_url)).suffix.lower() == ".pdf" and self.unread_pages(str(plan.file_url)):
                raise unable(f"控制计划《{original_name(plan)}》为扫描件，检查程序未能读取其表头，需人工复核。")
            numbers, names = self.plan_header(ctx, plan)
            written = {_identity(value) for value, _place in numbers if compact(value) not in PLACEHOLDERS}
            if len(written) != 1:
                raise unable(f"控制计划《{original_name(plan)}》表头未能读出唯一的零件号（读到：{'、'.join(value for value, _place in numbers) or '无'}），需人工复核。")
            theirs, where = numbers[0]
            self.named(where)
            if number is not None and _identity(number) != next(iter(written)):
                self.need("控制计划", part=number, found=theirs)
                failures.append(f"客户零件号“{number}”与{where}零件号“{theirs}”不一致（比对源错配）")
            plan_names = [(value, place) for value, place in names if compact(value) not in PLACEHOLDERS]
            if not plan_names:
                raise unable(f"控制计划《{original_name(plan)}》表头未能读出零件名称，需人工复核。")
            title, at = plan_names[0]
            self.named(at)
            if name is None:
                continue
            ours, other = compact(name), compact(title)
            cjk = lambda text: re.sub(r"[^一-鿿]", "", text)  # noqa: E731
            if ours == other or (cjk(ours) and cjk(ours) == cjk(other)):
                matched.append(f"零件名称“{name}”与{at}“{title}”一致")
            elif cjk(ours) and cjk(other) and (cjk(ours) in cjk(other) or cjk(other) in cjk(ours)):
                unsure.append(f"零件名称“{name}”与{at}“{title}”字面不同、一方包含另一方，是否属简称扩展")
            else:
                failures.append(f"零件名称“{name}”与{at}“{title}”不一致")
        if failures:
            return "NG", "零件提交保证书与同批次控制计划表头不一致：" + "；".join(failures) + "。"
        if unsure:
            raise unable("零件号一致；" + "；".join(unsure) + "，需人工判断。")
        return "PASS", f"零件提交保证书客户零件号“{number}”与同批次控制计划零件号一致；" + "；".join(matched) + "。"

    def _transcribe(self) -> Any:
        path = Path(str(self.audit_file.file_url))
        if path.suffix.lower() == ".xls":
            return self._read_xls(str(path))
        if path.suffix.lower() != ".pdf":
            raise unable("检查程序尚未声明此格式零件提交保证书的读取方式，需人工复核。")
        with path.open("rb") as source:
            self._digest = hashlib.file_digest(source, "sha256").hexdigest()
        expected = (self.audit_file.file_metadata or {}).get("source_sha256")
        if expected and expected != self._digest:
            raise unable("保证书与冻结原件不符，不能核对。")
        return WarrantDocument(self, path)

    def note(self, fact: str, value: str) -> None:
        document = self.transcription()
        if isinstance(document, WarrantDocument):
            if page := document.selected.get(fact):
                page.cite(fact, value)
        elif fact in self._where:
            locator, visual = self._where[fact]
            self.witness(locator, value, visual=visual)

    def _scan_note(self, scan, image, box, fact, detail) -> None:
        sx, sy = scan.page_size[0] / image.width, scan.page_size[1] / image.height
        scan.bounds[fact] = [round(v * k, 3) for v, k in zip(box, (sx, sy, sx, sy), strict=True)]
        scan.cite(fact, detail)

    def signature(self) -> dict[str, Any]:
        document = self.transcription()
        if isinstance(document, WarrantDocument):
            return document.signature()
        field = dict(document.get(SIGNATURE[0]) or {})
        if self._signature_cell is None:
            return field
        # An embedded picture of handwriting on the signature line is the handwritten signature (product owner, 2026-11-24).
        row, column = self._signature_cell
        boundary = min((c for r, c in self._sheet.labels if r == row and c > column), default=self._sheet.sheet.ncols + 1)
        values = []
        for shape in self._sheet.shapes:
            top, left, bottom, right = shape.anchor
            if shape.kind in {_CHECKBOX, 0x19} or not (top <= row <= bottom and right > column and left < boundary):
                continue
            mark = self._picture(shape)["handwritten_signature"] if shape.kind == _PICTURE else None
            if mark is True:
                self.witness(self._range(shape), "供方签署栏有嵌入的手写签名图片", visual=True)
            values.append(mark)
        field["handwritten"] = self._any(values)
        return field

    @rule("供方代表手写签字印章与联系信息")
    def rule_3(self, ctx: RuleContext):
        """PSW:3: a Title read in full with no job title written in it is an incomplete contact
        detail (product owner, 2026-11-24); a reading of the role that does not match the original stays open."""
        reading = _Reading(self)
        name, label = SIGNATURE
        if (reading.facts.get(name) or {}).get("present") is False:
            self.note(name, "未见供方代表签字栏")
            return "NG", "零件提交保证书中缺少供方代表签字字段。"
        contact, invalid = [], []
        for field, words in CONTACT.items():
            value = reading.field(field, words)
            if value is None:
                continue
            text = unicodedata.normalize("NFKC", value)
            if field == "title" and isinstance(reading.facts, _ScanFacts):
                role = reading.facts[field].get("role_as_written")
                if role is None:
                    invalid.append(f"职务（Title）只写“{value}”，未见职务")
                elif not isinstance(role, str) or not role.strip() or compact(role) not in compact(value):
                    reading.unknown.append(f"Title 原文“{value}”中可辨识的职务")
            if field == "phone" and len(re.sub(r"\D", "", text)) < 7:
                invalid.append(f"电话号码“{value}”格式不合法")
            elif field == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", text.strip()):
                invalid.append(f"电子邮箱“{value}”格式不合法")
            elif field == "signed_date" and not SIGNED_DATE.search(text):
                invalid.append(f"签署日期“{value}”不是日期")
            contact.append(f"{words.split('（')[0]}{value}")
        missing = [failure for failure in reading.failed if failure.startswith("缺少") or failure.endswith("为空")]
        if missing or invalid:
            reading.failed[:] = [failure for failure in reading.failed if failure not in missing]
            reading.failed.insert(0, "联系信息不完整：" + "、".join([*missing, *invalid]))
        if reading.present(name, label):
            try:
                signature = self.signature()
            except GuardStop as stop:
                if stop.decision != Decision.UNABLE:
                    raise
                signature = {"handwritten": None}
            signed = signature.get("handwritten")
            if signed is False:
                if not isinstance(reading.facts, _ScanFacts):
                    self.note(name, signature.get("value") or "签署线未见手写笔迹")
                reading.failed.append(f"{label}没有手写签名")
            elif signed is None:
                reading.unknown.append(f"{label}是否手写")
        try:
            seen = self.seal()
        except GuardStop as stop:
            if stop.decision != Decision.UNABLE:
                raise
            seen = None
        if seen is False:
            reading.failed.append("原件上未找到印章")
        elif seen is None:
            reading.unknown.append("原件上是否有印章")
        if reading.failed and reading.unknown:
            return "NG", "零件提交保证书" + "；".join(reading.failed) + "。另未核实：" + "、".join(reading.unknown) + "。"
        return reading.decided(f"零件提交保证书有供方代表手写签字和印章，签署区{'、'.join(contact)}。")

    def seal(self) -> bool | None:
        document = self.transcription()
        if isinstance(document, WarrantDocument):
            return document.seal()
        complete = True
        for sheet_name in (self._sheet.sheet.name, *(name for name in self._sheet.extents if name != self._sheet.sheet.name)):
            try:
                shapes = self._sheet.shapes if sheet_name == self._sheet.sheet.name else sheet_shapes(str(self.audit_file.file_url), sheet_name)
            except (OSError, ValueError, struct.error):
                complete = False
                continue
            for shape in shapes:
                if shape.kind in {_CHECKBOX, 0x19}:  # Form controls and BIFF cell comments are not applied marks.
                    continue
                mark = self._picture(shape)["ink_seal"] if shape.kind == _PICTURE else None
                if mark is True:
                    self.witness(self._range(shape, sheet_name), self._picture(shape)["detail"], visual=True)
                    return True
                if mark is None:
                    complete = False
            self.witness(
                {"kind": "xlsx_range", "sheet": sheet_name, "start": "A1", "end": _cell_name(*self._sheet.extents[sheet_name]), "scope": "worksheet_drawing_inventory"},
                f"核对该表绘图对象，共 {len(shapes)} 个",
            )
        return False if complete else None

    def _picture(self, shape: _Shape) -> dict[str, Any]:
        """One embedded picture, read once per file (at most six): whether it shows a seal face and whether handwriting."""
        cache = self.__dict__.setdefault("_pictures", {})
        if shape not in cache:
            unknown = {"handwritten_signature": None, "ink_seal": None, "detail": ""}
            if shape.picture is None or len(cache) >= 6:
                return unknown
            from PIL import Image

            output = BytesIO()
            try:
                with Image.open(BytesIO(shape.picture)) as image:
                    image.convert("RGB").save(output, format="PNG")
            except (ValueError, OSError):
                cache[shape] = unknown
                return unknown
            local = self.transcribe(output.getvalue(), EMBEDDED_READ, EMBEDDED_FACTS, "零件提交保证书上的图片", output_correction=_EMBEDDED_CORRECTION)
            seal, legend, written, detail = (local.get(key) for key in ("seal", "seal_text", "handwriting", "detail"))
            legend = legend.strip() if isinstance(legend, str) else ""
            cache[shape] = unknown
            if isinstance(detail, str) and detail.strip():
                # A seal face is witnessed by its legend: a seal-like figure whose legend cannot be read is not certified.
                found = (True if legend else None) if seal is True else seal if seal is False else None
                cache[shape] = {
                    "handwritten_signature": written if isinstance(written, bool) else None,
                    "ink_seal": found,
                    "detail": f"印文“{legend}”；{detail.strip()}" if found else detail.strip(),
                }
        return cache[shape]

    def transcribe(self, image: bytes, prompt: str, schema: dict[str, Any], subject: str, *, output_correction: str | None = None) -> dict[str, Any]:
        if schema is PICTURE_SCHEMA:
            output_correction = "仅输出 JSON 对象，包含 kind 和 detail 两个字段。kind 必须是允许的字符串；无法判断时 kind 写 uncertain，detail 写 null。不加解释或代码块。"
        # The picture, signature and seal prompts all have string choices. The strict structured reader
        # requires the primitive type alongside the enum, even though enum alone is valid JSON Schema.
        fields = schema["properties"]
        if any("enum" in value and "type" not in value for value in fields.values()):
            schema = {**schema, "properties": {key: {"type": "string", **value} if "enum" in value else value for key, value in fields.items()}}
        return super().transcribe(image, prompt, schema, subject, output_correction=output_correction)

    def check_explanation(self, audit: _Reading, value: str) -> None:
        """A reference is not an observation. Resolve only bounded, unambiguous locations in frozen originals."""
        text = unicodedata.normalize("NFKC", value.strip())
        if compact(text) in PLACEHOLDERS:
            audit.failed.append(f"说明/解释/备注栏只填占位词“{value}”，没有实质内容")
            return
        if compact(text) in _NO_POINTER or re.fullmatch(r"[■█⬛]+", text):
            audit.failed.append(f"说明/解释/备注栏“{value}”未提供具体内容")
            return
        # Stop at actual, independently readable submission data. A number in a filename or a page is not data.
        if submission_detail(text):
            return
        if not re.search(r"见|参[见照阅]|附[页件表录]|详述于|参考|attachment|appendix|annex|\bsee\b|[.]pdf|[.]xlsx?|!", text, re.I):
            audit.unknown.append("说明栏有文字但未核实具体提交信息：“" + value + "”")
            return

        # A workbook cell, optionally qualified by a named attachment; or a numbered page in a named PDF.
        # No probing of paths taken from the form: exact match against the original names in this frozen batch.
        ref = re.sub(r"^(?:详见|参见|见|see\s+|refer to\s+)", "", text, count=1, flags=re.I).strip()
        refs = list(self.group_context.by_audit_id.values()) if self.group_context is not None else []
        external = re.fullmatch(r"[《\[]([^》\]]+)[》\]]\s*(.*)", ref)
        item = self.audit_file
        if external:
            name, ref = external.groups()
            matching = [f for f in refs if f.audit_id != self.audit_file.audit_id and original_name(f) == name]
            if len(matching) != 1:
                if not matching and (self.group_context is None or self.group_context.unavailable_files):
                    audit.unknown.append(f"同批资料未能核全，无法确认说明栏所引《{name}》是否随附")
                elif matching:
                    audit.unknown.append(f"引用的《{name}》有多个同名原件")
                else:
                    audit.failed.append(f"说明栏引用的《{name}》未随附")
                return
            item = matching[0]
        path = Path(str(item.file_url))
        cell = re.fullmatch(r"'?([^'!]+?)'?\s*!\s*[$]?([A-Za-z]{1,3})[$]?([1-9][0-9]{0,6})", ref)
        page = re.fullmatch(r"(?:第\s*([1-9][0-9]*)\s*页|p(?:age)?[.]?\s*([1-9][0-9]*))", ref, re.I)
        if (not cell or path.suffix.lower() not in {".xls", ".xlsx", ".xlsm"}) and (not page or path.suffix.lower() != ".pdf"):
            audit.unknown.append(f"说明栏的引用“{value}”未核到随附页的具体数据，不能仅凭名称认定")
            return
        expected = (getattr(item, "file_metadata", None) or {}).get("source_sha256")
        if expected and hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise unable("随附资料与冻结原件不符，不能核对说明。")
        if cell and item is self.audit_file and getattr(getattr(self, "_sheet", None), "sheet", None) is not None and cell[1] == self._sheet.sheet.name:
            audit.unknown.append("说明栏只指向本表，未核到随附的附页")
            return
        if page and item is self.audit_file and (not isinstance(doc := self.transcription(), WarrantDocument) or int(next(n for n in page.groups() if n)) not in doc.annex):
            audit.unknown.append("所引页未被识别为随附附页，不能用保证书自身说明替代")
            return
        try:
            actual, locator, location = self.annex_location(path, cell, page)
        except (OSError, ValueError, KeyError) as exc:
            audit.unknown.append(f"未能读取说明所引附页（{type(exc).__name__}）")
            return
        if actual is None:
            audit.failed.append("说明栏所指" + location + "不存在")
            return
        if actual is _IMAGE_PAGE:
            audit.unknown.append(f"所引{location}含图像，未核实具体数据")
            return
        fact = next((line.strip() for line in actual.splitlines() if submission_detail(line)), None)
        if fact:
            self.witness(locator, fact, version_of(item))
        elif not actual.strip() or compact(actual) in PLACEHOLDERS:
            self.witness(locator, actual or "空白", version_of(item))
            audit.failed.append(f"说明栏所指{location}为空或只有占位词，没有具体数据")
        else:
            audit.unknown.append(f"说明栏所指{location}未能确认本次提交的具体数据")

    def annex_location(self, path: Path, cell, page):
        """Read only the cited cell/page. Absence in a valid original is distinct from unreadable bytes."""
        if cell:
            from openpyxl.utils import column_index_from_string

            sheet, column, row_s = cell.groups()
            row, col = int(row_s), column_index_from_string(column)
            address = column.upper() + row_s
            locator = {"kind": "xlsx_cell", "sheet": sheet, "cell": address}
            location = f"“{sheet}”!{address}"
            if row > 1048576 or col > 16384:
                return None, locator, location
            if path.suffix.lower() == ".xls":
                import xlrd

                try:
                    book = xlrd.open_workbook(str(path), on_demand=True)
                except xlrd.XLRDError as exc:
                    raise ValueError("invalid workbook") from exc
                with book:
                    if sheet not in book.sheet_names():
                        return None, locator, location
                    ws = book.sheet_by_name(sheet)
                    actual = str(ws.cell_value(row - 1, col - 1)) if row <= ws.nrows and col <= ws.ncols else ""
            else:
                from zipfile import BadZipFile

                from openpyxl import load_workbook

                try:
                    book = load_workbook(path, read_only=True, data_only=False)
                except BadZipFile as exc:
                    raise ValueError("invalid workbook") from exc
                try:
                    if sheet not in book.sheetnames:
                        return None, locator, location
                    value = book[sheet][address].value
                    actual = str(value) if value is not None else ""
                finally:
                    book.close()
            return actual, locator, location
        import fitz

        number = int(next(n for n in page.groups() if n))
        locator, location = {"kind": "pdf_page", "page": number}, f"第{number}页"
        try:
            with fitz.open(path) as doc:
                if number > len(doc):
                    return None, locator, location
                pdf_page = doc[number - 1]
                if not pdf_page.get_text().strip() or pdf_page.get_images():
                    return _IMAGE_PAGE, locator, location
                return pdf_page.get_text(), locator, location
        except fitz.FileDataError as exc:
            raise ValueError("invalid PDF") from exc

    @rule("PSW基础字段两个日期法规唯一勾选净重与说明栏")
    def rule_1(self, ctx: RuleContext):
        reading = _Reading(self)
        exempt = self.first_submission()
        for name, label in IDENTITY.items():
            if name == "additional_engineering_changes" and exempt:
                # 全新开发首次提交且确无附加设变: N/A, /, - in 其他工程更改 is no missing item.
                reading.field(name, label)
                continue
            field = reading.field(name, label, empty=_NO_VALUE)
            if name == "engineering_change_level" and compact(field) in {compact("待定"), "tbd"}:
                reading.unknown.append("工程更改级别只写待定，是否构成有效值尚待澄清")
        reading.one_of(*SAFETY)
        weight = reading.field(*WEIGHT)
        if weight is not None:
            text = unicodedata.normalize("NFKC", weight)
            if not re.search(r"\d", text):
                reading.failed.append(f"零件净重“{weight}”没有数值")
            elif "kg" not in text.casefold():
                reading.failed.append(f"零件净重“{weight}”没有单位kg")
        for name, label in (ORDER, TOOLING):
            if (self.transcription().get(name) or {}).get("present") is True:
                reading.field(name, label)
        if (self.transcription().get(EXPLANATION[0]) or {}).get("present") is not False:
            explanation = reading.field(*EXPLANATION)
            if explanation is not None:
                self.check_explanation(reading, explanation)
        exemption = "；首次提交，其他工程更改按豁免处理" if exempt else ""
        return reading.decided(f"零件身份、工程更改级别及两个日期、零件净重、说明栏均已填写，安全及政府条例恰好勾选一项{exemption}。")
