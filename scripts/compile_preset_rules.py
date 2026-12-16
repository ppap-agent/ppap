"""Compile the customer rule presets shipped with the audit package (packages/audit/src/audit/preset_rules.json).

Each customer's rulebook/HEAD/条文 is the only source for clause text and metadata.
The register audit.customer_leaves maps each checker to one clause file.
This neither generates Checker code nor claims that a clause is implemented: the leaf's own ``@clause`` (or factory
``methods``) does, and the loader requires each source clause to be bound or registered as unchecked.
CI runs --check in the Repository job; it exits nonzero when preset_rules.json drifts from its sources.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from audit.customer_leaves import LEAVES
from audit.standard_suites import customer_directory

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
OUTPUT = ROOT / "packages/audit/src/audit/preset_rules.json"


def source_clauses(path: Path, stem: str) -> list[dict]:
    rules = json.loads(path.read_text(encoding="utf-8"))["rules"]
    if not rules:
        raise ValueError(f"Empty clauses: {path.relative_to(ROOT)}")
    clauses = []
    for item in rules:
        prefix, _, number = item["id"].partition(":")
        if prefix != stem or not number:
            raise ValueError(f"{item['id']} is not {stem}:<number>: {path.relative_to(ROOT)}")
        clauses.append(
            {
                "id": item["id"],
                "source_number": number,
                "category": item["category"],
                "text": item["rule_to_check"],
                "locator": "rule:" + item["id"],
                "priority": item["priority"],
                "type_of_rule": item["type_of_rule"],
                **({"severity": item["severity"]} if "severity" in item else {}),
            }
        )
    if len({clause["id"] for clause in clauses}) != len(clauses):
        raise ValueError(f"Repeated clause id: {path.relative_to(ROOT)}")
    return clauses


def compile_presets() -> str:
    result = []
    for customer, leaves in LEAVES.items():
        directory = ASSETS / customer_directory(customer) / "rulebook" / "HEAD" / "条文"
        used = set()
        for leaf in leaves:
            path = directory / f"{leaf.clauses}.json"
            used.add(path)
            clauses = source_clauses(path, leaf.clauses)
            unknown = set(leaf.unchecked) - {clause["id"] for clause in clauses}
            if unknown:
                raise ValueError(f"Registered as unchecked but not in the source: {sorted(unknown)}")
            result.append(
                {
                    "customer": customer,
                    "entry_id": leaf.entry,
                    "source_type": leaf.source_type,
                    "level": leaf.level,
                    "title": leaf.title,
                    "source_path": str(path.relative_to(ROOT)),
                    "clauses": clauses,
                }
            )
        unused = set(directory.glob("*.json")) - used
        if unused:
            raise ValueError(f"Clause files no leaf reads: {sorted(str(path.relative_to(ROOT)) for path in unused)}")
    return json.dumps(result, ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    compiled = compile_presets()
    if args.check:
        if OUTPUT.read_text(encoding="utf-8") != compiled:
            raise SystemExit("preset_rules.json differs from the customers' rule mainlines; run python -m scripts.compile_preset_rules")
    else:
        OUTPUT.write_text(compiled, encoding="utf-8")


if __name__ == "__main__":
    main()
