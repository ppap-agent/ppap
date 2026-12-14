"""UAES pairs frozen original identities without relying on upload names."""

from pathlib import Path

import pytest
from audit.checkers.uaes.U07.checker import cover_by_identity_and_keys
from audit.contracts import AuditInput, GroupContextInput
from audit.kinds import PpapDocumentType
from documents.original import Original
from openpyxl import Workbook

PFMEA_HEADER = ["工序/功能/要求", "潜在失效模式", "潜在失效后果", "SEV严重度", "CLASS类别", "潜在失效原因", "OCC频度", "目前的探测控制", "探测度"]


def original(tmp_path, version, *, target=False, title="特殊特性清单", part="P1", customer="UAES", revision="A", project="M1", mark="CC"):
    path = tmp_path / (version + ".xlsx")
    book = Workbook()
    book.active.title = "PFMEA" if target else title
    rows = [["客户", customer], ["零件号", part], ["零件名称", "支架"], ["版本", revision], ["项目", project]]
    if target:
        rows += [PFMEA_HEADER, ["孔径", "孔径超差", "装配不良", 7, "CC", "刀具磨损", 3, "CMM", 4]]
    else:
        rows += [["序号", "特殊特性名称", "特性值", "特性类别"], [1, "孔径", "10±0.1", mark]]
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()
    return AuditInput(audit_id=version, file_url=str(path), file_metadata={"original_filename": "supplier-file.xlsx"})


def check(target, references, *, typed=True):
    group = GroupContextInput(
        by_audit_id={item.audit_id: item for item in [target, *references]},
        by_doc_type={PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST.get_type_name(): references} if typed else {},
    )
    return cover_by_identity_and_keys(Original(target.audit_id, Path(target.file_url)), group)


def test_provided_unreadable_counterpart_is_an_execution_error(tmp_path):
    reference = original(tmp_path, "reference")
    Path(reference.file_url).write_bytes(b"not a workbook")
    result = check(original(tmp_path, "target", target=True), [reference])
    assert result.status == "ERR"


@pytest.mark.parametrize("unavailable_type", [None, "unknown", "过程特殊特性清单", "T12"])
def test_unavailable_required_or_unclassified_type_keeps_its_execution_error(tmp_path, unavailable_type):
    target, reference = original(tmp_path, "target", target=True), original(tmp_path, "reference")
    group = GroupContextInput(
        by_audit_id={"reference": reference}, by_doc_type={PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST.get_type_name(): [reference]}, unavailable_files={"other": unavailable_type}
    )
    assert cover_by_identity_and_keys(Original(target.audit_id, Path(target.file_url)), group).status == "ERR"


def test_msa_broad_type_keeps_its_actual_kappa_subtype_available(tmp_path):
    from audit.checker_lib.uaes.msa import read_msa

    target = original(tmp_path, "target", target=True)
    reference = original(tmp_path, "reference", title="Kappa分析报告")
    group = GroupContextInput(
        by_audit_id={"target": target, "reference": reference},
        by_doc_type={PpapDocumentType.MSA_REPORT.get_type_name(): [reference]},
    )
    with read_msa(Original(target.audit_id, Path(target.file_url)), group) as source:
        assert source.batch_files("测量系统分析评价") == [reference]
        assert [(report.item.audit_id, report.kind) for report in source.all_reports(source.scope)] == [(reference.audit_id, "Kappa")]
