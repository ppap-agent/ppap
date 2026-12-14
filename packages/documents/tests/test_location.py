import pytest
from documents.location import cell_key, compact_cells, file_places, location_label, page_span, place_label


@pytest.mark.parametrize(
    ("locator", "label"),
    [
        ({"kind": "xlsx_cell", "sheet": "控制计划", "cell": "B12"}, "工作表「控制计划」B12"),
        ({"kind": "xlsx_range", "sheet": "控制计划", "start": "A1", "end": "C3"}, "工作表「控制计划」A1:C3"),
        ({"kind": "pdf_block", "page": 2, "block": 4}, "第 2 页"),
        ({"kind": "pdf_cell", "page": 3, "row": 12, "column": 4}, "第 3 页"),
        ({"kind": "pdf_page", "page": 4, "region": [None, 10.5, None, 80.25]}, "第 4 页"),
        ({"kind": "docx_paragraph", "paragraph": 7}, "第 7 段"),
        ({"kind": "docx_cell", "table": 1, "row": 3, "column": 2}, "第 1 个表格第 3 行第 2 列"),
    ],
)
def test_every_public_location_reads_as_one_sentence(locator, label):
    assert location_label(locator) == label


def test_an_unknown_location_has_no_wording():
    with pytest.raises(ValueError, match="location_unavailable"):
        location_label({"kind": "published_clause"})


def test_a_cell_reference_reads_the_same_with_or_without_dollars_and_columns_count_as_numbers():
    assert cell_key("$D$12") == cell_key("D12") == (12, 4) and cell_key("B3") < cell_key("AA3")
    assert cell_key("D12:E14") is None


def test_cells_side_by_side_with_the_same_rows_are_one_block():
    columns = [f"{column}{row}" for column in "ABCDE" for row in range(6, 11)]
    assert compact_cells(columns) == ["A6:E10"]
    block = [f"{column}{row}" for column in "JK" for row in range(422, 426)] + [f"{column}{row}" for column in "BCDEFGHI" for row in range(423, 426)]
    # In reading order by each block's first cell.
    assert compact_cells(block) == ["J422:K425", "B423:I425"]
    # Three in a row across one row are a block too; two stay two cells; a ragged block keeps what is not square apart.
    assert compact_cells(["B4", "C4", "D4"]) == ["B4:D4"] and compact_cells(["B4", "C4"]) == ["B4", "C4"]
    assert compact_cells(["A1", "A2", "A3", "B1", "B2"]) == ["A1:A3", "B1", "B2"]


def test_pages_in_a_row_read_as_a_span_from_three_on():
    assert page_span([5, 1, 2, 3, 3]) == "第 1～3、5 页"
    assert page_span([7, 8]) == "第 7、8 页"


def test_one_files_places_name_each_sheet_once_and_each_place_once():
    sheet = [{"kind": "xlsx_cell", "sheet": "CP", "cell": cell} for cell in ("D12", "C3", "$D$12")]
    assert file_places([*sheet, {"kind": "xlsx_cell", "sheet": "封面", "cell": "A1"}]) == "工作表「CP」C3、D12、工作表「封面」A1"
    pages = [{"kind": "pdf_block", "page": page, "block": 1} for page in (4, 2, 3, 2)] + [{"kind": "pdf_cell", "page": 9, "row": 1, "column": 1}]
    assert file_places(pages) == "第 2～4、9 页"
    whole = {"kind": "file_version"}
    # The opinion names the whole file; the reports name the original as everywhere else they show a location.
    assert file_places([whole, whole]) == "整份文件" and file_places([whole], label=location_label) == "原件"
    assert file_places([{"kind": "docx_paragraph", "paragraph": 3}, {"kind": "docx_paragraph", "paragraph": 3}], label=location_label) == "第 3 段"
    # A locator that names no place is left out rather than guessed.
    assert file_places([{"kind": "pdf_page"}, {"kind": "unknown"}]) == ""
    assert place_label({"kind": "pdf_page", "page": "x"}) is None and place_label(None) is None
