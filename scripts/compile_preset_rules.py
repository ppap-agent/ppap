"""Compile the customer rule presets shipped with the audit package (packages/audit/src/audit/preset_rules.json).

Clause text, category, priority, rule type and severity have one source: each customer's rule mainline,
``assets/<customer>/rulebook/<version>/m<N>/工作稿/条文/`` of its highest version and revision, or that revision's
``条文/`` when it has no working draft (``rulebook_source``, the only place this is decided). Which leaves a customer
has and what each one is comes from the register ``audit.customer_leaves``. Each leaf reads one clause file
(``<clauses>.json``), and every clause file of the source belongs to a leaf.
This neither generates Checker code nor claims that a clause is implemented: the leaf's own ``@clause`` (or factory
``methods``) does, and the loader requires each source clause to be bound or registered as unchecked.
CI runs --check in the Repository job; it exits nonzero when preset_rules.json drifts from its sources.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from audit.customer_leaves import LEAVES
from audit.standard_suites import customer_directory

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
OUTPUT = ROOT / "packages/audit/src/audit/preset_rules.json"
_VERSION = re.compile(r"v(\d+)\.(\d+)")
_REVISION = re.compile(r"m(\d+)")


def rulebook_source(customer: str, assets: Path = ASSETS) -> Path:
    """The clause directory a customer's audits use: the highest ``m<N>`` of its highest version, its working draft
    ``工作稿/条文/`` when there is one, otherwise its ``条文/``."""
    rulebook = assets / customer_directory(customer) / "rulebook"
    versions = [path for path in rulebook.iterdir() if path.is_dir() and _VERSION.fullmatch(path.name)] if rulebook.is_dir() else []
    if not versions:
        raise ValueError(f"No rulebook version: {rulebook.relative_to(assets.parent)}")
    version = max(versions, key=lambda path: tuple(int(part) for part in _VERSION.fullmatch(path.name).groups()))  # type: ignore[union-attr]
    revisions = [path for path in version.iterdir() if path.is_dir() and _REVISION.fullmatch(path.name)]
    if not revisions:
        raise ValueError(f"No revision: {version.relative_to(assets.parent)}")
    revision = max(revisions, key=lambda path: int(_REVISION.fullmatch(path.name).group(1)))  # type: ignore[union-attr]
    for directory in (revision / "工作稿" / "条文", revision / "条文"):
        if directory.is_dir():
            return directory
    raise ValueError(f"No clause directory: {revision.relative_to(assets.parent)}")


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
        directory = rulebook_source(customer)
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
