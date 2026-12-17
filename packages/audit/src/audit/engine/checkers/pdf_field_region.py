"""Page geometry for labelled form regions.

Shared by the Excel whole-field reader and historical v4 visual facts.
Field names select a clip. They do not decide PASS, NG, or UNABLE.
"""

from __future__ import annotations

import fitz
from documents.files.printed import PrintedPage

DISPOSITION_FIELDS = frozenset({"disposition_visible", "approved_checked", "conditional_checked", "rejected_checked"})


def _pdf_section(page, view, starts, stops):
    anchors = [box for label in starts for box in view.search(label)]
    if not anchors:
        return page.rect
    # Translations on the same heading form one anchor. Distinct headings on
    # one page retain the whole page rather than dropping a business form.
    if max(box.y0 for box in anchors) - min(box.y0 for box in anchors) > max(box.height for box in anchors) * 2:
        return page.rect
    anchor = fitz.Rect(anchors[0])
    for box in anchors[1:]:
        anchor |= box
    ends = [box.y0 for label in stops for box in view.search(label) if box.y0 > anchor.y1]
    if not ends:
        return page.rect
    return fitz.Rect(max(0, anchor.x0 - 12), max(0, anchor.y0 - 8), page.rect.x1, min(ends) - 2)


def pdf_field_region(page, fields, *, view: PrintedPage | None = None):
    requested = set(fields or ())
    primary = page.rect
    view = view or PrintedPage(page)
    if requested and requested.issubset({"submission_any_checked", "submission_other_present"}):
        primary = _pdf_section(page, view, ("提交原因", "REASON FOR SUBMISSION"), ("提交结果", "SUBMISSION RESULTS", "供方声明", "DECLARATION"))
    elif requested and requested.issubset({"dimensional_checked", "appearance_checked", "material_functional_checked", "statistical_checked", "requirements_yes_checked"}):
        primary = _pdf_section(page, view, ("提交结果", "SUBMISSION RESULTS"), ("供方声明", "DECLARATION", "解释/说明", "EXPLANATION/COMMENTS", "经授权的供方代表签字"))
    elif requested and requested.issubset({"approval_date", "comments_present"}):
        anchors = view.search("认可情况")
        if len(anchors) == 1:
            anchor = anchors[0]
            primary = fitz.Rect(max(0, anchor.x0 - 12), max(0, anchor.y0 - 8), page.rect.x1, page.rect.y1)
    elif requested and requested.issubset({"authorized_signature_present"}):
        anchors = view.search("经授权的供方代表签字")
        if anchors:
            anchor = anchors[0]
            dates = [box for box in view.search("日期") if box.x0 > anchor.x1 and abs(box.y0 - anchor.y0) < anchor.height * 2]
            right = min((box.x0 for box in dates), default=page.rect.x1)
            primary = fitz.Rect(max(0, anchor.x0 - 4), max(0, anchor.y0 - anchor.height), right, min(page.rect.y1, anchor.y1 + anchor.height * 0.6))
    elif requested and requested.issubset(DISPOSITION_FIELDS):
        anchors = view.search("认可情况")
        if anchors:
            anchor = anchors[0]
            primary = fitz.Rect(max(0, anchor.x0 - 8), max(0, anchor.y0 - anchor.height * 2), page.rect.x1, min(page.rect.y1, anchor.y1 + anchor.height * 2))
    elif requested == {"authorization_company_stamp_present"}:
        anchors = view.search("公司名称")
        if anchors:
            anchor = anchors[-1]
            statements = [box.y0 for box in view.search("特此声明") if box.y0 < anchor.y0]
            top = max(statements, default=anchor.y0 - anchor.height * 12)
            primary = fitz.Rect(max(0, anchor.x0 - 12), max(0, top), page.rect.x1, page.rect.y1)
    elif requested and requested.issubset({"psw_stamp_present", "psw_stamp_ending_text"}):
        anchors = view.search("公司名称")
        # Repeated labels can come from instructions, not the seal field.
        # Preserve page coverage when one complete field cannot be located.
        if len(anchors) == 1:
            anchor = anchors[0]
            following = [box.y0 for label in ("认可情况", "仅供理想使用") for box in view.search(label) if box.y0 > anchor.y1]
            bottom = min(following, default=page.rect.y1) - 2
            primary = fitz.Rect(max(0, anchor.x0 - 8), max(0, anchor.y0 - 8), page.rect.x1, bottom)
    return primary


def empty_signature_image_region(page: fitz.Page) -> fitz.Rect | None:
    """Prove that the labelled signature field has no graphic. Printed text is not a signature image."""
    view = PrintedPage(page)
    anchors = view.search("经授权的供方代表签字")
    if len(anchors) != 1:
        return None
    anchor = anchors[0]
    stops = [box for box in view.search("日期") if box.x0 > anchor.x1 and abs(box.y0 - anchor.y0) < anchor.height * 2]
    if not stops:
        return None
    date_box = min(stops, key=lambda box: box.x0)
    field = pdf_field_region(page, {"authorized_signature_present"}, view=view)
    # The printed cells fix the row boundary. Without a grid, absence requires the full column band.
    band = fitz.Rect(0, 0, date_box.x0, page.rect.y1)
    baseline = None
    for table in page.find_tables().tables:
        row_cells = [fitz.Rect(cell) for cell in table.cells if cell and cell[1] <= anchor.y0 and cell[3] >= anchor.y1]
        if any(cell.contains(anchor.tl) for cell in row_cells) and any(cell.contains(date_box.tl) for cell in row_cells):
            label_cells = [cell for cell in row_cells if cell.intersects(anchor)]
            date_cell = next(cell for cell in row_cells if cell.contains(date_box.tl))
            row_bottom = max(cell.y1 for cell in label_cells)
            baseline = (max(cell.x1 for cell in label_cells), date_cell.x0, row_bottom)
            band = fitz.Rect(field.x0, min(cell.y0 for cell in row_cells), date_box.x0, max(cell.y1 for cell in row_cells)) | field
            break
    if any(fitz.Rect(image["bbox"]).intersects(band) for image in page.get_image_info()):
        return None
    if any(item.rect.intersects(band) for item in (*(page.annots() or ()), *(page.widgets() or ()))):
        return None
    for drawing in page.get_drawings():
        rect = fitz.Rect(drawing["rect"])
        stroke = (drawing.get("width") or 0) / 2
        if not (rect + (-stroke, -stroke, stroke, stroke)).intersects(band):
            continue
        if baseline and len(drawing["items"]) == 1 and drawing["items"][0][0] == "re" and drawing.get("fill") in ((0.0,), (0.0, 0.0, 0.0)):
            left, right, bottom = baseline
            # A printed underline spans the whole input slot at its ruled bottom edge.
            if rect.height <= 1 and max(abs(rect.x0 - left), abs(rect.x1 - right), abs(rect.y1 - bottom)) <= 1:
                continue
        white = (None, (1.0,), (1.0, 1.0, 1.0))
        if drawing.get("color") not in white or drawing.get("fill") not in white:
            return None
    return None if any(band.intersects(box) for box in view.obscured) else field
