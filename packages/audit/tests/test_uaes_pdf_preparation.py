"""Native PDF continuation pages reach the XLSX reader with original provenance."""

import fitz
import pytest
from audit.checker_lib.uaes.control_plan import UaesControlPlan
from audit.contracts import AuditInput, RuleInput


# None: the resource cell holds only a drawn circle, which converts to an empty cell.
@pytest.mark.parametrize("last_resource,expected", [("设备2", "PASS"), ("", "NG"), (None, "UNABLE")])
def test_uaes_reads_all_native_pdf_continuation_pages(tmp_path, last_resource, expected):
    path = tmp_path / "control-plan.pdf"
    with fitz.open() as document:
        for index, resource in enumerate(("设备1", last_resource)):
            page = document.new_page(width=500, height=220)
            for top in (20, 60, 100, 160):
                page.draw_line((20, top), (480, top))
            for left in (20, 480):
                page.draw_line((left, 20), (left, 160))
            for left in (170, 320):
                page.draw_line((left, 60), (left, 160))
            cells = (
                (40, 45, "Control Plan"),
                (30, 85, "工序名称/操作描述"),
                (180, 85, "设备/工装"),
                (330, 85, "评价/测量技术"),
                (30, 130, f"工序{index + 1}"),
                (180, 130, resource),
                (330, 130, "目视"),
            )
            for x, y, text in cells:
                if text:
                    page.insert_text((x, y), text, fontname="china-s", fontsize=11)
            if resource is None:
                page.draw_circle((240, 130), 10)
        document.save(path)
    original = path.read_bytes()
    agent = UaesControlPlan(AuditInput(audit_id="frozen-pdf-version", file_url=str(path)), RuleInput(rule_id="uaes-cp"))
    result = agent.check([name for name, _ in agent.declared_rules()].index("rule_1"))
    assert result.status == expected, result.suggestions
    if expected == "NG":
        # The blank operation is on the continuation page, not the first.
        assert "工序2" in result.suggestions and "工序1" not in result.suggestions
    assert path.read_bytes() == original
    assert result.evidence.source_format == "pdf"
    assert result.evidence.prepared_format == "xlsx"
    assert {source.locator for source in result.evidence.sources} >= {"file:frozen-pdf-version;page:1", "file:frozen-pdf-version;page:2"}


def test_pages_repeating_one_header_row_continue_one_table_after_a_different_form(tmp_path):
    from audit.checker_lib.uaes.native import NativeFacts

    path = tmp_path / "cover-and-plan.pdf"
    pages = ((("封面", ""), ("零件号", "F01")), (("工序名称", "生产资源"), ("工序1", "设备1")), (("工序名称", "生产资源"), ("工序2", "设备2")))
    with fitz.open() as document:
        for rows in pages:
            page = document.new_page(width=400, height=220)
            for top in (20, 60, 100):
                page.draw_line((20, top), (380, top))
            for left in (20, 200, 380):
                page.draw_line((left, 20), (left, 100))
            for row, values in enumerate(rows):
                for column, text in enumerate(values):
                    if text:
                        page.insert_text((40 + 180 * column, 45 + 40 * row), text, fontname="china-s", fontsize=11)
        document.save(path)
    cover, plan = NativeFacts(str(path), "v", lambda *args, **kwargs: None).data["tables"]
    assert {address: cell["source"]["page"] for address, cell in cover["cells"].items()} == dict.fromkeys(("A1", "A2", "B1", "B2"), 1)
    assert [(plan["cells"][f"A{row}"]["value"], plan["cells"][f"B{row}"]["value"], plan["cells"][f"B{row}"]["source"]["page"]) for row in (2, 3)] == [("工序1", "设备1", 2), ("工序2", "设备2", 3)]
