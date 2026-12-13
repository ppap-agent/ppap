"""Leaves cannot import cross-company implementations or engine facade; company implementations stay isolated."""

import ast

import pytest
from audit.checker_lib.imports import company_import_violations, import_violations

REJECTED = [
    ("import audit.checkers.uaes.U08", "audit.checkers.uaes.U08"),
    ("from audit.checkers.li.L01 import checker", "audit.checkers.li.L01"),
    ("from audit import checkers", "audit.checkers"),
    ("import audit.checker_lib.nio.proof_shard_c", "audit.checker_lib.nio.proof_shard_c"),
    ("import audit.engine as old", "audit.engine"),
    ("from audit import engine as old", "audit.engine"),
    ("import importlib\nold = importlib.import_module('audit.checker_lib.uaes.native')", "audit.checker_lib.uaes.native"),
    ("old = __import__('audit.engine')", "audit.engine"),
    ("from importlib import import_module\nname = 'audit.checker_lib.excel'\nimport_module(name)", "non_literal_import"),
]

ALLOWED = [
    "from audit.checker_lib.excel import load_workbook",
    "# import audit.engine.checkers.visual_facts",
    "from audit.tools.carrier_proofs import ColumnLayout",
]


@pytest.mark.parametrize(("source", "violation"), REJECTED)
def test_import_lint_rejects(source, violation):
    assert any(problem.endswith(": " + violation) for problem in import_violations(ast.parse(source)))


@pytest.mark.parametrize("source", ALLOWED)
def test_import_lint_allows(source):
    assert import_violations(ast.parse(source)) == ()


COMPANY_REJECTED = [
    ("audit.checker_lib.uaes", "from audit.checker_lib.nio.proof_shard_c import open_carrier_workbook", "audit.checker_lib.nio.proof_shard_c"),
    ("audit.checker_lib.uaes", "import audit.checker_lib.li.proof_shard_a", "audit.checker_lib.li.proof_shard_a"),
    ("audit.checker_lib.uaes", "from audit.checker_lib import nio", "audit.checker_lib.nio"),
    ("audit.checker_lib.uaes", "from ..nio.cross_file_extractors import normalize_key", "audit.checker_lib.nio.cross_file_extractors"),
    ("audit.checker_lib.uaes.resources", "from ...li import proof_shard_a", "audit.checker_lib.li"),
    ("audit.checker_lib.nio", "from importlib import import_module\nimport_module('audit.checker_lib.uaes.native')", "audit.checker_lib.uaes.native"),
    ("audit.checker_lib.li", "from audit.checkers.li.L01 import checker", "audit.checkers.li.L01"),
    ("audit.checker_lib", "from audit.checker_lib.nio.cross_file_extractors import normalize_key", "audit.checker_lib.nio.cross_file_extractors"),
    ("audit.checker_lib", "from . import uaes", "audit.checker_lib.uaes"),
]

COMPANY_ALLOWED = [
    ("audit.checker_lib.nio", "from .cross_file_extractors import normalize_key"),
    ("audit.checker_lib.nio", "from audit.checker_lib.nio.control_plan_shared import CONTROL_PLAN_FIELD_ALIASES"),
    ("audit.checker_lib.uaes.resources", "from .. import excel"),
    ("audit.checker_lib.li", "from audit.engine.rule_engine import RuleContext"),
    ("audit.checker_lib.li", "from audit.contracts import AuditInput\nfrom documents.excel import load_excel_workbook\nfrom openpyxl import Workbook"),
    ("audit.checker_lib", "from audit.checker_lib.excel import load_workbook"),
]


@pytest.mark.parametrize(("package", "source", "violation"), COMPANY_REJECTED)
def test_company_import_lint_rejects(package, source, violation):
    assert any(problem.endswith(": " + violation) for problem in company_import_violations(ast.parse(source), package))


@pytest.mark.parametrize(("package", "source"), COMPANY_ALLOWED)
def test_company_import_lint_allows(package, source):
    assert company_import_violations(ast.parse(source), package) == ()
