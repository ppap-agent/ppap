"""Control-plan counterexamples remain scoped to the same original, operation and comparison operand."""

import json

from audit.checkers.uaes.U08 import checker
from audit.contracts import AuditInput, GroupContextInput
from openpyxl import Workbook

PART = ("零件号", "EX-52")
OP = ("工序名称/操作描述", "评价/测量技术")
PG = ("Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "其他")


def submit(path, sheet, rows):
    book = Workbook()
    ws = book.active
    ws.title = sheet
    for row in rows:
        ws.append(row)
    book.save(path)
    book.close()
    return path


def purchase(path, *requirements):
    submit(path, "PGQP1", [PART, PG, *requirements])
    peer = AuditInput(audit_id="purchased-plan", file_url=str(path))
    return GroupContextInput(by_doc_type={"E12": [peer]}, by_audit_id={peer.audit_id: peer})


def spans(point, version):
    out = []
    for source in point.sources:
        loc = json.loads(source.locator)
        if loc["file_version_id"] == version:
            out.append((loc.get("cell", loc.get("start")), loc.get("cell", loc.get("end"))))
    return out


def test_only_outgoing_scope_proves_the_gap_and_each_repair_removes_just_that_item(tmp_path):
    target = tmp_path / "supplier.xlsx"
    group = purchase(tmp_path / "requirements.xlsx", ("厚度", "12±0.2", "量规"), ("孔径", "20±0.1", "量规"))

    def run(*outgoing):
        # Another operation contains all required dimensions; none of its rows belong in the gap's searched window.
        submit(target, "控制计划", [PART, (*OP, "产品特性", "规格/描述"), ("车削", "量规", "厚度", "12±0.2"), ("车削", "量规", "孔径", "20±0.1"), *[("出货检验", "量规", *item) for item in outgoing]])
        return checker.clause_9(target, group)

    first = run(("距离", "8±0.1"))
    assert first.status == "NG" and first.diagnostic_complete
    assert len(first.diagnostic_points) == 2
    for index, point in enumerate(first.diagnostic_points, 3):
        assert spans(point, "purchased-plan") == [(f"A{index}", f"A{index}"), (f"B{index}", f"B{index}")]
        assert spans(point, target.name) == [("A5", "D5")]
        assert all(source in first.evidence.sources for source in point.sources)
    second = run(("厚度", "12±0.2"))
    assert [p.point_id for p in second.diagnostic_points] == [first.diagnostic_points[1].point_id]
    final = run(("厚度", "12±0.2"), ("孔径", "20±0.1"))
    assert final.status == "PASS" and not final.diagnostic_points


def test_sample_capacity_and_frequency_keep_distinct_actual_cells_and_survive_independent_repairs(tmp_path):
    target = tmp_path / "supplier.xlsx"
    group = purchase(tmp_path / "purchased.xlsx", ("孔径", "20±0.1", "量规", "3件 每2小时"))

    def run(size, frequency):
        submit(target, "控制计划", [PART, (*OP, "产品特性", "规格/描述", "样本容量", "频率"), ("切削", "量规", "孔径", "20±0.1", size, frequency)])
        return checker.clause_13(target, group)

    first = run("2件", "每4小时")
    assert first.status == "NG" and first.diagnostic_complete
    volume, period = first.diagnostic_points
    for point in (volume, period):
        # The requirement names the PGQP1 characteristic and tolerance, so their cells are sources too.
        assert spans(point, "purchased-plan") == [("A3", "A3"), ("B3", "B3"), ("D3", "D3")]
    assert spans(volume, target.name) == [("E3", "E3")]
    assert spans(period, target.name) == [("F3", "F3")]
    mixed = run("2件/腔", "每4小时")
    assert mixed.status == "NG" and {p.kind for p in mixed.diagnostic_points} == {"condition_failed", "unread"}
    assert spans(next(p for p in mixed.diagnostic_points if p.kind == "unread"), target.name) == [("E3", "E3")]
    # The interval failed but the volume was not compared: the listed repair is not the whole of it.
    assert not mixed.diagnostic_complete
    unchecked_interval = run("2件", "每班")
    assert unchecked_interval.status == "NG" and not unchecked_interval.diagnostic_complete
    corrected_volume = run("3件", "每4小时")
    assert [p.point_id for p in corrected_volume.diagnostic_points] == [period.point_id]
    incomparables = run("3件", "每班")
    assert incomparables.status == "UNABLE" and not any(p.kind == "condition_failed" for p in incomparables.diagnostic_points)
    final = run("3件", "每小时")
    assert final.status == "PASS" and not final.diagnostic_points


def test_sampling_points_quote_the_frequency_and_stay_apart_under_a_merged_requirement(tmp_path):
    target = tmp_path / "supplier.xlsx"
    requirements = tmp_path / "requirements.xlsx"
    group = purchase(requirements, ("壁厚", "12±0.2", "量规", "3件 每2小时"), ("外径", "30±0.1", "量规", None))
    book = __import__("openpyxl").load_workbook(requirements)
    book.active.merge_cells("D3:D4")
    book.save(requirements)
    book.close()

    def run(*sampling):
        rows = [("成形", "量规", name, spec, *pair) for (name, spec), pair in zip((("壁厚", "12±0.2"), ("外径", "30±0.1")), sampling, strict=True)]
        submit(target, "控制计划", [PART, (*OP, "产品特性", "规格/描述", "样本容量", "频率"), *rows])
        return checker.clause_13(target, group)

    # Both characteristics fail the same requirement written once in the merged cell: still two points.
    both = run(("1件", "每2小时"), ("1件", "每2小时"))
    assert both.status == "NG"
    assert [p.requirement[:3] for p in both.diagnostic_points] == ["“壁厚", "“外径"]
    assert len({p.point_id for p in both.diagnostic_points}) == 2
    # The interval is compared by conversion, but the observation repeats what the original says.
    converted = run(("3件", "3次/8h"), ("3件", "每2小时"))
    assert converted.status == "NG"
    assert [p.observation for p in converted.diagnostic_points] == ["频率写“3次/8h”"]


def test_resource_alternatives_are_not_independent_edit_instructions(tmp_path):
    target = tmp_path / "resources.xlsx"
    submit(target, "控制计划", [(*OP, "设备/工装"), ("自动磨削", "量规", "/")])
    failed = checker.clause_1(target)
    assert failed.status == "NG" and len(failed.diagnostic_points) == 1
    point = failed.diagnostic_points[0]
    assert point.kind == "condition_failed"
    assert ("C2", "C2") in spans(point, target.name)
    submit(target, "控制计划", [(*OP, "设备/工装"), ("自动磨削", "量规", "数控磨床")])
    passed = checker.clause_1(target)
    assert passed.status == "PASS" and passed.diagnostic_points == ()


def test_observations_state_only_what_was_compared(tmp_path):
    target = tmp_path / "supplier.xlsx"
    group = purchase(tmp_path / "requirements.xlsx", ("直径", "Φ10±0.1", "量规"))
    # Name and a reworded tolerance in one cell are not compared: the observation does not deny such a row.
    submit(target, "控制计划", [PART, (*OP, "产品特性", "规格/描述"), ("出货检验", "量规", "直径 Φ10+0.1/-0.1", "")])
    outgoing = checker.clause_9(target, group)
    assert outgoing.status == "NG"
    assert [p.observation for p in outgoing.diagnostic_points] == ["出货检验工序中未见特性名单独写作“直径”、且公差与“Φ10±0.1”相同的行"]
    # An unregistered heading of the same kind is not looked for: only the headings searched are named.
    submit(target, "控制计划", [(*OP, "设备名称"), ("自动磨削", "量规", "磨床")])
    resources = checker.clause_1(target)
    assert resources.status == "NG"
    assert "没有" not in resources.diagnostic_points[0].observation and "恰为“设备工装”" in resources.diagnostic_points[0].observation
