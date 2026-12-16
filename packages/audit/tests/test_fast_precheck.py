from hashlib import sha256
from io import BytesIO

import pymupdf
import pytest
from audit.checker_core import ProofChecker, ProofCheckResult
from audit.checkers.li.L16.checker import clause_5 as li_requirements
from audit.checkers.nio.N16.checker import test_requirement_columns_filled as nio_requirements
from audit.clauses import Clause
from audit.fast_precheck import PrecheckInput, run_zero_model_precheck
from documents.office_conversion import convert_office
from documents.word.legacy import LegacyDocConversionError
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


@pytest.mark.parametrize("value", ["/", None])
@pytest.mark.parametrize(("customer", "entry", "check_requirements"), [("理想", "L16", li_requirements), ("蔚来", "N16", nio_requirements)])
def test_annual_check_uses_the_formal_slash_rule_and_proven_remediation(tmp_path, customer, entry, check_requirements, value):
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
    target = fixture(customer, entry, source.name, "T16", body)
    result = run_zero_model_precheck([target], {"target": source})["target"]
    check = check_requirements(source)
    code = f"{entry}:5"
    item = criteria(result)[code]
    assert item["unread"] is False
    if value == "/":
        assert check.status == "PASS" and item["result"] == "满足"
        assert not result["warnings"]
    else:
        assert check.status == "NG" and item["result"] == "不满足"
        (warning,) = [row for row in result["warnings"] if row["code"] == code]
        assert warning["location"] == "工作表「年度试验」C5"
        assert warning["problem"] == "“试验要求”没有填写"
        assert warning["action"] == "需要：“试验要求”填写实际内容。"
        assert warning["action_kind"] == "complete_field"
        assert "mismatch_file_version_id" not in warning
        assert {row["code"] for row in result["warnings"]} == {code}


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


def test_scans_are_deferred_while_image_format_clause_still_runs():
    with pymupdf.open() as pdf:
        pdf.new_page()
        scan = pdf.tobytes()
    png = b"\x89PNG\r\n\x1a\n"
    items = [
        fixture("UAES", "U17", "扫描件.pdf", "T17", scan, identity="scan"),
        fixture("UAES", "U13", "../照片.png", "E07", png, identity="photo"),
    ]
    out = run_zero_model_precheck(items, {"scan": scan, "photo": png})
    assert out["scan"]["criteria"] and all(row["unread"] for row in out["scan"]["criteria"])
    assert out["scan"]["warnings"] == []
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


def test_native_precheck_runs_only_selected_clauses_and_reports_even_fully_deferred_targets(tmp_path, monkeypatch):
    body = excel([["零件号", "P1"]], "资料")
    source = tmp_path / "source.xlsx"
    source.write_bytes(body)
    originals = [fixture("UAES", entry, f"{entry}.xlsx", None, body, identity=entry) for entry in ("U05", "U06", "U08", "U16")]
    originals.append(fixture("UAES", None, "图纸.xlsx", "图纸", body, identity="drawing", role="reference"))
    calls, progress = [], []
    invoke = Clause.__call__

    def trace(self, doc, *args, **kwargs):
        calls.append((self.identifier, doc.path))
        return invoke(self, doc, *args, **kwargs)

    monkeypatch.setattr(Clause, "__call__", trace)
    results = run_zero_model_precheck(originals, {item.file_version_id: source for item in originals}, progress=lambda *counts: progress.append(counts))
    assert progress == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert set(calls) == {(code, source) for code in ("MSA:5", "CP:1", "CP:2", "CP:4", "CP:5")}
    assert source.read_bytes() == body
    for entry in ("U06", "U16"):
        result = results[entry]
        assert result["warnings"] == [] and result["statuses"] == []
        assert result["criteria"] and all(row["unread"] and row["result"] == "待正式审核" and row["reason"] and not row["code"] for row in result["criteria"])
    assert criteria(results["U05"])["MSA:3"]["unread"]
    assert criteria(results["U08"])["CP:7"]["unread"]


@pytest.mark.parametrize("peers", [("图纸.pdf",), ("图纸.xlsx", "另一份图纸.xlsx")])
def test_material_list_defers_complex_comparisons_without_opening_peers(peers, monkeypatch):
    body = excel([["零件号", "P1"]], "材料清单")
    target = fixture("UAES", "U04", "清单.xlsx", "T04", body)
    references = [fixture("UAES", None, name, "图纸", body, identity=name, role="reference") for name in peers]
    invoke = Clause.__call__

    def forbid_comparison(self, *args, **kwargs):
        if self.identifier == "MSL:3":
            pytest.fail("complex drawing comparison executed in precheck")
        return invoke(self, *args, **kwargs)

    monkeypatch.setattr(Clause, "__call__", forbid_comparison)
    result = run_zero_model_precheck([target, *references], {"target": body, **dict.fromkeys(peers, body)})["target"]
    assert criteria(result)["MSL:3"]["result"] == "待正式审核"
    assert not result["statuses"] and not any(row["code"] == "MSL:3" for row in result["warnings"])


def test_implicit_office_fallback_is_disabled_only_in_precheck_and_clause_failure_is_visible(monkeypatch):
    body = excel([["控制计划"]], "资料")
    target = fixture("UAES", "U08", "计划.xlsx", "T11", body)
    failures = []
    invoke = Clause.__call__

    def conversion():
        convert_office(body, source_suffix="xlsx", target_suffix="pdf", output_filter="pdf", label="Excel")

    def fallback(self, *args, **kwargs):
        if self.identifier == "CP:1":
            try:
                conversion()
            except LegacyDocConversionError as exc:
                failures.append(exc.code)
                raise RuntimeError("private checker context") from exc
        return invoke(self, *args, **kwargs)

    monkeypatch.setattr("shutil.which", lambda *_: None)
    monkeypatch.delenv("LEGACY_DOC_CONVERTER_EXECUTABLE", raising=False)
    monkeypatch.setattr(Clause, "__call__", fallback)
    result = run_zero_model_precheck([target], {"target": body})["target"]
    assert failures == ["conversion_disabled"]
    item = criteria(result)["CP:1"]
    assert item["unread"] and item["result"] == "待正式审核" and "异常" in item["reason"]
    assert "private checker context" not in str(result)
    assert not any(row["code"] == "CP:1" for row in result["warnings"])
    with pytest.raises(LegacyDocConversionError) as normal:
        conversion()
    assert normal.value.code == "converter_unavailable"


def test_memory_exhaustion_reaches_worker_without_completing_target(monkeypatch):
    def exhausted(*args, **kwargs):
        raise MemoryError

    body = excel([["控制计划"]], "资料")
    target = fixture("理想", "L08", "计划.xlsx", "T11", body)
    progress = []
    monkeypatch.setattr(Clause, "__call__", exhausted)
    with pytest.raises(MemoryError):
        run_zero_model_precheck([target], {"target": body}, progress=lambda *counts: progress.append(counts))
    assert not progress
