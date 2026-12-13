"""Import lint for declared checker leaves and company reader implementations."""

from __future__ import annotations

import ast

from audit.standard_suites import CUSTOMER_DIRECTORIES

_DYNAMIC = frozenset({"import_module", "__import__"})
_DECLARATION_MODULES = {
    "__future__",
    "dataclasses",
    "decimal",
    "re",
    "types",
    "audit.clauses",
    "audit.kinds",
    "audit.proofs",
    "audit.engine.checkers.dimension_measurement_policy",
    "audit.tools.audit_ir",
    "audit.tools.carrier_proofs",
    "audit.tools.layout_extractors",
    "audit.tools.measurement_formula",
    "audit.tools.pfmea_scores",
    "audit.tools.signatures",
}
_LIBRARY = "audit.checker_lib"
# Pure data, file and layout libraries. Model clients and application services are not reader dependencies.
_READER_PACKAGES = frozenset(
    """
    audit documents __future__ ast collections contextlib dataclasses datetime decimal functools hashlib io json
    logging math pathlib posixpath re struct tempfile typing unicodedata weakref xml zipfile
    fitz pymupdf PIL olefile openpyxl pydantic xlrd
""".split()
)
# A reader may consume typed observations and report provider errors. Only
# the framework owns transport, runtime permissions and response decoding.
_MODEL_IMPORTS = {
    "audit.engine.runtime": set(),
    "audit.clause_execution": set(),
    "documents.model_access": {"ModelUnavailable"},
    "documents.ocr.env": {"ocr_policy_identity"},
    "documents.ocr.observation": {"ocr_observation_scope"},
    "documents.ai": {"AIError"},
    "audit.engine.checkers.ocr_visual_facts": {"OcrImage", "observe_ocr_images", "observe_ocr_scopes", "unreadable_facts"},
}


# The public reader contract ends at facts and layout. Import aliases must not confer authority.
KERNEL_ONLY = {
    "get_runtime",
    "active_clause",
    "_default_read",
    "_request_image",
    "bind_runtime",
    "evaluate",
    "verify_plan",
    "prove",
    "accepts",
    "is_violated_by",
    "evaluate_table",
    "request_ocr_visual_facts",
    "review_observations",
    "_derive",
    "read_ocr_visual_facts",
    "run_json",
    "run_json_async",
    "validate_results",
    "verify_clause_proof",
    "ProofChecker",
    "PointOutcome",
    "OperationTable",
    "RowFilter",
    "NUMBERED_ROWS",
    "observed_defect",
    "check_scalar",
    "check_pfmea_score",
    "check_each",
    "met_outcome",
    "issue_proof",
    "ClauseProof",
    "PreparedProof",
    "AuditResultItem",
    "Decision",
    "Met",
    "Violated",
    "NotApplicable",
    "Undetermined",
    "TargetDefect",
    "ScopeDefect",
    "ConflictDefect",
    "SupplyDefect",
    "proof_result_fields",
    "proof_all",
    "proof_any",
}
FINAL_SELECTIONS = {"SelectedSheets", "SelectedFields", "SelectedRows", "SelectedSeries", "SelectedOperations", "SelectedReferences", "SelectedSteps"}


def _kernel_imports(tree: ast.AST) -> list[str]:
    failures = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = {alias.name for alias in node.names}
        elif isinstance(node, ast.Attribute):
            names = {node.attr}
        else:
            continue
        for name in sorted(names & (KERNEL_ONLY | FINAL_SELECTIONS)):
            failures.append(f"{node.lineno}: {name}")
    return failures


def _transport(node: ast.AST) -> str | None:
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if module in _MODEL_IMPORTS:
            return next((f"{module}.{item.name}" for item in node.names if item.name not in _MODEL_IMPORTS[module]), None)
        return next((f"{module}.{item.name}" for item in node.names if f"{module}.{item.name}" in _MODEL_IMPORTS), None)
    if isinstance(node, ast.Import):
        return next((item.name for item in node.names if item.name in _MODEL_IMPORTS), None)
    return None


def _company(module: str) -> str | None:
    parts = module.split(".")
    return parts[2] if len(parts) > 2 and ".".join(parts[:2]) == _LIBRARY and parts[2] in CUSTOMER_DIRECTORIES else None


def _absolute(node: ast.ImportFrom, package: str) -> str:
    if not node.level:
        return node.module or ""
    base = package.split(".")[: len(package.split(".")) - node.level + 1]
    return ".".join(base + ([node.module] if node.module else []))


def import_violations(tree: ast.AST, *, reader_company: str | None = None) -> tuple[str, ...]:
    """A leaf can declare data using the DSL and its own or shared reader library."""
    return _violations(tree, reader_company, package=None)


def company_import_violations(tree: ast.AST, package: str) -> tuple[str, ...]:
    """Reader helpers may read originals but cannot import a leaf or a different company."""
    return _violations(tree, _company(package), package=package)


def _violations(tree: ast.AST, own: str | None, package: str | None) -> tuple[str, ...]:
    found = _kernel_imports(tree)

    def judge(lineno: int, module: str) -> None:
        company = _company(module)
        reader = module == _LIBRARY or module.startswith(_LIBRARY + ".")
        if (company and company != own) or ".".join(module.split(".")[:2]) in {"audit.checkers", "audit.kernel", "audit.checker_core"}:
            found.append(f"{lineno}: {module}")
        elif package is not None and module.split(".")[0] not in _READER_PACKAGES:
            found.append(f"{lineno}: {module}")
        elif package is None and not reader and module not in _DECLARATION_MODULES:
            found.append(f"{lineno}: {module}")

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and (transport := _transport(node)):
            found.append(f"{node.lineno}: {transport}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                judge(node.lineno, alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = _absolute(node, package or "")
            judge(node.lineno, module)
            for alias in node.names:
                if alias.name == "*":
                    found.append(f"{node.lineno}: wildcard_import")
                elif module in {"audit", _LIBRARY}:
                    judge(node.lineno, f"{module}.{alias.name}")
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in _DYNAMIC:
                value = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
                found.append(f"{node.lineno}: {value if isinstance(value, str) else 'non_literal_import'}")
            elif name == "model_construct" or (package is None and name == "model_copy"):
                found.append(f"{node.lineno}: {name}")
    return tuple(found)
