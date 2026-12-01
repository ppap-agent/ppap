"""A new part and layout, not a sample-specific verdict. Exercise the production clause entry."""

import json
from operator import itemgetter

import pytest
from audit.checkers.uaes.U12.checker import reciprocal_coverage, required_fields_and_marks, required_record_fields
from audit.contracts import AuditInput, GroupContextInput
from audit.tools.records import matching_indices
from openpyxl import Workbook


def submitted(tmp_path, records, labels=("零件号", "编号", "特性名称", "规格/公差", "分类")):
    path = tmp_path / "attachment.xlsx"
    book = Workbook()
    tab = book.active
    tab.title = "Ax-特殊特性清单"
    tab.append(["作业版本 R2"])
    tab.append(labels)
    for values in records:
        tab.append(values)
    book.save(path)
    book.close()
    return path


def test_unique_key_and_complete_secondary_observations_are_independent_of_the_domain():
    data = [("ABC", "same", "L"), ("ABC", "same", "R")]
    key = itemgetter(0, 1)
    tie = itemgetter(2)
    assert matching_indices(data[1], data, key=key, tie_break=tie) == [1]
    assert matching_indices(data[1], [(*data[0][:2], ""), data[1]], key=key, tie_break=tie) == [0, 1]
    assert matching_indices(("ABC", "", "R"), data, key=key, tie_break=tie) == []


@pytest.mark.parametrize(("spec", "status"), [("25±0.3", "PASS"), (None, "NG")])
def test_required_cells_cite_the_written_row(tmp_path, spec, status):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", spec, "CC"]])
    item = required_record_fields(source)
    assert (item.status, item.clause_id, item.priority) == (status, "SCL:2", "P1")
    assert "Valve-81" in item.suggestions
    assert any(json.loads(loc.locator).get("sheet") == "Ax-特殊特性清单" for loc in item.evidence.sources)
    if status == "NG":
        assert "特性及公差" in item.suggestions
        assert any(json.loads(loc.locator).get("cell") == "D3" for loc in item.evidence.sources)


def test_unsubmitted_and_unread_sources_are_not_equivalent(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"]])
    assert required_fields_and_marks(source).status == "NG"
    assert reciprocal_coverage(source).status == "NA"
    unresolved = AuditInput(audit_id="unclassified", file_url=str(source))
    assert reciprocal_coverage(source, GroupContextInput(by_audit_id={unresolved.audit_id: unresolved})).status == "UNABLE"


def test_mixed_ids_cannot_prove_presence_for_the_whole_batch(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", "2", "长度", "11±1", "SC"]])
    result = required_record_fields(source)
    assert result.status == "UNABLE"
    assert "Valve-81" in result.suggestions and "Valve-82" in result.suggestions


def test_a_resolved_reference_of_another_number_proves_a_mixed_list_mismatch_despite_an_unread_drawing(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", "2", "长度", "11±1", "SC"]])
    book = Workbook()
    book.active.title = "PGQP1"
    book.active.append(["Part No/零件号:", "Valve-80"])
    book.save(tmp_path / "pg.xlsx")
    book.close()
    drawing = tmp_path / "drawing.xlsx"
    Workbook().save(drawing)
    pg = AuditInput(audit_id="pg", file_url=str(tmp_path / "pg.xlsx"), file_metadata={"role": "reference"})
    unread = AuditInput(audit_id="drawing", file_url=str(drawing))
    result = reciprocal_coverage(source, GroupContextInput(by_doc_type={"E12": [pg]}, by_audit_id={"pg": pg, "drawing": unread}))
    assert result.status == "NG", result.suggestions
    assert "比对源错配" in result.suggestions and "Valve-80" in result.suggestions
