from product.precheck import precheck_task


def file(id_, name, *, validation="valid", reasons=(), state="matched", gaps=(), doc_type="控制计划", entry="U08", part_number="P1", part="壳体", selection="selected", **extra):
    return {
        "file": {"id": id_, "original_filename": name},
        "selection": selection,
        "validation": {"state": validation, "reasons": list(reasons)},
        "match": {
            "state": state,
            "gaps": list(gaps),
            "document_type": doc_type,
            "metadata": {"customer": "UAES", "part_number": part_number, "part": part},
            "rule": {"id": "r", "title": "规则", "body": {"customers": ["UAES"], "preset_key": entry, "suite_key": f"UAES:{entry}"}} if state == "matched" else None,
        },
        **extra,
    }


def test_each_file_gets_one_level_and_blocks_fail_the_batch():
    task = {
        "customer_preference": "UAES",
        "files": [
            file("ok", "PSW.xlsx", doc_type="零件提交保证书", entry="U17"),
            file("locked", "加密.xlsx", validation="invalid", reasons=["文件加密或异常，无法识别"], state=None),
            file("who", "未知.pdf", state="unmatched", gaps=["matching_document_type_required"], doc_type=None),
            file("norule", "8D.pdf", state="unmatched", gaps=["matching_document_type_rules_missing"]),
            file("scan", "流程图.pdf", doc_type="过程流程图", entry="U16", gaps=["empty_document_text", "metadata_blank_part_number"], part_number=""),
            file("ref", "图纸.pdf", state="reference", reference_only=True),
            file("off", "旧.xlsx", selection="removed"),
        ],
    }
    result = precheck_task(task)
    levels = {row["file_version_id"]: row["level"] for row in result["files"]}
    assert levels == {"ok": "ok", "locked": "block", "who": "block", "norule": "unmatched", "scan": "warn", "ref": "reference"}
    assert [item["code"] for item in result["blocks"]] == ["B01", "B03"]
    assert sorted(item["code"] for item in result["warnings"]) == ["READ"]
    assert [row["code"] for row in result["statuses"]] == ["S02"]
    assert result["conclusion"] == "fail"
    assert result["counts"] == {"ok": 1, "warn": 1, "block": 2, "unmatched": 1, "reference": 1, "pending": 0}


def test_copies_with_one_name_of_one_part_are_each_b02_and_drafts_with_different_names_are_not():
    """附件 R-03 (用户裁定): same part + the very same file name + two or more copies → every copy B02."""
    twins = [file("a", "A40-粗糙度仪-Cgk.xls", doc_type="MSA"), file("b", "A40-粗糙度仪-Cgk.xls", doc_type="MSA")]
    result = precheck_task({"customer_preference": "UAES", "files": twins})
    assert [(item["file_version_id"], item["code"]) for item in result["blocks"]] == [("a", "B02"), ("b", "B02")] and result["conclusion"] == "fail"
    # Another part's file of the same name, differently named drafts and an unreadable part number do not group.
    other = [file("a", "MSA.xls", doc_type="MSA"), file("b", "MSA.xls", doc_type="MSA", part_number="P2")]
    drafts = [file("a", "控制计划-V1.6.xlsx"), file("b", "控制计划-V1.7.xlsx")]
    unknown = [file("a", "MSA.xls", doc_type="MSA", part_number=""), file("b", "MSA.xls", doc_type="MSA", part_number="")]
    for batch in (other, drafts, unknown):
        assert not [item for item in precheck_task({"customer_preference": "UAES", "files": batch})["blocks"] if item["code"] == "B02"]
    replaced = [file("a", "控制计划.xlsx"), file("b", "控制计划.xlsx", replacement_of_file_version_id="a")]
    assert precheck_task({"customer_preference": "UAES", "files": replaced})["conclusion"] == "pass"


