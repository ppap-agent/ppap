"""Located PSW facts shared by the Li Auto and NIO workbooks and Word forms."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from documents.excel.visual import has_region_graphics, renderable_xlsx
from documents.original import Original
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.worksheet import Worksheet

from audit.clauses import UnreadableOriginal
from audit.contracts import AuditInput, EvidenceSource
from audit.engine.checkers.excel_field_evidence import _SIGNATURE_LABELS, _SIGNATURE_STOPS, _STAMP_LABELS, _STAMP_STOPS, _field_region, observe_excel_region
from audit.engine.checkers.psw_docx_evidence import _no_opaque_docx_graphics, read_psw_word_images
from audit.engine.checkers.psw_visual_evidence import PSW_RULE_FIELDS, SIGNATURE_IMAGE_DESCRIPTION, PswPolicy
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.kinds import PpapDocumentType
from audit.models import ExcelCell, ExcelRange, FileSpan, coerce_locator
from audit.proofs import DecimalPlaces, DelimitedPair, DetailRows, EachCriterion, EachRow, FormFields, NonEmptyExpect, ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    DetailTableLayout,
    DocxTableContract,
    PrintedForm,
    WarrantLayout,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import FieldBindSpec, WorksheetFacts
from audit.tools.read import evidence_source
from audit.tools.visual import OpticalReads

Fact = Read[Any] | Unread
Facts = dict[str, Fact]

_MARKS = re.compile(r"([☑☒✓✔√■□☐])([^☑☒✓✔√■□☐]*)")
_OTHER = re.compile(r"其他\s*[-—:：]?\s*请在下方说明|other\s*[-—:]?\s*(?:please\s+)?specify\s*below", re.I)
_REASON_STOPS = ("提交结果", "submission results", "供方声明", "declaration", "认可情况", "warrant disposition", *_SIGNATURE_LABELS)
_DISPOSITION = {
    "approved_checked": ("批准", "approved"),
    "conditional_checked": ("条件批准", "conditional"),
    "rejected_checked": ("拒绝", "rejected"),
}
_RESULTS = {
    "dimensional_checked": ("尺寸测量", "dimensionalmeasurement"),
    "appearance_checked": ("外观标准", "appearancecriteria"),
    "material_functional_checked": ("材料和功能试验", "材料及功能试验", "materialandfunctionaltests", "materialfunctionaltests"),
    "statistical_checked": ("统计过程数据", "statisticalprocesspackage", "statisticalprocessdata"),
}


def _span(sheet: Worksheet, row: int, col: int) -> tuple[int, int, int, int]:
    for area in sheet.merged_cells.ranges:
        if area.min_row <= row <= area.max_row and area.min_col <= col <= area.max_col:
            return area.min_row, area.min_col, area.max_row, area.max_col
    return row, col, row, col


@dataclass
class Form:
    doc: Original
    audit: AuditInput
    carrier: CarrierWorkbook
    sheet: Worksheet
    optical: OpticalReads
    rendered_observation: bool = False

    def value(self, row: int, col: int, sheet: Worksheet | None = None) -> Fact:
        ws = sheet or self.sheet
        top, left, _, _ = _span(ws, row, col)
        cell = ws.cell(top, left)
        source = EvidenceSource(
            file_version_id=self.doc.file_version_id, kind="structure", locator=ExcelCell(sheet=ws.title, cell=cell.coordinate), excerpt=str(cell.value if cell.value is not None else "")[:500]
        )
        if cell.data_type == "e" or cell.value is None and self.carrier.uncomputed(ws, top, left):
            return Unread("字段的计算结果尚不能读取", source)
        fact = self.carrier.translate_fact(Read(cell.value if cell.value is not None else "", source))
        assert isinstance(fact, (Read, Unread))
        return fact

    def region(self, sheet: Worksheet, region: str) -> EvidenceSource:
        left, top, right, bottom = range_boundaries(region)
        locator = ExcelRange(sheet=sheet.title, start=f"{get_column_letter(left)}{top}", end=f"{get_column_letter(right)}{bottom}")
        return self.carrier.translate_source(EvidenceSource(file_version_id=self.doc.file_version_id, kind="structure", locator=locator))

    def controls(self, *, include_characters: bool = True) -> list[tuple[int, int, bool]]:
        if self.carrier.docx_map is not None:
            return self.carrier.docx_map.checkbox_controls(self.sheet, include_characters=include_characters)
        path = str(self.doc.path) if self.carrier.source_format in {"xlsx", "xlsm"} else None
        return DefaultExcelOps().get_checkbox_controls(self.sheet, source_path=path)

    def control_state(self, row: int, col: int, checked: bool) -> Fact:
        if self.carrier.source_format in {"xlsx", "xlsm"}:
            # The checkbox owns its state. The cell behind it can be empty or obscured.
            locator = ExcelCell(sheet=self.sheet.title, cell=f"{get_column_letter(col)}{row}")
            return Read(checked, EvidenceSource(file_version_id=self.doc.file_version_id, kind="visual", locator=locator, excerpt="复选框已勾选" if checked else "复选框未勾选"))
        return _as(self.value(row, col), checked)


def _as(fact: Fact, value: object) -> Fact:
    return Read(value, fact.source) if isinstance(fact, Read) else fact


def _located(values: Mapping[str, object], witnesses: Sequence[tuple[str, Read[Any]]]) -> Facts:
    by_field: dict[str, list[Read[Any]]] = defaultdict(list)
    for field, observation in witnesses:
        by_field[field].append(observation)
    facts: Facts = {}
    for field, value in values.items():
        observed = by_field[field]
        known = next((item for item in reversed(observed) if item.raw is not None and item.raw == value), None)
        if known is not None:
            facts[field] = known
        else:
            sites = {(item.source.file_version_id, item.source.locator) for item in observed}
            site = observed[0].source if len(sites) == 1 and all(item.raw is None for item in observed) else None
            facts[field] = Unread("原件位置未证实该字段的读取值" if site else "该字段尚无可核对的原件见证", site)
    return facts


def _observe_region(form: Form, sheet: Worksheet, region: str | None, fields: dict[str, str], labels: tuple[str, ...]) -> Facts:
    witnesses: list[tuple[str, Read[Any]]] = []

    def witness(locator: dict[str, Any], excerpt: str, *, visual: bool = False) -> None:
        if visual:
            form.rendered_observation = True
        if locator.get("coverage") == "conflicting":
            return
        source = evidence_source(form.doc.file_version_id, locator, excerpt if visual else "", visual=visual)
        witnesses.append((str(locator.get("fact") or ""), Read(locator.get("observed_value"), source)))

    located: Facts = {}
    if form.optical.supplied is None:
        values = observe_excel_region(form.audit, sheet, region, fields, labels, cache=cast(dict[Any, Any], form.doc.read_cache), witness=witness, whole_field=True)
        located = _located(values, witnesses)
    expected = coerce_locator({"kind": "xlsx_field", "sheet": sheet.title, "cell_range": region})
    return {field: form.optical.bind(field, lambda loc: loc == expected, located.get(field)) for field in fields}


def _typed_signature(form: Form, region: str) -> Fact:
    for line in form.sheet[region]:
        for cell in line:
            raw = re.sub(r"[\s:：()（）]", "", str(cell.value or "")).casefold()
            for label in _SIGNATURE_LABELS:
                raw = raw.removeprefix(re.sub(r"[\s:：()（）]", "", label).casefold())
            if raw and raw not in {"/", "na", "n/a", "none", "nan"} and not re.fullmatch(r"[_\-—.]+", raw):
                return _as(form.value(cell.row, cell.column), True)
    return Read(False, form.region(form.sheet, region))


def stamp_and_signature(form: Form, rule_no: int, typed_signature: bool) -> Facts:
    if form.carrier.docx_map is not None:
        dmap = form.carrier.docx_map
        word_facts: Facts = {}
        no_graphics = not dmap.images and not any(item.kind in {"embedded_image", "drawing"} for item in dmap.document.visual_evidence) and _no_opaque_docx_graphics(str(form.doc.path))
        if no_graphics:
            source = EvidenceSource(file_version_id=form.doc.file_version_id, kind="structure", locator=FileSpan())
            word_facts.update((field, Read(False, source)) for field in ("psw_stamp_present", "psw_stamp_ends_with_company", "authorization_company_stamp_present"))
        elif dmap.images:
            if form.optical.supplied is None:
                cache = cast(dict[Any, Any], form.doc.read_cache)
                key = ("psw-word-observations", typed_signature)
                if key not in cache:
                    cache[key] = read_psw_word_images(dmap, form.doc.file_version_id, signature_image_only=not typed_signature)
                values, witnesses = cache[key]
                word_facts = _located(values, witnesses)
            images = {dmap.source_locator(item.evidence.source.part, item.evidence.source.path) for item in dmap.images}
            word_facts = {field: form.optical.bind(field, images.__contains__, word_facts.get(field)) for field in PSW_RULE_FIELDS[rule_no]}
        if rule_no == 5:
            region = _field_region(form.sheet, _SIGNATURE_LABELS, _SIGNATURE_STOPS)
            if region and typed_signature:
                try:
                    value = _typed_signature(form, region)
                except UnreadableOriginal:
                    value = Unread("签字单元格未能在 Word 原件中核实")
                if no_graphics or isinstance(value, Read) and value.raw is True:
                    word_facts["authorized_signature_present"] = value
            elif region and no_graphics:
                word_facts["authorized_signature_present"] = Read(False, form.region(form.sheet, region))
        return word_facts

    normalized = renderable_xlsx(form.doc.content)
    if not normalized.startswith(b"PK"):
        return {}

    def read(sheet: Worksheet, labels: tuple[str, ...], stops: tuple[str, ...], fields: Collection[str], *, signature: bool = False) -> Facts:
        descriptions = {field: PSW_RULE_FIELDS[rule_no][field] for field in fields}
        if signature and not typed_signature:
            descriptions["authorized_signature_present"] = SIGNATURE_IMAGE_DESCRIPTION
        region = _field_region(sheet, labels, stops, block=not signature)
        if has_region_graphics(normalized, sheet_name=sheet.title, cell_range=region):
            return _observe_region(form, sheet, region, descriptions, labels if region is not None else (*labels, *_SIGNATURE_LABELS))
        if region is None and signature:
            return {}
        region = region or sheet.dimensions
        if signature and typed_signature:
            return {"authorized_signature_present": _typed_signature(form, region)}
        source = form.region(sheet, region)
        return {field: Read(False, source) for field in fields}

    facts: Facts = {}
    if rule_no == 5:
        facts.update(read(form.sheet, _SIGNATURE_LABELS, _SIGNATURE_STOPS, ("authorized_signature_present",), signature=True))
    required = tuple(field for field in PSW_RULE_FIELDS[rule_no] if field in {"psw_stamp_present", "psw_stamp_ends_with_company"})
    facts.update(read(form.sheet, _STAMP_LABELS, _STAMP_STOPS, required))
    if rule_no == 3:
        assert form.carrier.workbook is not None
        declarations = [sheet for sheet in form.carrier.workbook.worksheets if sheet.sheet_state == "visible" and "部门章授权声明" in compact(sheet.title)]
        if len(declarations) == 1:
            declaration = declarations[0]
            facts["authorization_table_present"] = Read(True, form.region(declaration, declaration.dimensions))
            facts.update(read(declaration, _STAMP_LABELS, (), ("authorization_company_stamp_present",)))
        elif not declarations:
            facts["authorization_table_present"] = Read(False, form.carrier.file_scope())
    return facts


def _checked_reason(form: Form, row: int, col: int, left: int, right: int) -> Fact | None:
    # Some checkboxes start in the margin and extend into the option's column.
    if col < left:
        table: dict[str, Any] = next((t for t in form.doc.snapshot.get("tables", ()) if t["id"] == form.sheet.title), {})
        if not any(box[:2] == [row, col] and box[3] >= left for obj in table.get("visual_evidence", ()) if (box := obj.get("range"))):
            return None
    control = form.control_state(row, col, True)
    for label_col in range(max(left, col), min(right, col + 3) + 1):
        if not form.sheet.cell(row, label_col).value:
            continue
        label = form.value(row, label_col)
        if isinstance(label, Read) and isinstance(control, Read):
            return Read(True, control.source, label.source)
    return control if col >= left else None


def submission_reason(form: Form) -> Facts:
    labels = ("提交原因", "reason for submission")
    region = _field_region(form.sheet, labels, _REASON_STOPS, block=True)
    if not region:
        return {}
    left, top, right, bottom = range_boundaries(region)
    area = form.region(form.sheet, region)
    facts: Facts = {field: Read(False, area) for field in PSW_RULE_FIELDS[7]}
    for r, c, checked in form.controls():
        if checked and top <= r <= bottom and c <= right:
            selected = _checked_reason(form, r, c, left, right)
            if selected is not None:
                facts["submission_any_checked"] = selected
    for line in form.sheet[region]:
        for cell in line:
            raw = str(cell.value or "")
            if cell.data_type == "e":
                facts["submission_other_present"] = Unread("其他说明的内容无法读取", area)
            if re.search(r"[☑☒✓✔√]", raw):
                facts["submission_any_checked"] = _as(form.value(cell.row, cell.column), True)
            label = _OTHER.search(raw)
            if label:
                _, _, end_row, _ = _span(form.sheet, cell.row, cell.column)
                candidates = [(cell.row, raw[label.end() :]), (end_row + 1, None)]
                for row, inline in candidates:
                    if row <= bottom:
                        fact = form.value(row, cell.column)
                        if isinstance(fact, Unread):
                            facts["submission_other_present"] = fact
                        elif _OTHER.sub("", str(fact.raw if inline is None else inline)).strip(" \r\n:-：—_/□☐"):
                            facts["submission_other_present"] = Read(True, fact.source)
                            break
    if form.carrier.source_format in {"xlsx", "xls", "xlsm"} and not any(isinstance(f, Read) and f.raw is True for f in facts.values()):
        normalized = renderable_xlsx(form.doc.content)
        if normalized.startswith(b"PK") and has_region_graphics(normalized, sheet_name=form.sheet.title, cell_range=region):
            facts.update(_observe_region(form, form.sheet, region, PSW_RULE_FIELDS[7], labels))
    return facts


def _option_cells(form: Form, rows: range, aliases: Mapping[str, tuple[str, ...]], *, overall: bool = False, filled_square: bool = False) -> Facts:
    """Each printed option owns its mark or its uniquely nearest form control."""
    sheet = form.sheet
    labels: dict[str, list[tuple[int, int]]] = defaultdict(list)
    states: dict[str, list[Fact]] = defaultdict(list)
    floating: list[tuple[int, int, bool]] = []
    # Read each printed character with the option it labels. A native form
    # control has its own boolean value and can sit beside the printed label.
    controls = form.controls(include_characters=False)
    controls_at = {(row, col) for row, col, _ in controls}
    inline_groups: set[tuple[int, int]] = set()
    bare_labels: set[str] = set()
    solid_squares: set[str] = set()

    def field_keys(text: str) -> list[str]:
        keys = [key for key, options in aliases.items() if any(token in text for token in options)]
        if "conditional_checked" in keys and "approved_checked" in keys:
            keys.remove("approved_checked")
        return keys

    yes_areas: list[tuple[int, int]] = []
    for line in sheet.iter_rows(min_row=rows.start, max_row=rows.stop - 1, max_col=min(sheet.max_column, 60)):
        for cell in line:
            if cell.value is None:
                continue
            row, col = cell.row, cell.column
            text = compact(cell.value)
            if overall and ("这些结果均满足" in text or "theseresult" in text and "meetall" in text):
                yes_areas.append((row, col))
            marks = _MARKS.findall(str(cell.value))
            if len(marks) > 1:
                attached = [(mark, field_keys(compact(option))) for mark, option in marks]
                seen = [key for _, keys in attached for key in keys]
                if all(len(keys) == 1 for _, keys in attached) and len(set(seen)) == len(attached):
                    values = [mark not in "□☐" for mark, _ in attached]
                    native = [value for r, c, value in controls if (r, c) == (row, col)]
                    for key in seen:
                        labels[key].append((row, col))
                    if not native or sorted(values) == sorted(native):
                        for key, is_checked, (mark, _) in zip(seen, values, attached, strict=True):
                            if mark == "■" and not filled_square and not native:
                                solid_squares.add(key)
                            else:
                                states[key].append(_as(form.value(row, col), is_checked))
                    inline_groups.add((row, col))
                    continue
            keys = field_keys(text)
            if overall and re.sub(r"^[☑☒✓✔√■□☐]+", "", text) in {"是", "yes", "是yes", "否", "no", "否no"}:
                if any(r <= row <= r + 1 and c <= col <= c + 15 for r, c in yes_areas):
                    keys = ["requirements_yes_checked" if "是" in text or "yes" in text else "requirements_no_checked"]
            if len(keys) == 1:
                key = keys[0]
                labels[key].append((row, col))
                if text in aliases.get(key, ()):
                    bare_labels.add(key)
                if len(marks) == 1 and (row, col) not in controls_at:
                    if marks[0][0] == "■" and not filled_square:
                        solid_squares.add(key)
                    else:
                        states[key].append(_as(form.value(row, col), marks[0][0] not in "□☐"))
            elif not keys and (row, col) not in controls_at and (text != "■" or filled_square) and re.fullmatch("[☑☒✓✔√■□☐]", text):
                floating.append((row, col, text not in "□☐"))
    for row, col, checked in (*controls, *floating):
        if row not in rows or (row, col) in inline_groups:
            continue
        nearby = []
        for key, positions in labels.items():
            for label_row, label_col in positions:
                top, left, bottom, right = _span(sheet, label_row, label_col)
                dr, dc = max(0, top - row, row - bottom), max(0, left - col, col - right)
                if dr <= 1 and dc <= 3:
                    nearby.append((10 * dr + dc, key))
        if nearby:
            closest = min(distance for distance, _ in nearby)
            owners = {key for distance, key in nearby if distance == closest}
            if len(owners) == 1:
                key = next(iter(owners))
                value = form.control_state(row, col, checked) if (row, col) in controls_at else _as(form.value(row, col), checked)
                if isinstance(value, Read) and len(labels[key]) == 1:
                    label = form.value(*labels[key][0])
                    if isinstance(label, Read):
                        states[key].append(Read(checked, value.source, label.source))
                    else:
                        states[key].append(label)
                else:
                    states[key].append(value)
    # Text alone establishes an unchecked option only when the Word document
    # has no drawings or form controls that could carry its selection.
    plain_word = (
        bool(bare_labels or solid_squares) and form.carrier.docx_map is not None and not floating and not any(r in rows for r, _, _ in controls) and _no_opaque_docx_graphics(str(form.doc.path))
    )
    facts: Facts = {}
    for key, positions in labels.items():
        observed = states[key]
        if len(positions) == 1 and observed and all(isinstance(value, Read) and value.raw == getattr(observed[0], "raw", None) for value in observed):
            facts[key] = observed[0]
        elif plain_word and len(positions) == 1 and (key in bare_labels or key in solid_squares) and not observed:
            cell = form.value(*positions[0])
            facts[key] = Read(False, cell.source, EvidenceSource(file_version_id=form.doc.file_version_id, kind="structure", locator=FileSpan())) if isinstance(cell, Read) else cell
        elif len(positions) == 1 and key in solid_squares and not observed and form.carrier.source_format in {"xlsx", "xls", "xlsm"}:
            row, col = positions[0]
            cell = form.value(row, col)
            top, left, bottom, right = _span(sheet, row, col)
            region = f"{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}"
            content = renderable_xlsx(form.doc.content)
            if content.startswith(b"PK") and not has_region_graphics(content, sheet_name=sheet.title, cell_range=region):
                facts[key] = _as(cell, False)
            else:
                facts[key] = Unread("实心方块处的图形或控件未能辨认", cell.source)
        else:
            facts[key] = Unread("选项与原件勾选状态尚不能唯一对应", form.value(*positions[0]).source)
    return facts


def approval_details(form: Form, rule_no: int, *, comment_below: bool, filled_disposition: bool) -> Facts:
    sheet = form.sheet
    cells = [cell for line in sheet.iter_rows(max_row=min(sheet.max_row, 120), max_col=min(sheet.max_column, 45)) for cell in line if cell.value is not None]
    disposition = next((cell for cell in cells if "认可情况" in compact(cell.value) or "warrantdisposition" in compact(cell.value)), None)
    if disposition is None:
        return {"disposition_visible": Read(False, form.region(sheet, sheet.dimensions))}
    facts: Facts = {"disposition_visible": _as(form.value(disposition.row, disposition.column), True)}
    facts.update(_option_cells(form, range(max(1, disposition.row - 2), min(sheet.max_row, disposition.row + 3) + 1), _DISPOSITION, filled_square=filled_disposition))
    if rule_no == 8:
        facts.update(_option_cells(form, range(1, min(sheet.max_row, 200) + 1), _RESULTS, overall=True))
    else:
        key = "approval_date" if rule_no == 9 else "comments_present"
        if rule_no == 9:
            labels = [
                cell
                for cell in cells
                if disposition.row <= cell.row <= disposition.row + 8 and cell.column > disposition.column and compact(cell.value) in {"日期", "date", "日期date", "批准日期", "approvaldate"}
            ]
        else:
            labels = [cell for cell in cells if compact(cell.value) in {"补充评论", "comments", "补充评论comments"}]
        if len(labels) == 1:
            anchor = labels[0]
            _, _, bottom, last = _span(sheet, anchor.row, anchor.column)
            value = form.value(anchor.row, last + 1)
            if rule_no == 10 and comment_below and isinstance(value, Read) and not str(value.raw).strip() and bottom < sheet.max_row:
                value = form.value(bottom + 1, anchor.column)
            label = form.value(anchor.row, anchor.column)
            if isinstance(value, Unread):
                facts[key] = value
            elif isinstance(label, Unread):
                facts[key] = label
            else:
                facts[key] = Read(value.raw if rule_no == 9 else bool(str(value.raw).strip()), value.source, label.source)
        elif not labels and rule_no == 10:
            facts[key] = Read(False, form.region(sheet, sheet.dimensions))
    return facts


_DELIVERY = "生产件批准交付物文件清单"
DELIVERY = DetailTableLayout(
    PpapDocumentType.PSW,
    _DELIVERY,
    (_DELIVERY,),
    (("项目", ("项目", "项目item", "item")), ("附件", ("附件", "附件attachment", "attachment"))),
    exact=True,
    docx=DocxTableContract(title=_DELIVERY, anchors=(_DELIVERY, "项目", "附件")),
)


def delivery_attachments(customer: str) -> DetailRows:
    return DetailRows(
        EachRow(customer, "项目", ("附件",), NonEmptyExpect()),
        ("",),
        ("备注", "remarks", "备注remarks", "备注/remarks"),
        stop_in="key_label",
        nonempty="workbook",
        exempt_key="零件认证相关",
    )


WEIGHT_ALIASES = ("重量(kg):", "重量(kg)", "weight (kg）", "weight (kg)", "weight(kg)", "重量")
WARRANT = WarrantLayout(("PSW", "零件提交保证书", "Part Submission Warrant"), ("指南", "清单"), WEIGHT_ALIASES, PrintedForm(("零件提交保证书",), ("重量填写为", "供应商名称填写为", "日期必须手签")))


LI_PSW = PswPolicy(customer="理想", typed_signature=True, date="written_ymd", comment_below=False, filled_disposition=False)
NIO_PSW = PswPolicy(customer="蔚来", typed_signature=False, date="required_date", comment_below=True, filled_disposition=True)


def warrant_precision(customer: str) -> EachCriterion:
    return EachCriterion(customer, ("重量",), DecimalPlaces(4, "printed_number"))


_PSW_FIELDS: dict[str, tuple[str, ...]] = {
    "零件名称": ("零件名称", "product"),
    "理想汽车零件号": ("理想汽车零件号", "li part number"),
    "供方料号": ("供方料号", "vendor part number", "vendor par"),
    "图纸号": ("图纸号", "drawing number", "shown on drawing number"),
    "模具穴号": ("模具穴号", "tool cavity", "tool cavity #"),
    "工程更改版本": ("工程更改版本", "工程更改", "改版", "change revision", "engineering change revision"),
    "版本日期": ("版本日期", "ec dated"),
    "重量(kg)": WEIGHT_ALIASES,
    "街道地址": ("街道地址", "street address"),
    "城市": ("城市", "city"),
    "省": ("省", "province"),
    "国家": ("国家", "country"),
    "顾客名称": ("顾客名称", "customer name", "customer name/customer"),
    "设计开发": ("设计开发", "dre"),
    "采购工程": ("采购工程", "pur"),
    "PTC": ("ptc", "tpm"),
}
_PSW_BELOW = frozenset({"顾客名称", "设计开发", "采购工程", "PTC"})

_SUPPLIER_HEADERS = {"organizationnamevendorcode", "organizationnameandvendorcode"}


def _label(value: object) -> str:
    return re.sub(r"[\s:：()（）/_.&-]", "", str(value)).lower()


def _supplier_header(grid: WorksheetFacts) -> tuple[int, int, int, int] | None:
    """Bounds of the supplier caption, including a split name / code pair."""
    for row in range(1, grid.max_row + 1):
        name = None
        for col in range(1, grid.max_col + 1):
            text = _label(grid.text(row, col))
            if text in _SUPPLIER_HEADERS or ("供应商名称" in text and "供应商代码" in text):
                return grid.bounds(row, col)
            if text == "供应商名称":
                name = grid.bounds(row, col)
            if name and text == "供应商代码":
                _, _, bottom, right = grid.bounds(row, col)
                return name[0], name[1], max(name[2], bottom), right
    return None


_SUPPLIER_FIELD = "供应商名称/供应商代码"


def supplier_value(carrier: CarrierWorkbook, sheet: Worksheet) -> RawFact[Any]:
    """First written cell in the supplier block, or the located facts from the search."""
    grid = WorksheetFacts(sheet, carrier.file_version_id, carrier.uncomputed)
    label = _supplier_header(grid)
    if label is None:
        header = grid.region(1, 1, grid.max_row, grid.max_col)
        return MissingSlot(ReadScope(total=1, checked=1, searched_sources=(carrier.translate_source(header),)))
    top, col, bottom, right = label
    first = bottom + 1
    # In a split caption the English line can start between the name and code labels.
    if first <= grid.max_row:
        caption = next((k for k in range(col, right + 1) if grid.is_filled(first, k)), None)
        if caption is not None and _label(grid.text(first, caption)) in _SUPPLIER_HEADERS:
            first = grid.bounds(first, caption)[2] + 1
    blanks: list[Read[Any]] = []
    boundaries = [carrier.translate_source(grid.region(top, col, bottom, right))]
    stops = {_label(alias) for aliases in _PSW_FIELDS.values() for alias in aliases} | {"材料报告", "materialsreporting"}
    for row in range(first, grid.max_row + 1):
        if grid.anchor(row, col)[0] < row:
            continue
        fact = carrier.translate_fact(grid.read(row, col))
        if isinstance(fact, Unread):
            return fact
        assert isinstance(fact, Read)
        if fact.source.locator.kind == "file_version":
            return Unread("供应商栏的值格未能定位到原件", fact.source)
        text = _label(fact.raw)
        if text in stops:
            boundaries.append(fact.source)
            break
        if fact.raw is not None and (not isinstance(fact.raw, str) or fact.raw.strip()):
            return fact
        blanks.append(fact)
    if len(blanks) == 1:
        return blanks[0]
    searched = tuple(fact.source for fact in blanks) or tuple(boundaries)
    return MissingSlot(ReadScope(total=len(searched), checked=len(searched), searched_sources=searched))


def supplier_format(customer: str) -> FormFields:
    return FormFields(customer, {_SUPPLIER_FIELD: DelimitedPair("/", "总公司名称", "代码")})


_WARRANT_LABELS = tuple(dict.fromkeys((*_PSW_FIELDS, _SUPPLIER_FIELD, *(alias for aliases in _PSW_FIELDS.values() for alias in aliases))))


def required_warrant(customer: str) -> FormFields:
    required = NonEmptyExpect(blank_tokens=(*_WARRANT_LABELS, "none", "nan"))
    return FormFields(customer, dict.fromkeys((*_PSW_FIELDS, _SUPPLIER_FIELD), required))


def warrant_fields(carrier: CarrierWorkbook, sheet: Worksheet, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    facts: dict[str, RawFact[Any]] = {}
    specs = {
        role: FieldBindSpec(
            _PSW_FIELDS[role],
            directions=("inline", "right", "below") if role in _PSW_BELOW else ("inline", "right"),
            max_offset=2 if role in _PSW_BELOW else 12,
            stop_labels=(*_WARRANT_LABELS, "经授权的供方代表签字"),
        )
        for role in roles
        if role != _SUPPLIER_FIELD
    }
    if specs:
        facts, _ = carrier.bind_fields(sheet, specs, max_rows=sheet.max_row, max_cols=sheet.max_column)
    if _SUPPLIER_FIELD in roles:
        facts[_SUPPLIER_FIELD] = supplier_value(carrier, sheet)
    return facts
