"""PGQP1 (采购件质量计划) originals; aliases read from UAES corpus files."""

from collections.abc import Iterator

from audit.engine.rule_engine import Row, Section
from audit.engine.rule_engine.contracts import ColumnModel, SectionModel, SheetModel
from audit.tools.compare import compact, normalized_text_key

from . import PER_PAGE, STITCHED, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS

# PGQP1 (采购件质量计划): its 4. Important Character List, repeated per section (毛坯, 机加工).
DOCUMENT = (
    (SheetModel(canonical_name="PGQP1", include_keywords=("pgqp1",), match_mode="exact"),),
    (
        SectionModel(
            header_search_max_row=WHOLE_SHEET_ROWS,
            header_search_max_col=WHOLE_SHEET_COLS,
            canonical_name="重要特性区",
            sheet_name="PGQP1",
            header_anchors=("特性项目", "特殊特性", "测量设备"),
            header_hit=3,
            # Headings are bilingual with a line break: "Measuring Equipment\n测量设备".
            header_compact_match=True,
            row_anchors=("特性项目",),
            row_anchor_match="any",
            row_stop_on_first_blank=False,
            row_max_blank_streak=WHOLE_SHEET_ROWS,
            row_stop_markers=("5. Product Audit", "产品审核"),
        ),
    ),
    (
        ColumnModel(canonical_name="特性项目", section_name="重要特性区", aliases=("Items/项目",)),
        ColumnModel(canonical_name="特殊特性", section_name="重要特性区", aliases=("SC/特殊特性",)),
        ColumnModel(canonical_name="公差规格", section_name="重要特性区", aliases=("公差", "规格", "规格/公差", "特性及公差", "Specification", "Tolerance")),
        ColumnModel(canonical_name="测量设备", section_name="重要特性区", aliases=("Measuring Equipment\n测量设备",)),
    ),
)

PDF_SPECS = (STITCHED, PER_PAGE)


def characteristic_rows(section: Section, *, optional: tuple[str, ...] = (), row_anchors: tuple[str, ...] | None = None) -> Iterator[Row]:
    """Keep unnumbered detail. Only the original header pair and a demonstrated group restart are headings."""
    columns = section.columns("特性项目", "特殊特性", "测量设备", optional=optional)
    ws, header = section.resolved.ws, section.resolved.header_row
    serial = columns["特性项目"].header_col - 1

    def line(index: int) -> tuple[str, ...]:
        return tuple(text for value in section.ctx.ops.iter_effective_row_values(ws, index) if (text := compact(value)))

    top = line(header - 1) if header > 1 else ()
    labels = line(header)
    numbered = serial > 0 and any(normalized_text_key(ws.cell(i, serial).value) in {"序号", "itemno序号"} for i in range(max(1, header - 1), header + 1))
    for row in section.rows_from(columns, row_anchors=row_anchors, allow_unresolved_anchors=True):
        i = row.row_index
        if len(top) > 1 and line(i) == top and line(i + 1) == labels:
            continue
        if numbered and compact(row.observation("特性项目").value) in {"毛坯", "机加工"} and len(line(i)) == 1 and compact(ws.cell(i + 1, serial).value) in {"1", "1.0"}:
            continue
        yield row