def test_the_b02_evidence_says_whether_the_copies_agree():
    import io

    from openpyxl import Workbook

    def book(value, *, title="Cgk"):
        workbook = Workbook()
        workbook.active.title = title
        workbook.active.append(["校准值", value])
        out = io.BytesIO()
        workbook.save(out)
        return out.getvalue()

    def evidence(first, second, digests=("x", "y")):
        rows = [file(id_, "Cgk.xlsx", doc_type="MSA") for id_ in ("a", "b")]
        for row, digest in zip(rows, digests):
            row["file"]["sha256"] = digest
        content = {"a": first, "b": second}
        result = precheck_task({"customer_preference": "UAES", "files": rows}, read=lambda row: content[row["file"]["id"]])
        assert {item["evidence"] for item in result["blocks"]} == {result["blocks"][0]["evidence"]}
        return result["blocks"][0]["evidence"]

    assert evidence(b"", b"", ("same", "same")) == "2 份同名文件「Cgk.xlsx」逐字节相同"
    assert evidence(book("1.6"), book("1.6")) == "2 份同名文件「Cgk.xlsx」为另存／重存副本：各工作表单元格取值逐格相同"
    assert evidence(book("1.6"), book("3.2")) == "2 份同名文件「Cgk.xlsx」为同一对象的两个版本，第 1 份与第 2 份共 1 处不同：工作表「Cgk」B1：1.6 → 3.2"
    assert "工作表「Cgk」只在第 1 份中" in evidence(book("1.6"), book("1.6", title="其他"))
    rows = [file(id_, "Cgk.xlsx", doc_type="MSA") for id_ in ("a", "b")]
    assert precheck_task({"customer_preference": "UAES", "files": rows})["blocks"][0]["evidence"] == "2 份同名文件「Cgk.xlsx」字节不同，内容未逐格比对"


def test_unfinished_recognition_is_not_run_rather_than_passed():
    result = precheck_task({"customer_preference": "UAES", "files": [file("a", "PFMEA.xlsx", state="matching")]})
    assert result["conclusion"] == "not_run"
    assert result["statuses"][0]["code"] == "未执行"
    assert precheck_task({"customer_preference": "UAES", "files": []})["conclusion"] == "not_run"


def test_completed_recognition_distinguishes_zero_targets_from_waiting_and_keeps_findings():
    peer = file("p", "PGQP1.xlsx", state="reference", doc_type="E12")
    unmatched = file("u", "control.xlsx", state="unmatched", gaps=["matching_customer_rules_missing"])
    unselected = file("x", "PSW.xls", selection="unselected")

    def check(*rows):
        return precheck_task({"customer_preference": "UAES", "files": rows})

    for batch in ([peer], [unmatched], [unselected], [peer, unmatched], [unselected, unmatched, peer]):
        report = check(*batch)
        assert report["conclusion"] == "not_run"
        reason = report["no_target_reason"]
        assert ("比对" in reason) == (peer in batch)
        assert ("未匹配" in reason) == (unmatched in batch)
        assert ("未勾选" in reason) == (unselected in batch)
        assert bool(_status(report, "S02")) == (unmatched in batch)
    waiting = check(peer, file("y", "pending.pdf", state="pending"))
    assert waiting["conclusion"] == "not_run" and "no_target_reason" not in waiting
    blocked = check(peer, file("b", "unknown.pdf", state="unmatched", gaps=["matching_document_type_required"], doc_type=None))
    assert blocked["conclusion"] == "fail" and blocked["no_target_reason"]
    assert blocked["blocks"][0]["code"] == "B03"
    eligible = check(peer, file("a", "PSW.xls", doc_type="零件提交保证书"))
    assert eligible["conclusion"] == "pass" and "no_target_reason" not in eligible


