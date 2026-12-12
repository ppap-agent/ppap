"""Line merging keeps the drawing order and the coordinates used for PDF evidence."""

from documents.table.linegrid import Line, LineGridReconstructor


def test_axis_shift_finishes_the_pass_before_revisiting_earlier_lines():
    grid = LineGridReconstructor()
    grid.merge_tolerance = 1.0
    lines = [Line(0, y, 10, y, True) for y in (0.75, 2.25, 1.75, 2.0)]
    # 0.75 → 1.25 → 1.625, then revisit 2.25 on the next pass.
    assert grid._merge_overlapping_lines(lines) == [Line(0, 1.9375, 10, 1.9375, True)]


def test_separate_columns_do_not_require_pairwise_overlap_checks(monkeypatch):
    grid = LineGridReconstructor()
    lines = [Line(x, 0, x, 100, False) for x in range(1000)]
    checks = 0
    overlaps = Line.overlaps_with

    def counted(*args):
        nonlocal checks
        checks += 1
        return overlaps(*args)

    monkeypatch.setattr(Line, "overlaps_with", counted)
    assert grid._merge_overlapping_lines(lines) == lines
    assert checks <= 2 * len(lines)
