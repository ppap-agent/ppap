from hashlib import sha256
from io import BytesIO

import pymupdf
import pytest
from audit.checker_core import ProofChecker, ProofCheckResult
from audit.checkers.li.L16 import checker as annual_checks
from audit.fast_precheck import PrecheckInput, resolve_precheck_entry, run_zero_model_precheck
from openpyxl import Workbook


def excel(rows, title):
    with BytesIO() as output:
        book = Workbook()
        book.active.title = title
        for row in rows:
            book.active.append(row)
        book.save(output)
        book.close()
        return output.getvalue()


def fixture(customer, entry, name, kind, body, *, identity="target", role="target"):
    return PrecheckInput(identity, name, sha256(body).hexdigest(), role, kind, entry, customer)


def criteria(result):
    return {row["criterion_id"]: row for row in result["criteria"]}


@pytest.mark.parametrize(
    ("customer", "document_type", "body", "entry"),
    [
        ("UAES", "E07", None, "U13"),
        ("UAES", "Control plan", {"preset_key": "L08", "customers": ["理想"]}, "U08"),
        ("理想", "测量报告", None, "L01"),
        ("蔚来", "全功能检验报告", None, "N01"),
        ("蔚来", "T01a", None, "N01"),
        ("蔚来", "特殊特性清单", None, "N04"),
        ("蔚来", "T17", {"preset_key": "N17", "customers": ["蔚来"]}, None),
        ("理想", "零部件设计验证报告", None, "L03"),
        ("理想", "DV报告_PV报告_试验报告", None, "L03"),
        ("理想", "APQP项目问题清单", None, "L15"),
        ("理想", "T11", {"preset_key": "L11", "customers": ["理想"]}, "L11"),
        (None, "T11", {"preset_key": "U08", "customers": ["UAES"]}, None),
    ],
)
def test_routes_from_the_task_customer_and_uses_only_enabled_leaves(customer, document_type, body, entry):
    assert resolve_precheck_entry(customer, document_type, body) == entry


@pytest.mark.parametrize("value", ["/", None])
def test_annual_check_uses_the_formal_slash_rule_and_proven_remediation(tmp_path, value):
    body = excel(
        [
            ["供应商代码-全称", None, "零件/总成名称", "零件/总成编号", "质量等级", None, "车型"],
            ["3DA-示例公司", None, "壳体", "P1", "关键件", None, "W01"],
            ["试验要求栏"],
            ["序号", "试验项目", "试验要求", "试验标准/方法", "样本数量", "测试频率", "备注"],
            [1, "盐雾试验", value, "/", "3", "每年"],
            ["签署栏"],
        ],
        "年度试验",
    )
    source = tmp_path / "年度试验.xlsx"
    source.write_bytes(body)
    target = fixture("理想", "L16", source.name, "T16", body)
    result = run_zero_model_precheck([target], {"target": body})["target"]
    check = annual_checks.clause_5(source)
    item = criteria(result)["L16:5"]
    assert item["unread"] is False
    if value == "/":
        assert check.status == "PASS" and item["result"] == "满足"
        assert not result["warnings"]
    else:
        assert check.status == "NG" and item["result"] == "不满足"
        (warning,) = [row for row in result["warnings"] if row["code"] == "L16:5"]
        assert warning["location"] == "工作表「年度试验」C5"
        assert warning["problem"] == "“试验要求”没有填写"
        assert warning["action"] == "需要：“试验要求”填写实际内容。"
        assert warning["action_kind"] == "complete_field"
        assert "mismatch_file_version_id" not in warning
        assert {row["code"] for row in result["warnings"]} == {"L16:5"}


def test_unverified_proof_cannot_produce_a_precheck_warning(monkeypatch):
    body = excel([["控制计划", "零件号 P-1"]], "控制计划")
    target = fixture("理想", "L08", "控制计划.xlsx", "T11", body)
    calls = []

    def reject(proof, **kwargs):
        calls.append((proof.status, kwargs["target_version"]))
        return ProofCheckResult(False, ("test_reject_proof",))

    monkeypatch.setattr(ProofChecker, "verify_clause_proof", reject)
    result = run_zero_model_precheck([target], {"target": body})["target"]
    assert ("NG", "target") in calls
    assert criteria(result)["L08:1"]["result"] == "待正式审核"
    assert criteria(result)["L08:1"]["unread"] is True and result["warnings"] == []


