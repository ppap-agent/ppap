"""Immutable product-owned V4 rule inputs, independent of tenant custom rules.

``preset_rules.json`` is compiled from each customer's rule mainline and the leaf register
(``audit.customer_leaves``) by ``scripts/compile_preset_rules.py``; it ships with the package.
Extraction is not execution coverage. The Resolver must bind a source clause
explicitly before a Checker may produce a machine result for it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files


@dataclass(frozen=True)
class PresetClause:
    id: str
    source_number: str
    category: str
    text: str
    locator: str
    priority: str = "P0"
    type_of_rule: str = "text"
    severity: str | None = None


@dataclass(frozen=True)
class CustomerPreset:
    customer: str
    entry_id: str
    source_type: str
    level: str
    title: str
    source_path: str
    clauses: tuple[PresetClause, ...]


@lru_cache(maxsize=1)
def customer_presets() -> tuple[CustomerPreset, ...]:
    data = json.loads(files("audit").joinpath("preset_rules.json").read_text(encoding="utf-8"))
    return tuple(CustomerPreset(**{**row, "clauses": tuple(PresetClause(**clause) for clause in row["clauses"])}) for row in data)


def preset_rule(customer: object, entry_id: object) -> CustomerPreset:
    for rule in customer_presets():
        if rule.customer == customer and rule.entry_id == entry_id:
            return rule
    raise ValueError("unknown_customer_rule")


def preset_document_type(preset: CustomerPreset) -> str:
    from audit.kinds import PpapDocumentType as T

    types = {
        "T01": T.DIMENSION_MEASUREMENT_REPORT,
        # PRD §1.5: 蔚来's measurement report (01-2) is its own dictionary member; its rules still read as this type.
        "T01a": T.DIMENSION_MEASUREMENT_REPORT,
        "T02": T.DVP_R,
        "T03": T.DPVR,
        "T04": T.SUB_SUPPLIER_LIST,
        "T05": T.CHECKING_FIXTURE_APPROVAL_REPORT,
        "T06": T.TOOLING_APPROVAL_REPORT,
        "T07": T.MSA_REPORT,
        "T08": T.INITIAL_PROCESS_CAPACITY_STUDY,
        "T09": T.PROCESS_FLOW_CHART,
        "T10": T.PFMEA,
        "T11": T.CONTROL_PLAN,
        "T12": T.PROCESS_SPECIAL_CHARACTERISTIC_LIST,
        "T13": T.EQUIPMENT_LIST,
        "T14": T.PLANT_CAPACITY_EVALUATION_REPORT,
        "T15": T.XIR_ASSEMBLY_ISSUE_REPORT,
        "T16": T.ANNUAL_TEST_REQUIREMENTS,
        "T17": T.PSW,
    }
    legacy = types.get(preset.source_type)
    return legacy.get_type_name() if legacy else preset.source_type


def preset_severities(preset: CustomerPreset) -> dict[str, str]:
    """Clause → default severity (A/B/C) the clause carries in the customer's rule mainline (rule package v1.5, PRD §2.11 五).

    A clause without a level stays ungraded.
    """
    return {clause.id: clause.severity for clause in preset.clauses if clause.severity in {"A", "B", "C"}}


def preset_rule_body(customer: str, entry_id: str) -> dict:
    preset = preset_rule(customer, entry_id)
    severities = preset_severities(preset)
    return {
        "kind": "engine",
        "rule_profile": "v4",
        "type": preset_document_type(preset),
        "preset_key": preset.entry_id,
        "customers": [preset.customer],
        "models": [],
        "parts": [],
        "rules": [
            {
                "id": clause.id,
                "category": clause.category,
                "priority": clause.priority,
                "rule_to_check": clause.text,
                "type_of_rule": clause.type_of_rule,
                **({"severity": severities[clause.id]} if clause.id in severities else {}),
            }
            for clause in preset.clauses
        ],
    }


def validate_preset_source(body: dict) -> CustomerPreset:
    """Validate which preset this is, without certifying a task's effective clauses."""
    customers = body.get("customers")
    if not isinstance(customers, list) or len(customers) != 1:
        raise ValueError("invalid_preset_source")
    preset = preset_rule(customers[0], body.get("preset_key"))
    if body.get("type") != preset_document_type(preset):
        raise ValueError("invalid_preset_source")
    return preset


def validate_preset_body(body: dict) -> CustomerPreset:
    preset = validate_preset_source(body)
    actual = body.get("rules")
    if not isinstance(actual, list) or any(not isinstance(row, dict) for row in actual):
        raise ValueError("invalid_preset_clauses")
    # The clause text is shown to people; the checker group executes the IDs it declares.
    if sorted(str(row.get("id")) for row in actual) != sorted(clause.id for clause in preset.clauses):
        raise ValueError("invalid_preset_clauses")
    return preset
