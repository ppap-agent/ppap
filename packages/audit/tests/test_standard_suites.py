"""Standard source identity/coverage, separate from human corpus correctness."""

import importlib
from pathlib import Path

from audit.contracts import AuditInput, GroupContextInput, RuleInput
from audit.presets import preset_rule_body
from audit.standard_suites import predefined_directory_suites
from documents.original import Original


def leaf(key):
    return next(suite for suite in predefined_directory_suites() if suite.suite_key == key)


def test_standard_content_has_stable_immutable_identity():
    assert [dict(suite.files) for suite in predefined_directory_suites()] == [dict(suite.files) for suite in predefined_directory_suites()]
    suite = predefined_directory_suites()[0]
    try:
        suite.files["checker.py"] = b"changed"
    except TypeError:
        pass
    else:
        raise AssertionError("mutable standard source")


def test_unsupported_carrier_is_unable():
    suite = leaf("理想:L11")
    module = importlib.import_module("audit.checkers." + suite.source_path.replace("/", ".") + ".checker")
    first_fn = next(iter(suite.entrypoints.values())).split(":", 1)[1]
    result = getattr(module, first_fn)(Original("frozen", Path("/not/read/document.txt")))
    assert result.status == "UNABLE"
    assert result.proof is not None


def test_li_and_nio_leaves_execute_every_source_clause(tmp_path):
    from openpyxl import Workbook

    for key, rows, title in [
        ("理想:L11", [["过程流程图"], ["工序号", "工序名称", "特殊特性分类"], ["10", "装配", "NA"]], "过程流程图"),
        ("蔚来:N03", [["控制计划", "☑生产"], ["工序名称/操作描述", "特殊特性分类", "产品", "过程"], ["装配", "NA", "扭矩", "装配力"]], "控制计划"),
    ]:
        suite = leaf(key)
        workbook = Workbook()
        workbook.active.title = title
        for row in rows:
            workbook.active.append(row)
        path = tmp_path / f"{suite.source_entry}.xlsx"
        workbook.save(path)
        workbook.close()
        audit = AuditInput(audit_id="frozen-version", file_url=str(path))
        rule = RuleInput.of(preset_rule_body(suite.customer, suite.source_entry), rule_id="standard-revision")
        batch = GroupContextInput(by_audit_id={audit.audit_id: audit}, rules_by_id={audit.audit_id: rule})
        module = importlib.import_module("audit.checkers." + suite.source_path.replace("/", ".") + ".checker")
        doc = Original(audit.audit_id, path)
        for clause_id, entry in suite.entrypoints.items():
            item = getattr(module, entry.split(":", 1)[1])(doc, batch)
            assert item.clause_id == clause_id
            assert item.status in {"PASS", "NG", "UNABLE", "ERR", "NA"}
            if item.status != "ERR":
                assert item.proof is not None
