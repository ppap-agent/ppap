"""Dimension value parsing and the registered L01 workbook rules."""

from decimal import Decimal
from importlib import import_module

import pytest
from audit.engine.checkers.dimension_measurement_policy import (
    is_strict_ok_text,
    parse_quality_standard_range,
)
from audit.proofs import ScopeDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook


@pytest.mark.parametrize(
    ("standard", "expected"),
    [
        ("2×Φ10±0.5", (9.5, 10.5)),
        ("10（+0.5，-0.2）", (9.8, 10.5)),
        ("Φ14（0.2，0.1）", (14.1, 14.2)),
        ("10+0.5/-0.2", (9.8, 10.5)),
        ("10+0.5", (10.0, 10.5)),
        ("10/-0.2", (9.8, 10.0)),
        ("R2max", (0.0, 2.0)),
        ("5max", (0.0, 5.0)),
        ("Ra3.2", (0.0, 3.2)),
        ("≤0.5", (None, 0.5)),
        ("10min", (10.0, None)),
    ],
)
def test_existing_tolerance_notations(standard, expected):
    interval = parse_quality_standard_range(standard)
    assert interval is not None
    assert (interval.lower, interval.upper) == tuple(Decimal(str(v)) if v is not None else None for v in expected)


@pytest.mark.parametrize(
    ("standard", "measurement", "expected"),
    [("<5", 5, "5超出公差范围(-∞, 5)"), ("10min", 9, "9超出公差范围[10, +∞)"), ("10±0.5mm", "1.1cm", "11mm超出公差范围[9.5, 10.5]mm")],
)
def test_tolerance_failure_shows_comparison_bounds(tmp_path, standard, measurement, expected):
    result = _check_row(tmp_path, 3, standard, (measurement,))
    assert result.status == "NG"
    assert expected in result.suggestions
    assert standard in result.suggestions


def test_exact_tolerance_endpoints():
    assert parse_quality_standard_range("<0").accepts("-0.1")
    assert not parse_quality_standard_range("<5").accepts("5")
    assert parse_quality_standard_range("5max").accepts("5")
    assert parse_quality_standard_range("0.8±0.1").accepts("0.7")


@pytest.mark.parametrize(("value", "expected"), [("OK / 合格", True), ("ok", True), ("PASS", False), ("正确", False), ("OK/NG", False), (None, False)])
def test_qualitative_result_tokens_are_strict(value, expected):
    assert is_strict_ok_text(value) is expected


@pytest.mark.parametrize(
    ("rule_number", "standard", "measurements", "result", "method", "status"),
    [
        (3, "10±0.5", (9.5, 10.5), "OK", "卡尺", "PASS"),
        (3, "10±0.5", (9.49, 10), "OK", "卡尺", "NG"),
        (3, "10±0.5", (10, 10.51), "OK", "卡尺", "NG"),
        (3, "未给定", ("OK", "合格"), "OK", "检具", "PASS"),
        (3, "未给定", ("OK", "合格"), "OK", None, "NG"),
        (3, "10±0.5", ("10 mm",), "OK", "卡尺", "PASS"),
        (3, "10±0.5", ("符合检具",), "OK", "检具", "NG"),
        (5, "10±0.5", (10, "10.0"), "OK", "卡尺", "NG"),
        (5, "未给定", ("OK", "OK"), "OK", "通止规", "PASS"),
        (7, "10±0.5", (10, 10.1), "OK", "卡尺", "PASS"),
        (7, "未给定", ("符合检具",), "OK", "检具", "PASS"),
        (7, "未给定", ("OK", "合格"), "OK", "通 止 规", "PASS"),
        (7, "未给定", ("OK", "合格"), "OK", "卡尺", "NG"),
    ],
)
def test_l01_clauses_keep_tolerance_duplicate_and_qualitative_decisions(tmp_path, rule_number, standard, measurements, result, method, status):
    assert _check_row(tmp_path, rule_number, standard, measurements, result, method).status == status


def _check_row(tmp_path, rule_number, standard, measurements, result="OK", method="卡尺", unit=None):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "尺寸检验报告"
    sheet.append(["序号", "检查项目", "判定标准", "供方检查方法/检查工具", "检查数据", None, "判定结果", "单位"])
    sheet.append(["尺寸"])
    sheet.append([1, "直径", standard, method, *measurements, *([None] * (2 - len(measurements))), result, unit])
    path = tmp_path / "measurement-contract.xlsx"
    workbook.save(path)
    workbook.close()
    clause_fn = getattr(import_module("audit.checkers.li.L01.checker"), f"clause_{rule_number}")
    return clause_fn(Original("measurement-contract", path))


