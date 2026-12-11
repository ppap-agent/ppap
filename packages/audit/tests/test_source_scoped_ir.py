"""The original addresses, role-bound operands and per-source coverage must survive the real checker boundary."""

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_lib.uaes.capability import DRAWING, combine
from audit.checker_lib.uaes.resources import PER_PAGE
from audit.checker_lib.uaes.resources.capability import DRAWING_SECTION, DRAWING_TABLE
from audit.checker_lib.uaes.table_read import TableRead, read_tables
from audit.checkers.uaes.U05.checker import clause_4
from audit.clauses import Clause
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.engine.rule_engine import Table
from audit.proofs import SupplyDefect, UnreadGap
from audit.tools.table_layout import strict_section
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook


@pytest.fixture(autouse=True)
def frozen_proofs(monkeypatch):
    """Every proof a clause here returns passes the host's checks against the frozen rule text, whatever the test asserts."""
    produce = Clause._proof_result

    def verified(self, proof, *, doc, **kwargs):
        item = produce(self, proof, doc=doc, **kwargs)
        text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U05")["rules"] if rule["id"] == self.identifier)
        versions = {doc.file_version_id, *(source.file_version_id for source in item.proof.cited_sources())}
        versions.update(version for point in item.proof.proof_points() if isinstance(point, SupplyDefect) for version in point.checked_versions)
        checked = ProofChecker.verify_clause_proof(item.proof, target_version=doc.file_version_id, allowed_versions=versions, rule_text=text)
        assert checked.ok, (self.identifier, checked.errors)
        assert item.status == item.proof.status
        return item

    monkeypatch.setattr(Clause, "_proof_result", verified)


def original(tmp_path, version, title, rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    path = tmp_path / (version + ".xlsx")
    workbook.save(path)
    workbook.close()
    return Original(version, path)


def submitted(**kinds):
    groups = {kind: [AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path)) for doc in docs] for kind, docs in kinds.items()}
    return GroupContextInput(by_doc_type=groups, by_audit_id={item.audit_id: item for items in groups.values() for item in items})


def test_declared_header_unit_belongs_to_its_own_operand(tmp_path):
    doc = original(tmp_path, "new-layout", "图纸全部特殊特性", [["备注", "用 cm 填写"], [], ["名义值（µm）", "特性名称", "下公差"], [0, "质量", -5]])
    read = read_tables(TableRead, combine(DRAWING), (PER_PAGE,))
    with read(doc, submitted(图纸=[doc])) as (reader, _finish):
        sheet = Table(reader.scope).sheet(DRAWING_TABLE)
        assert strict_section(sheet, DRAWING_SECTION, "图纸:name", "图纸:nom") is None
        section, columns = strict_section(sheet, DRAWING_SECTION, "图纸:name", "图纸:nom", "图纸:low", unit_roles=("图纸:nom", "图纸:low"))
        row = next(iter(section.rows_from(columns)))
        nominal, lower, absent = [reader.field(row, f"图纸:{name}") for name in ("nom", "low", "up")]
        assert (nominal.state, nominal.value, nominal.unit) == ("known", 0, "µm")
        assert (lower.state, lower.value, lower.unit) == ("known", -5, None)
        assert (absent.state, absent.header, absent.source) == ("missing", None, None)
        assert [(location.locator.cell, location.excerpt) for location in (nominal.header, nominal.source)] == [("A3", "名义值（µm）"), ("A4", "0")]
        assert all(location.file_version_id == "new-layout" for location in (nominal.header, nominal.source, lower.header, lower.source))


@pytest.mark.parametrize(("raw", "state"), [(None, "blank"), ("#REF!", "unresolved"), ("=2+3", "unresolved"), (False, "known")])
def test_cited_unread_or_empty_is_not_missing(tmp_path, raw, state):
    doc = original(tmp_path, "reading", "图纸全部特殊特性", [["特性名称", "名义值(mm)"], ["检测项目", raw]])
    with read_tables(TableRead, combine(DRAWING), (PER_PAGE,))(doc, submitted(图纸=[doc])) as (reader, _finish):
        section, columns = strict_section(Table(reader.scope).sheet(DRAWING_TABLE), DRAWING_SECTION, "图纸:name", "图纸:nom", unit_roles=("图纸:nom",))
        row = next(iter(section.rows_from(columns)))
        observed = reader.field(row, "图纸:nom")
        assert observed.state == state
        assert observed.source.locator.cell == "B2"
        if isinstance(raw, bool):
            assert observed.source.excerpt == "False"