def test_model_and_subprocess_budget_defers_visual_and_legacy_originals(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("precheck attempted a model call or subprocess")

    monkeypatch.setattr("documents.ai._model", forbidden)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 50), "Part Submission Warrant")
        page.insert_text((50, 80), "Customer Part Number: P-111")
        page.insert_text((50, 110), "Supplier Authorized Signature:")
        mark = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 32, 32), False)
        mark.clear_with(200)
        page.insert_image(pymupdf.Rect(210, 95, 245, 120), pixmap=mark)
        body = pdf.tobytes()
    old_body = b"legacy Word"
    targets = [
        fixture("UAES", "U17", "PSW.pdf", "T17", body),
        fixture("UAES", "U17", "旧版.doc", "T17", old_body, identity="old"),
    ]
    checked = run_zero_model_precheck(targets, {"target": body, "old": old_body})
    signoff = criteria(checked["target"])["PSW:6"]
    assert signoff["result"] == "待正式审核" and signoff["unread"] is True
    assert all(row["reason"] == "旧版 DOC 格式需正式审核转换取证" for row in checked["old"]["criteria"])
    assert checked["old"]["warnings"] == []


def test_scan_and_long_pdf_are_deferred_while_image_format_clause_still_runs():
    with pymupdf.open() as pdf:
        pdf.new_page()
        scan = pdf.tobytes()
        for _ in range(40):
            pdf.new_page()
        long = pdf.tobytes()
    png = b"\x89PNG\r\n\x1a\n"
    items = [
        fixture("UAES", "U17", "扫描件.pdf", "T17", scan, identity="scan"),
        fixture("UAES", "U17", "长版.pdf", "T17", long, identity="long"),
        fixture("UAES", "U13", "../照片.png", "E07", png, identity="photo"),
    ]
    out = run_zero_model_precheck(items, {"scan": scan, "long": long, "photo": png})
    for identity in ("scan", "long"):
        assert out[identity]["criteria"] and all(row["unread"] for row in out[identity]["criteria"])
        assert out[identity]["warnings"] == []
    assert criteria(out["photo"])["PHOTO:1"]["result"] == "满足"


def test_verified_wrong_part_reports_the_actual_peer_and_missing_bytes_do_not_prove_a_mismatch():
    body = excel(
        [["UAES项目编号：\nUAES Project No.:", "P75"], ["零件名称:\nPart Name:", "衬套"], ["零件号:\nPart No:", "b75-X"]],
        "装配件 材料及分供方清单",
    )
    drawing = excel([["图纸"], ["项目", "P75"], ["零件号", "B75-X"], ["名称", "衬套"]], "原图")
    target = fixture("UAES", "U04", "分供清单.xlsx", "T04", body)
    peer = fixture("UAES", None, "图纸.xlsx", "图纸", drawing, identity="drawing", role="reference")
    result = run_zero_model_precheck([target, peer], {"target": body, "drawing": drawing})["target"]
    (mismatch,) = result["statuses"]
    assert mismatch["code"] == "S07"
    assert mismatch["source_mismatch"] == {
        "document": "图纸",
        "document_type": "图纸",
        "identity": "零件号",
        "value": "b75-X",
        "found_value": "B75-X",
        "found_file_version_id": "drawing",
        "found_filename": "图纸.xlsx",
    }
    (warning,) = [item for item in result["warnings"] if item["code"] == "MSL:3"]
    assert "B75-X" in warning["problem"]
    assert warning["action_kind"] == "supply" and warning["mismatch_file_version_id"] == "drawing"
    assert all("mismatch_file_version_id" not in item for item in result["warnings"] if item is not warning)
    unread = run_zero_model_precheck([target, peer], {"target": body})["target"]
    assert unread["statuses"] == []
    assert criteria(unread)["MSL:3"]["result"] == "待正式审核"
    assert all("mismatch_file_version_id" not in item for item in unread["warnings"])