def test_failed_recognition_requires_retry_even_if_another_file_matched():
    failed = file("f", "input.pdf", state="failed", gaps=["rule_matching_failed"], doc_type=None)
    matched = file("m", "PSW.xls", doc_type="零件提交保证书")
    task = {"customer_preference": "UAES", "state": "pending_confirm"}
    alone = precheck_task({**task, "files": [failed]})
    assert alone["conclusion"] == "not_run"
    assert "识别失败" in alone["no_target_reason"] and "重新识别" in alone["no_target_reason"]
    assert "未匹配" not in alone["no_target_reason"] and not _status(alone, "S02")
    mixed = precheck_task({**task, "files": [matched, failed]})
    assert mixed["conclusion"] == "not_run" and "no_target_reason" not in mixed
    [retry] = _status(mixed, "未执行")
    assert retry["file_version_id"] == "f" and retry["scope"] == "recognition" and "重新识别" in retry["note"]
    blocked = precheck_task({**task, "files": [file("x", "scan.pdf", state="failed", gaps=["document_classification_failed"])]})
    assert blocked["conclusion"] == "fail" and blocked["blocks"][0]["code"] == "B03"
    assert "识别失败" in blocked["no_target_reason"]
    ignored = precheck_task({**task, "files": [matched, {**failed, "selection": "unselected"}]})
    assert ignored["conclusion"] == "pass" and not _status(ignored, "未执行")


def _status(result, code):
    return [item for item in result["statuses"] if item["code"] == code]


def test_a_type_outside_the_customer_set_is_out_of_scope_and_only_a_type_inside_without_a_rule_is_not_adapted():
    result = precheck_task(
        {
            "customer_preference": "UAES",
            "files": [
                file("gauge", "检具验收报告.xlsx", state="unmatched", gaps=["matching_document_type_rules_missing"], doc_type="检具验收报告"),
                file("pgqp", "PGQP1.xlsx", state="reference", doc_type="E12"),
                file("cp", "控制计划.xlsx", state="unmatched", gaps=["matching_customer_rules_missing"], doc_type="控制计划"),
            ],
        }
    )
    assert {item["file_version_id"] for item in _status(result, "S01")} == {"gauge", "pgqp"}
    assert [item["file_version_id"] for item in _status(result, "S02")] == ["cp"]
    levels = {row["file_version_id"]: row["level"] for row in result["files"]}
    assert levels == {"gauge": "unmatched", "pgqp": "reference", "cp": "unmatched"}


def test_the_inspection_report_type_is_t01_for_li_and_t01a_for_nio_so_neither_is_out_of_scope():
    from audit.fast_precheck import precheck_type_code

    # PRD §1.5: one recognized type, two dictionary members by customer; UAES has neither in its M.
    assert (precheck_type_code("全功能检验报告", "理想"), precheck_type_code("全功能检验报告", "蔚来"), precheck_type_code("T01a", None)) == ("T01", "T01a", "T01a")
    codes = {}
    for customer in ("理想", "蔚来", "UAES"):
        row = file(customer, f"{customer}-尺寸报告.xlsx", state="unmatched", gaps=["matching_document_type_rules_missing"], doc_type="全功能检验报告")
        result = precheck_task({"customer_preference": customer, "files": [row]})
        codes[customer] = [item["code"] for item in result["statuses"] if "scope" not in item]
    assert codes == {"理想": ["S02"], "蔚来": ["S02"], "UAES": ["S01"]}


def test_unknown_type_and_classifier_failure_never_assign_a_material_defect():
    rows = [
        file("unknown", "附件甲.xlsx", state="unmatched", gaps=["matching_document_type_required"], doc_type=None),
        file("failed", "附件乙.xlsx", state="failed", gaps=["document_classification_failed"], doc_type=None),
    ]
    report = precheck_task({"customer_preference": "UAES", "files": rows})
    unknown, failed = report["blocks"]
    assert [(item["file_version_id"], item["code"], item["responsibility"]) for item in (unknown, failed)] == [
        ("unknown", "B03", "待确认"),
        ("failed", "B03", "解析侧"),
    ]
    assert "核实文件类型" in unknown["action"]
    assert "重新识别" in failed["action"]