@pytest.mark.parametrize(
    ("standard", "measurements", "status"),
    [
        ("10±0.5", ("10 10.5",), "PASS"),
        ("10±1 mm", ("10 mm 11 mm",), "PASS"),
        ("10±1", ("10 12.5",), "NG"),
        ("位置度0.3", (0.2,), "PASS"),
        ("平面度0.05", (0.0987,), "NG"),
        ("Φ14（0.2，0.1）", (14.05,), "NG"),
        ("12.5±0.1", ("12.47/12.48\n12.49/12.50",), "PASS"),
        ("10", (10,), "NG"),  # The only row is nominal, so no tolerance was checked.
        ("未给定", (10,), "UNABLE"),
        ("等级2级", ("OK",), "PASS"),
        ("10±1", ("10 OK",), "NG"),
    ],
)
def test_tolerance_applies_to_every_token_in_the_original_cell(tmp_path, standard, measurements, status):
    assert _check_row(tmp_path, 3, standard, measurements).status == status


@pytest.mark.parametrize(
    ("standard", "measurement", "unit", "status"),
    [
        ("10±0.5", "1cm", "mm", "PASS"),
        ("10±0.5", "0.01m", "mm", "PASS"),
        ("10±0.5", "10kg", "mm", "NG"),
        ("10±0.5", "10furlong", "mm", "UNABLE"),
        ("10±0.5mm", "10kg", None, "NG"),
        ("10±0.5mm", 1, "cm", "PASS"),
        ("10±0.5mm", 1.1, "cm", "NG"),
        ("10±0.5mm", 1, "kg", "NG"),
        ("10±0.5mm", "10min", None, "NG"),
    ],
)
def test_tolerance_uses_units_from_this_row_and_standard(tmp_path, standard, measurement, unit, status):
    assert _check_row(tmp_path, 3, standard, (measurement,), unit=unit).status == status


@pytest.mark.parametrize(
    ("standard", "measurements", "result", "method", "status", "defect_cell", "gap_cell"),
    [
        ("10±1", (10,), "OK", '="卡尺"', "PASS", None, None),
        ("10±1", (12,), "OK", '="卡尺"', "NG", "E3", None),
        ("10±1", (12, "=10"), "OK", "卡尺", "NG", "E3", "F3"),
        ("10±1", (12,), '="OK"', "卡尺", "NG", "E3", "G3"),
        ("10", (10,), "PASS", "卡尺", "NG", "G3", None),
        ("未给定", (10,), "PASS", "卡尺", "NG", "G3", "C3"),
        ('="未给定"', ("OK",), "OK", "卡尺", "PASS", None, None),
        (None, ("OK",), "PASS", "卡尺", "NG", "G3", None),
        (None, ("OK",), "OK", '="卡尺"', "UNABLE", None, "D3"),
    ],
)
def test_tolerance_checks_independent_obligations_at_their_own_cells(tmp_path, standard, measurements, result, method, status, defect_cell, gap_cell):
    proof = _check_row(tmp_path, 3, standard, measurements, result, method).proof
    assert proof.status == status
    defects = {getattr(src.locator, "cell", None) for defect in proof.proof_points() if isinstance(defect, ScopeDefect) for src in defect.sources}
    gaps = {getattr(src.locator, "cell", None) for gap in proof.proof_points() if isinstance(gap, UnreadGap) for src in gap.sources}
    assert (defect_cell in defects) if defect_cell else not defects
    assert gaps == ({gap_cell} if gap_cell else set())


@pytest.mark.parametrize(
    ("measurements", "status"),
    [
        (("10/11", "10.00"), "NG"),
        (("10/11", "12.0"), "PASS"),
        ((10, "符合检具"), "PASS"),
        (("OK", "=10"), "PASS"),
        (("10/10", "=10"), "UNABLE"),
        (("1cm", "10mm"), "PASS"),
    ],
)
def test_duplicates_require_a_wholly_numeric_row(tmp_path, measurements, status):
    assert _check_row(tmp_path, 5, None, measurements).status == status


def test_unknown_sibling_unit_does_not_hide_an_independent_tolerance_failure(tmp_path):
    proof = _check_row(tmp_path, 3, "10±1 mm", ("12 mm", "10furlong")).proof
    assert proof.status == "NG"
    defect, gap = next(p for p in proof.proof_points() if isinstance(p, ScopeDefect)), next(p for p in proof.proof_points() if isinstance(p, UnreadGap))
    assert {s.locator.cell for s in defect.sources}.isdisjoint({"F3"})
    assert "E3" in {s.locator.cell for s in defect.sources}
    assert {s.locator.cell for s in gap.sources}.isdisjoint({"E3"})
    assert "F3" in {s.locator.cell for s in gap.sources}