def test_changed_unit_on_repeated_header_is_not_silently_inherited(tmp_path):
    doc = original(tmp_path, "repeat", "图纸全部特殊特性", [["特性名称", "名义值(mm)"], ["第一项", 1], ["特性名称", "名义值(µm)"], ["第二项", 2]])
    with read_tables(TableRead, combine(DRAWING), (PER_PAGE,))(doc, submitted(图纸=[doc])) as (reader, _finish):
        section, columns = strict_section(Table(reader.scope).sheet(DRAWING_TABLE), DRAWING_SECTION, "图纸:name", "图纸:nom", unit_roles=("图纸:nom",))
        facts = [reader.field(row, "图纸:nom") for row in section.rows_from(columns)]
        assert [(fact.value, fact.unit, fact.header.locator.cell) for fact in facts] == [(1, "mm", "B1"), (2, "µm", "B3")]


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize(("operation", "expected"), [("自动装箱", "UNABLE"), ("出货检验", "NG")])
def test_partial_related_pdf_cannot_prove_no_inspections_nor_erase_a_witness(tmp_path, monkeypatch, swapped, operation, expected):
    target = original(tmp_path, "measurement", "说明", [["研究资料"]])
    headings = [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"]]
    prepared = original(tmp_path, "partial", "控制计划", [*headings, ["自动装箱", "机械"]])
    other = original(tmp_path, "whole", "控制计划", [*headings, [operation, "人工"]])
    pdf = Original("plan-pdf", tmp_path / "二页.pdf")
    with fitz.open() as document:
        for caption in ("自动装箱", "出货检验 人工"):
            document.new_page().insert_text((30, 40), caption, fontname="china-s")
        document.save(pdf.path)

    def convert(file, **_):
        assert file.location == str(pdf.path)
        return ConversionArtifact(success=True, xlsx_path=str(prepared.path), diagnostics={"pdf_v2_diagnostics": {"original_pages": [{"page": 1, "success": True}, {"page": 2, "success": False}]}})

    # Only the converter receipt is controlled; the checker opens the prepared table and both originals.
    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", convert)
    order = [other, pdf] if swapped else [pdf, other]
    result = clause_4(target, submitted(测量系统分析评价=[target], 控制计划=order))
    assert result.status == expected, result.suggestions
    assert result.evidence.source_format == "xlsx"
    assert {("plan-pdf", 1), ("plan-pdf", 2)} <= {(source.file_version_id, source.locator.page) for source in result.evidence.sources if source.locator.kind == "pdf_page"}
    assert any("二页.pdf" in item.message and "2页" in item.message for item in result.evidence.diagnostics)
    if expected == "NG":
        assert [p.document for p in result.proof.proof_points() if isinstance(p, SupplyDefect)] == ["Kappa报告"]
    else:
        # What the partial conversion could not show stays an open reading, never a missing file.
        assert not [p for p in result.proof.proof_points() if isinstance(p, SupplyDefect)]
        assert any(isinstance(p, UnreadGap) for p in result.proof.proof_points())


def test_all_independent_supply_obligations_reach_the_clause_result(tmp_path):
    target = original(tmp_path, "measurement", "说明", [["研究资料"]])

    def plan(version, part):
        return original(tmp_path, version, "控制计划", [["零件号", part], ["工序名称/操作描述", "评价/测量技术"], ["出货检验", "人工"]])

    a, b, duplicate = plan("planA", "F123456780"), plan("planB", "F123456781"), plan("repeatA", "F123456780")
    result = clause_4(target, submitted(测量系统分析评价=[target], 控制计划=[a, b, duplicate]))
    assert result.status == "NG", result.suggestions
    assert [(need.document, need.part_number) for need in result.proof.proof_points() if isinstance(need, SupplyDefect)] == [
        ("Kappa报告", "F123456780"),
        ("Kappa报告", "F123456781"),
    ]


@pytest.mark.parametrize("operation", ["自动装箱", "出货检验"])
def test_complete_workbook_does_not_mean_every_selected_section_was_read(tmp_path, operation):
    from openpyxl import load_workbook

    target = original(tmp_path, "measurement", "说明", [["研究资料"]])
    plan = original(tmp_path, "plan", "控制计划A", [["零件号", "F123456789"], ["工序名称/操作描述", "评价/测量技术"], [operation, "人工"]])
    book = load_workbook(plan.path)
    continuation = book.create_sheet("控制计划B")
    continuation.append(["工序名称/操作描述", "检验方法（未定位）"])
    continuation.append(["出货检验", "人工"])
    book.save(plan.path)
    book.close()
    item = clause_4(target, submitted(测量系统分析评价=[target], 控制计划=[plan]))
    # Even the manual inspection needs a unique document identity before requesting its Kappa.
    assert item.status == "UNABLE", item.suggestions
    assert "控制计划B" in item.suggestions
    addresses = [{**x.locator.model_dump(mode="json"), "file_version_id": x.file_version_id} for x in item.evidence.sources]
    assert any(x.get("kind") == "xlsx_range" and x.get("sheet") == "控制计划B" and x.get("file_version_id") == "plan" for x in addresses)


def test_prepared_layouts_of_one_pdf_keep_separate_cell_locations(tmp_path, monkeypatch):
    from audit.checker_lib.uaes.resources import STITCHED

    primary = original(tmp_path, "target", "说明", [["提交附件"]])
    attachment = Original("related", tmp_path / "related.pdf")
    with fitz.open() as pdf:
        for text in ("Page one", "Page two"):
            pdf.new_page().insert_text((30, 50), text)
        pdf.save(attachment.path)
    prepared = {PER_PAGE: original(tmp_path, "page-one", "page", [["Page one"]]), STITCHED: original(tmp_path, "page-two", "page", [["Page two"]])}

    def convert(file, *, spec, **_):
        return ConversionArtifact(success=True, xlsx_path=str(prepared[spec].path))

    def map_cells(path, spec, book):
        number = 1 if spec == PER_PAGE else 2
        return {(0, 1, 1): (number, [0.0, 0.0, 10.0, 10.0])}, 1.0

    monkeypatch.setattr("audit.tools.read.convert_pdf_to_excel_auto", convert)
    monkeypatch.setattr("audit.checker_lib.uaes.tables.workbook_cell_sources", map_cells)
    batch = submitted(图纸=[primary], 附件=[attachment])
    item = batch.by_audit_id["related"]
    with read_tables(TableRead, combine(DRAWING), (PER_PAGE,))(primary, batch) as (reader, _):
        with reader.reading(item, (PER_PAGE,)) as ctx:
            first = ctx.workbook.active
        with reader.reading(item, (STITCHED,)) as ctx:
            second = ctx.workbook.active
            for ws, page in ((second, 2), (first, 1), (second, 2)):
                location = reader.facts.cite(ws, 1, 1)
                assert location.locator.page == page
                assert location.excerpt == ("Page one" if page == 1 else "Page two")