def test_rules_are_found_by_the_task_customer_and_the_customer_a_file_writes_is_only_shown():
    """裁定 R-12: GEELY / 吉利 / UEAS written in a file never route rules; the task's chosen customer does."""
    rows = [file("cp", "控制计划-776.xlsx"), file("pfd", "流程图776.xlsx", doc_type="过程流程图", entry="U16")]
    for row, written in zip(rows, ("GEELY", None)):
        row["match"]["metadata"]["customer"] = written
    result = precheck_task({"customer_preference": "UAES", "files": rows})
    assert "S02" not in [item["code"] for item in result["statuses"]]
    assert {row["file_version_id"]: (row["entry_key"], row["customer"]) for row in result["files"]} == {"cp": ("U08", "GEELY"), "pfd": ("U16", None)}
    # A task from before every task named its rule set routes nothing, whatever rule its file matched.
    assert precheck_task({"customer_preference": None, "files": [file("cp", "控制计划.xlsx")]})["files"][0]["entry_key"] is None


def test_scanned_pages_are_file_warnings_and_full_scans_are_also_image_files():
    import pymupdf

    def pdf(*texts):
        document = pymupdf.open()
        for text in texts:
            page = document.new_page()
            if text and not text.startswith("Page "):
                page.insert_text((72, 72), text)
            else:
                pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
                page.insert_image(pymupdf.Rect(90, 126, 507, 715), pixmap=pixmap, keep_proportion=False)
                if text:
                    page.insert_text((72, 820), text)
        return document.tobytes()

    originals = {"msa": pdf("", "Page 2", "Part 527", "R&R"), "scan": pdf("", "")}
    rows = [file("msa", "574-527-MSA.pdf", doc_type="测量系统分析评价"), file("scan", "扫描.pdf", doc_type="测量系统分析评价", part_number="P2")]
    result = precheck_task({"customer_preference": "UAES", "files": rows}, read=lambda row: originals[row["file"]["id"]])
    scanned = [item for item in result["warnings"] if item["code"] == "SCAN"]
    assert [(item["file_version_id"], item["location"], item["scope"]) for item in scanned] == [
        ("msa", "574-527-MSA.pdf › 第 1~2 页", "file"),
        ("scan", "扫描.pdf › 第 1~2 页", "file"),
    ]
    assert result["image_files"] == [{"file_version_id": "scan", "filename": "扫描.pdf"}]
    assert not result["blocks"]


def test_quick_precheck_counts_pending_clauses_and_deduplicates_advisory_obligations():
    target = file("a", "控制计划.xlsx", part_number="P1", gaps=["metadata_blank_part_number"])
    other = file("b", "另一份控制计划.xlsx", part_number="P2")
    warning = {
        "code": "CP:9",
        "title": "出货检验",
        "level": "warn",
        "scope": "content",
        "file_version_id": "a",
        "filename": "控制计划.xlsx",
        "action_kind": "supply",
        "mismatch_file_version_id": "drawing",
        "obligation_key": ["document", "wrong_part", "图纸", "P1"],
    }
    pending = {"criterion_id": "CP:7", "result": "待正式审核", "unread": True}
    result = precheck_task(
        {"customer_preference": "UAES", "files": [target, other]},
        {
            "a": {"criteria": [pending], "warnings": [warning], "statuses": []},
            "b": {"criteria": [], "warnings": [{**warning, "file_version_id": "b"}], "statuses": []},
        },
    )
    assert result["outline_version"] == "clause-precheck v1" and result["conclusion"] == "pass"
    expected_warning = {key: value for key, value in warning.items() if key != "obligation_key"}
    assert result["warnings"] == [{**expected_warning, "number": "W-01"}] and not result["blocks"]
    assert result["files"][0]["criteria"] == [pending]
    assert result["unreviewed"] == 1 and result["statuses"] == []
