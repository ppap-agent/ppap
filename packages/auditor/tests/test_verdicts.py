"""What the auditor may put on record: quotations read back, searched places were looked at, status follows points."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from auditor import tools
from auditor.verdicts import Task
from openpyxl import Workbook


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    book = Workbook()
    sheet = book.active
    sheet.title = "流程"
    sheet["A1"] = "工序"
    sheet.merge_cells("A2:A3")
    sheet["A2"] = "气密"
    sheet["B2"] = 0
    sheet["B3"] = "检验"
    (tmp_path / "files").mkdir()
    book.save(tmp_path / "files" / "01.xlsx")
    (tmp_path / "files.json").write_text(json.dumps([{"name": "01.xlsx", "path": "files/01.xlsx", "role": "target"}]), encoding="utf-8")
    (tmp_path / "clause.txt").write_text("PFD:1", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for name in ("AUDIT_PHASE", "AUDIT_ANSWERS_FOR", "AUDIT_WORK", "AUDIT_SNAPSHOT", "AUDIT_DOSSIER"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def verdict(status: str, *points: dict) -> dict:
    return {"clause": "PFD:1", "status": status, "reason": "依据", "points": list(points)}


def cite(where: str, quote: str) -> dict:
    return {"file": "01.xlsx", "where": where, "quote": quote}


def test_quotation_must_read_back_from_the_cited_place(work: Path) -> None:
    task = Task()
    accepted, problems = task.check(verdict("PASS", {"need": "有气密工序", "result": "met", "evidence": [cite("流程!A2", "气密")]}))
    assert accepted and not problems and accepted["points"][0]["evidence"][0]["verified"] == "text"
    refused, problems = task.check(verdict("PASS", {"need": "有气密工序", "result": "met", "evidence": [cite("流程!B3", "气密")]}))
    assert refused is None and "没有这段引文" in problems[0]


def test_merged_cell_reads_as_its_top_left_and_zero_is_a_value(work: Path) -> None:
    task = Task()
    assert task.original("01.xlsx").text_at("流程!A3") == "气密"
    assert task.original("01.xlsx").text_at("流程!B2") == "0"


def test_unknown_point_cannot_end_as_pass(work: Path) -> None:
    task = Task()
    points = ({"need": "有气密工序", "result": "met", "evidence": [cite("流程!A2", "气密")]}, {"need": "有图例", "result": "unknown", "why": "图例看不清", "verify": "复看流程图原页上的图例"})
    assert task.check(verdict("PASS", *points))[0] is None
    assert task.check(verdict("NG", *points))[0] is None
    assert task.check(verdict("UNABLE", *points))[0] is not None


def test_a_point_that_does_not_hold_says_what_to_change(work: Path) -> None:
    unclear = {"need": "有图例", "result": "unknown", "why": "图例看不清"}
    refused, problems = Task().check(verdict("UNABLE", unclear))
    assert refused is None and "要写 verify" in problems[0]
    accepted, _ = Task().check(verdict("UNABLE", {**unclear, "verify": "复看流程图原页上的图例"}))
    assert accepted and accepted["points"][0]["verify"] == "复看流程图原页上的图例"
    assert "fix" not in accepted["points"][0]
    assert Task().check(verdict("UNABLE", {**unclear, "fix": "供应商补交图例"}))[0] is None


def test_absence_needs_a_searched_range_that_was_looked_at(work: Path) -> None:
    absent = verdict("NG", {"need": "有异常处理节点", "result": "unmet", "why": "全表没有", "fix": "在流程表里加上异常处理节点", "searched": [{"file": "01.xlsx", "where": "流程!*"}]})
    refused, problems = Task().check(absent)
    assert refused is None and "没有读全" in problems[0]
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程", "--range", "A1:B2"]) == 0
    assert Task().check(absent)[0] is None
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 0
    assert Task().check(absent)[0] is not None


def test_another_pass_of_the_work_answers_for_its_own_reading(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 0
    monkeypatch.setenv("AUDIT_PHASE", "challenge")
    absent = verdict("NG", {"need": "有异常处理节点", "result": "unmet", "why": "全表没有", "fix": "在流程表里加上异常处理节点", "searched": [{"file": "01.xlsx", "where": "流程!*"}]})
    assert Task().check(absent)[0] is None


def test_an_auditor_carrying_on_its_session_answers_for_what_it_read_before(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 0
    monkeypatch.setenv("AUDIT_PHASE", "focus")
    monkeypatch.setenv("AUDIT_ANSWERS_FOR", "audit,focus")
    absent = verdict("NG", {"need": "有异常处理节点", "result": "unmet", "why": "全表没有", "fix": "在流程表里加上异常处理节点", "searched": [{"file": "01.xlsx", "where": "流程!*"}]})
    assert Task().record(absent) == [("PFD:1", [])]
    # Read again later by the host, with none of the session's surroundings: it still stands.
    monkeypatch.delenv("AUDIT_PHASE")
    monkeypatch.delenv("AUDIT_ANSWERS_FOR")
    assert Task(work).recorded()["PFD:1"]["phase"] == "focus"


def test_the_records_go_where_audit_work_points(work: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path_factory.mktemp("shared"))
    monkeypatch.setenv("AUDIT_WORK", str(work))
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 0
    assert (work / ".audit" / "looks.jsonl").is_file()
    assert (work / ".audit" / "seen.jsonl").is_file()


def test_notes_are_kept_in_the_dossier_and_read_from_the_snapshot(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_DOSSIER", str(work / "dossier.jsonl"))
    monkeypatch.setenv("AUDIT_SNAPSHOT", str(work / "snapshot.jsonl"))
    (work / "snapshot.jsonl").write_text("", encoding="utf-8")
    task = Task()
    assert task.note("工序", "有气密工序", cite("流程!A2", "气密")) is None
    assert task.notes() == []
    assert len((work / "dossier.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_recorded_verdicts_are_read_again_and_the_last_one_stands(work: Path) -> None:
    task = Task()
    good = verdict("PASS", {"need": "有气密工序", "result": "met", "evidence": [cite("流程!A2", "气密")]})
    assert task.record(good) == [("PFD:1", [])]
    assert task.recorded()["PFD:1"]["status"] == "PASS"
    # A line written past the check is not believed.
    forged = {**good, "points": [{"need": "x", "result": "met", "why": "", "searched": [], "evidence": [{**cite("流程!A2", "不存在的字"), "verified": "text"}]}]}
    with (work / ".audit" / "verdicts.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(forged, ensure_ascii=False) + "\n")
    assert "PFD:1" not in task.recorded()
    assert task.refused() == 0


def test_seen_evidence_is_for_pages_and_pictures_only(work: Path) -> None:
    refused, problems = Task().check(verdict("PASS", {"need": "有受控章", "result": "met", "evidence": [{**cite("流程!A2", "受控"), "seen": True}]}))
    assert refused is None and "所见类证据" in problems[0]


def test_what_was_seen_on_a_page_with_text_is_still_on_record_when_read_again(work: Path) -> None:
    import fitz

    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "Control Plan")
    page.draw_circle((16, 16), 8, color=(1, 0, 0))
    document.save(work / "files" / "02.pdf")
    (work / "files.json").write_text(json.dumps([{"name": "01.xlsx", "path": "files/01.xlsx"}, {"name": "02.pdf", "path": "files/02.pdf"}]), encoding="utf-8")
    task = Task()
    stamp = {"file": "02.pdf", "where": "page:1", "quote": "左上角红圈", "seen": True}
    signed = verdict("PASS", {"need": "有红圈", "result": "met", "evidence": [stamp]})
    assert tools.main(["page", "02.pdf", "1"]) == 0
    assert task.check(signed)[0] is None  # text extraction is not an image
    assert tools.main(["render", "02.pdf", "--page", "1", "--clip", "A1"]) == 0
    assert task.check(signed)[0] is None  # a crop is not a full-page sighting
    stamp["clip"] = "J10"
    assert task.check(signed)[0] is None
    stamp["clip"] = "A1"
    assert task.record(signed) == [("PFD:1", [])]
    point = task.recorded()["PFD:1"]["points"][0]
    evidence = task.exchange_point(point)["evidence"][0]
    assert evidence["verified"] == "seen" and evidence["source"]["kind"] == "visual"
    locator = json.loads(evidence["source"]["locator"])
    assert locator["kind"] == "pdf_page" and locator["page"] == 1 and locator["region"] == pytest.approx([0, 0, 59.5, 84.2])
    assert task.looked("02.pdf", "page:1", visual=True) is not None
    assert tools.main(["render", "02.pdf", "--page", "1"]) == 0
    assert task.looked("02.pdf", "page:1", visual=True) is None


def test_each_word_of_one_search_counts_as_searched_but_not_as_proof_of_absence(work: Path) -> None:
    assert tools.main(["find", "01.xlsx", "返工", "报废"]) == 0
    absent = verdict(
        "NG",
        {
            "need": "有异常处理节点",
            "result": "unmet",
            "why": "没有",
            "fix": "在流程表里加上异常处理节点",
            "searched": [{"file": "01.xlsx", "where": "find:返工"}, {"file": "01.xlsx", "where": "find:报废"}],
        },
    )
    task = Task()
    assert task.looked("01.xlsx", "find:报废") is None
    assert task.check(absent)[0] is None
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 0
    absent["points"][0]["searched"].append({"file": "01.xlsx", "where": "流程!*"})
    accepted, _ = task.check(absent)
    assert accepted and accepted["points"][0]["basis"] == "absence"
    searched = task.exchange_point(accepted["points"][0])["searched"]
    assert "source" not in searched[0]  # a keyword is not an original coordinate
    scope = json.loads(searched[-1]["source"]["locator"])
    assert (scope["kind"], scope["sheet"], scope["start"], scope["end"]) == ("xlsx_range", "流程", "A1", "B3")


def test_a_search_of_one_sheet_is_not_a_search_of_the_file(work: Path) -> None:
    assert tools.main(["find", "01.xlsx", "返工", "--sheet", "流程"]) == 0
    absent = verdict("NG", {"need": "有异常处理节点", "result": "unmet", "why": "没有", "fix": "在流程表里加上异常处理节点", "searched": [{"file": "01.xlsx", "where": "find:返工"}]})
    assert Task().check(absent)[0] is None


def test_a_picture_a_few_pixels_across_is_enlarged_before_the_model_sees_it(tmp_path: Path) -> None:
    from auditor.originals import SMALLEST, _save
    from PIL import Image

    _save(Image.new("RGB", (13, 37), "white"), tmp_path / "tick.png")
    with Image.open(tmp_path / "tick.png") as made:
        assert min(made.size) >= SMALLEST and made.height > made.width


def test_the_same_block_of_every_sheet_is_read_at_once_and_counts_as_read(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from openpyxl import load_workbook

    book = load_workbook(work / "files" / "01.xlsx")
    for name, value in (("甲", 1.7), ("乙", 1.2)):
        sheet = book.create_sheet(name)
        sheet["T72"] = value
    book.save(work / "files" / "01.xlsx")
    assert tools.main(["cells", "01.xlsx", "--sheet", "*", "--range", "T72", "A1"]) == 0
    read = capsys.readouterr().out
    assert "「甲」T72:T72　T72=1.7" in read and "「乙」T72:T72　T72=1.2" in read and "「流程」A1:A1　A1=工序" in read
    low = verdict("NG", {"need": "各表能力指数达标", "result": "unmet", "fix": "乙表的能力指数改进到达标后重新提交", "evidence": [{"file": "01.xlsx", "where": "乙!T72", "quote": "1.2"}]})
    assert Task().check(low)[0] is not None


def test_parsed_cells_are_kept_for_the_next_look_and_dropped_when_the_original_changes(work: Path) -> None:
    from auditor.originals import Original
    from openpyxl import load_workbook

    assert Original(work / "files" / "01.xlsx", work / "cache").sheet("流程").text(2, 1) == "气密"
    assert list((work / "cache").rglob("cells-*.pickle"))
    assert Original(work / "files" / "01.xlsx", work / "cache").sheet("流程").text(2, 1) == "气密"
    book = load_workbook(work / "files" / "01.xlsx")
    book["流程"]["A2"] = "清洗"
    book.save(work / "files" / "01.xlsx")
    assert Original(work / "files" / "01.xlsx", work / "cache").sheet("流程").text(2, 1) == "清洗"


def test_a_picture_is_shown_in_the_cell_it_sits_on(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image as Placed
    from PIL import Image

    Image.new("RGB", (120, 120), "white").save(work / "mark.png")
    book = load_workbook(work / "files" / "01.xlsx")
    book["流程"].add_image(Placed(work / "mark.png"), "C3")
    book.save(work / "files" / "01.xlsx")
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程", "--range", "A3:C3"]) == 0
    assert "C3=〔图 " in capsys.readouterr().out


def test_a_check_box_is_shown_ticked_in_the_cell_it_sits_on(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import zipfile

    vml = (
        '<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:x="urn:schemas-microsoft-com:office:excel">'
        '<v:shape id="s1" o:spid="_x0000_s1025"><v:textbox><div>首次提交</div></v:textbox>'
        '<x:ClientData ObjectType="Checkbox"><x:Anchor>2, 0, 2, 0, 3, 0, 3, 0</x:Anchor><x:Checked>1</x:Checked></x:ClientData></v:shape>'
        '<v:shape id="s2" o:spid="_x0000_s1026"><x:ClientData ObjectType="Checkbox"><x:Anchor>2, 0, 1, 0, 3, 0, 2, 0</x:Anchor></x:ClientData></v:shape></xml>'
    )
    rels = (
        '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rIdV" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing" Target="../drawings/vmlDrawing1.vml"/>'
        "</Relationships>"
    )
    source = work / "files" / "01.xlsx"
    with zipfile.ZipFile(source) as old:
        parts = {name: old.read(name) for name in old.namelist()}
    parts["xl/drawings/vmlDrawing1.vml"] = vml.encode()
    parts["xl/worksheets/_rels/sheet1.xml.rels"] = rels.encode()
    with zipfile.ZipFile(source, "w") as new:
        for name, content in parts.items():
            new.writestr(name, content)
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程", "--range", "A1:C3"]) == 0
    out = capsys.readouterr().out
    assert "C3=〔复选框：已勾，首次提交〕" in out
    assert "C2=〔复选框：未勾〕" in out
    assert Task(work).citation(cite("流程!C3", "〔复选框：已勾")) == {"file": "01.xlsx", "where": "流程!C3", "quote": "〔复选框：已勾", "verified": "text"}
    assert isinstance(Task(work).citation(cite("流程!C2", "〔复选框：已勾")), str)


def test_in_the_closing_turn_nothing_more_is_read_but_a_verdict_is_taken(work: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 0
    monkeypatch.setenv("AUDIT_CLOSING", "1")
    assert tools.main(["cells", "01.xlsx", "--sheet", "流程"]) == 1
    assert "时间到了" in capsys.readouterr().out
    (work / "v.json").write_text(json.dumps(verdict("PASS", {"need": "有气密工序", "result": "met", "evidence": [cite("流程!A2", "气密")]}), ensure_ascii=False), encoding="utf-8")
    assert tools.main(["submit", "v.json"]) == 0
    assert Task().recorded()["PFD:1"]["status"] == "PASS"


def test_independent_evidence_uses_native_positions_and_the_original_digest(work: Path) -> None:
    import hashlib

    task = Task()
    accepted, _ = task.check(verdict("PASS", {"need": "有读数", "result": "met", "evidence": [cite("流程!B2", "0")]}))
    assert accepted
    point = task.exchange_point(accepted["points"][0])
    (evidence,) = point["evidence"]
    assert evidence["source"]["kind"] == "structure" and evidence["source"]["excerpt"] == "0"
    assert json.loads(evidence["source"]["locator"]) == {"kind": "xlsx_cell", "sheet": "流程", "cell": "B2", "source_sha256": hashlib.sha256((work / "files" / "01.xlsx").read_bytes()).hexdigest()}
    # The independent witness is not an instruction to alter B2, nor a product file-version ID.
    assert "action" not in point and "file_version_id" not in evidence


def test_declaring_a_range_outside_the_sheet_does_not_prove_absence(work: Path) -> None:
    assert Task().looked("01.xlsx", "流程!X999:Z1000") is not None


def test_reading_only_the_last_raw_pdf_slice_does_not_prove_full_page_coverage(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fitz

    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Proof is not at the end")
    doc.save(work / "files" / "02.pdf")
    (work / "files.json").write_text(json.dumps([{"name": "02.pdf", "path": "files/02.pdf"}]))
    monkeypatch.setattr(tools, "BUDGET", 10)
    assert tools.main(["page", "02.pdf", "1", "--raw", "--offset", "20"]) == 0
    assert Task().looked("02.pdf", "page:1") is not None
    for offset in ["0", "10"]:
        assert tools.main(["page", "02.pdf", "1", "--raw", "--offset", offset]) == 0
    assert Task().looked("02.pdf", "page:1") is None
