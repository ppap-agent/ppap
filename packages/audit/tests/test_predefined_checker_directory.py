"""Directory identity for predefined checkers."""

import ast
import importlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from audit.customer_leaves import LEAVES, leaf_rules, registered_leaf
from audit.presets import customer_presets
from audit.standard_suites import _CHECKERS_ROOT, customer_directory, customer_name, load_predefined_checkers, predefined_directory_suites, predefined_sources

ROOT = Path(__file__).resolve().parents[3]
CHECKER = 'from audit.clauses import clause\n\n@clause("C1")\ndef check_c1(doc, batch):\n    return None\n'
RULES = {"rules": [{"id": "C1", "rule_to_check": "clause"}]}


def given(rules: dict):
    """A rule source that gives every leaf these clauses, in place of the customer register."""
    return lambda customer, group: rules


def write_leaf(root: Path, source_path: str, *, checker: str = CHECKER, extra: dict[str, bytes] | None = None) -> Path:
    directory = root.joinpath(*source_path.split("/"))
    directory.mkdir(parents=True)
    (directory / "checker.py").write_text(checker, encoding="utf-8")
    for name, content in (extra or {}).items():
        (directory / name).write_bytes(content)
    return directory


def test_every_registered_leaf_takes_its_clauses_from_the_mainline_and_binds_each_or_lists_it_unchecked():
    directory = {suite.suite_key: suite for suite in predefined_directory_suites()}
    assert set(directory) == {f"{preset.customer}:{preset.entry_id}" for preset in customer_presets()}
    assert [(preset.customer, preset.entry_id) for preset in customer_presets()] == [(customer, leaf.entry) for customer, leaves in LEAVES.items() for leaf in leaves]
    for preset in customer_presets():
        suite = directory[f"{preset.customer}:{preset.entry_id}"]
        assert set(suite.files) == {"rules.json", "checker.py"}
        assert set(suite.program_files) == {"checker.py"}
        assert suite.files["checker.py"] == (_CHECKERS_ROOT / suite.source_path / "checker.py").read_bytes()
        assert not (_CHECKERS_ROOT / suite.source_path / "rules.json").exists()
        assert not (_CHECKERS_ROOT / suite.source_path / "resources.py").exists()
        rules = json.loads(suite.files["rules.json"])
        clause_ids = [clause.id for clause in preset.clauses]
        assert {k: v for k, v in rules.items() if k != "checker_binding"} == leaf_rules(preset.customer, preset.entry_id)
        assert suite.document_type == rules["type"]
        assert [row["id"] for row in rules["rules"]] == clause_ids
        assert [row["rule_to_check"] for row in rules["rules"]] == [clause.text for clause in preset.clauses]
        assert rules["checker_binding"] == dict(suite.entrypoints)
        unchecked = registered_leaf(preset.customer, preset.entry_id).unchecked
        assert set(suite.entrypoints) == set(clause_ids) - set(unchecked) and set(unchecked) <= set(clause_ids)
        assert rules["directory_coverage"] == ("partial" if unchecked else "complete")
        assert all(entry.startswith("checker:") for entry in suite.entrypoints.values())


def test_every_customer_registers_every_clause_directly_in_single_checker_file():
    suites = list(predefined_directory_suites())
    assert len(suites) == 53
    assert sum(len(suite.entrypoints) for suite in suites) == 254
    for suite in suites:
        assert set(suite.program_files) == {"checker.py"}
        # Clause code asks readers for facts, never opens formats or calls the model itself.
        forbidden = {"fitz", "openpyxl", "xlrd", "zipfile", "documents.ai"}
        for node in ast.walk(ast.parse(suite.program_files["checker.py"])):
            modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert not any(name == root or name.startswith(root + ".") for root in forbidden for name in modules), (suite.source_path, modules)


def test_installed_uaes_docx_never_passes_from_an_unrelated_paragraph(tmp_path, monkeypatch):
    import docx
    from audit.clauses import Clause
    from documents.original import Original

    def no_model(*args, **kwargs):
        raise AssertionError("model called")

    monkeypatch.setattr("documents.ai.run_json", no_model)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", no_model)
    path = tmp_path / "original.docx"
    document = docx.Document()
    document.add_paragraph("文件")
    document.add_table(rows=1, cols=2).cell(0, 0).text = "零件号"
    document.save(path)
    original = Original("version", path)

    checked = 0
    for suite in predefined_directory_suites():
        if not suite.source_path.startswith("uaes/"):
            continue
        module = importlib.import_module("audit.checkers." + suite.source_path.replace("/", ".") + ".checker")
        for entry in suite.entrypoints.values():
            check = getattr(module, entry.split(":")[1])
            if isinstance(check, Clause) and check.formats is not None and ".docx" in check.formats:
                verdict = check(original)
                assert verdict.status != "PASS", (suite.source_path, check.identifier, verdict.suggestions)
                checked += 1
    assert checked


def test_scan_finds_leaves_on_the_filesystem_and_asks_the_rule_source_for_their_clauses(tmp_path):
    asked = []
    write_leaf(tmp_path, "示例客户/Z99")
    found = load_predefined_checkers(tmp_path, lambda customer, group: asked.append((customer, group)) or RULES)
    assert [(suite.source_path, suite.suite_key) for suite in found] == [("示例客户/Z99", "示例客户:Z99")]
    assert asked == [("示例客户", "Z99")]


def test_a_leaf_the_register_does_not_know_or_that_keeps_forbidden_files_fails(tmp_path):
    write_leaf(tmp_path, "示例客户/Z99")
    with pytest.raises(ValueError, match="predefined_unregistered_leaf"):
        load_predefined_checkers(tmp_path)
    write_leaf(tmp_path / "other", "uaes/U08", extra={"rules.json": json.dumps(RULES).encode()})
    with pytest.raises(ValueError, match="predefined_unknown_asset"):
        load_predefined_checkers(tmp_path / "other", given(RULES))
    write_leaf(tmp_path / "legacy-res", "li/L08", extra={"resources.py": b"RESOURCE = {}\n"})
    with pytest.raises(ValueError, match="predefined_unknown_asset"):
        load_predefined_checkers(tmp_path / "legacy-res", given(RULES))


def test_navigation_derives_identity_and_order_from_real_paths(tmp_path):
    paths = ("uaes/U07", "uaes/U08", "li/L07", "nio/N03")
    for path in reversed(paths):
        write_leaf(tmp_path, path)
    found = predefined_sources(tmp_path, lambda customer, group: {**RULES, "title": "规则 " + group, "customers": [customer], "preset_key": group})
    assert [row.path for row in found] == sorted(paths, key=lambda path: path.encode())
    for row in found:
        directory, group = row.path.split("/")
        customer = customer_name(directory)
        assert row.title == "规则 " + group
        assert row.suite.customer == customer and row.suite.source_entry == group
        assert row.suite.suite_key == customer + ":" + group
        assert row.suite.source_path == row.path


@pytest.mark.parametrize("claim", [{"customers": ["Other"]}, {"customers": "UAES"}, {"preset_key": "U99"}])
def test_metadata_cannot_override_a_directory_identity(tmp_path, claim):
    write_leaf(tmp_path, "uaes/U08")
    with pytest.raises(ValueError, match="predefined_identity_conflict"):
        predefined_sources(tmp_path, given({**RULES, **claim}))


def test_internal_file_symlink_is_not_a_source_asset(tmp_path):
    directory = write_leaf(tmp_path, "uaes/U08", extra={"appendix.json": b"[]"})
    appendix = directory / "appendix.json"
    appendix.rename(tmp_path / "elsewhere.json")
    appendix.symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(ValueError, match="predefined_path_escape"):
        predefined_sources(tmp_path, given(RULES))


def test_related_keys_come_from_the_rule_source_and_do_not_fall_back(tmp_path):
    two = [{"id": "C1", "rule_to_check": "clause"}, {"id": "C2", "rule_to_check": "other"}]
    both_checker = CHECKER + '\n@clause("C2")\ndef check_c2(doc, batch):\n    return None\n'
    write_leaf(tmp_path, "示例客户/Z99", checker=both_checker)
    write_leaf(tmp_path, "uaes/U08")
    sources = {
        "Z99": {"rules": two, "related_suite_keys": ["示例客户:Z01"]},
        "U08": {"rules": two, "directory_coverage": "partial", "related_suite_keys": ["UAES:U07"]},
    }
    found = {suite.source_path: suite for suite in load_predefined_checkers(tmp_path, lambda customer, group: sources[group])}
    assert found["示例客户/Z99"].related_suite_keys == ("示例客户:Z01",)
    assert found["uaes/U08"].related_suite_keys == ("UAES:U07",)
    assert not (tmp_path / "示例客户" / "Z01").exists()


def test_bytecode_cache_does_not_drop_an_installed_leaf(tmp_path):
    directory = write_leaf(tmp_path, "uaes/U08")
    cache = directory / "__pycache__"
    cache.mkdir()
    (cache / "checker.cpython-312.pyc").write_bytes(b"\x00pyc")
    (directory / "checker.cpython-312.pyc").write_bytes(b"\x00pyc")
    found = load_predefined_checkers(tmp_path, given(RULES))
    assert [suite.source_path for suite in found] == ["uaes/U08"]
    assert set(found[0].files) == {"checker.py", "rules.json"}


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        ("missing", "predefined_missing_leaf_file"),
        ("unknown", "predefined_unknown_asset"),
        ("nested", "predefined_directory_conflict"),
        ("json", "predefined_bad_json"),
        ("rules", "predefined_invalid_rules"),
        ("binding", "predefined_invalid_binding"),
        ("entrypoint", "predefined_invalid_binding"),
        ("syntax", "predefined_checker_syntax"),
        ("no_clause", "predefined_checker_entrypoint_missing"),
        ("legacy", "predefined_legacy_checker_import"),
        ("name", "predefined_invalid_name"),
        ("coverage", "predefined_invalid_rules"),
        ("related", "predefined_invalid_rules"),
        ("partial", "predefined_partial_unmarked"),
    ],
)
def test_directory_failures_do_not_fall_back(tmp_path, mutate, code):
    rules: dict = dict(RULES)
    if mutate == "missing":
        directory = tmp_path / "uaes" / "U08"
        directory.mkdir(parents=True)
        (directory / "appendix.json").write_bytes(b"[]")
    elif mutate == "name":
        write_leaf(tmp_path, "UAES:BAD/U08")
    else:
        checker = CHECKER
        extra = {}
        if mutate == "unknown":
            extra["notes.txt"] = b"x"
        elif mutate == "json":
            extra["appendix.json"] = b"{"
        elif mutate == "rules":
            rules = {"rules": [{"id": "C1"}, {"id": "C1"}]}
        elif mutate == "binding":
            checker = 'from audit.clauses import clause\n\n@clause("missing")\ndef check_missing(doc, batch):\n    return None\n'
        elif mutate == "entrypoint":
            checker = "from audit.clauses import clause\n\n@clause(123)\ndef check_bad(doc, batch):\n    return None\n"
        elif mutate == "syntax":
            checker = "def broken(\n"
        elif mutate == "no_clause":
            checker = "# No declared @clause entrypoint.\n"
        elif mutate == "legacy":
            checker = 'from audit.checker_lib.li import proof_shard_a\nfrom audit.clauses import clause\n\n@clause("C1")\ndef check_c1(doc, batch):\n    return proof_shard_a\n'
        elif mutate == "coverage":
            rules = {**RULES, "directory_coverage": "partial"}
        elif mutate == "related":
            rules = {**RULES, "related_suite_keys": ["uaes/U07"]}
        elif mutate == "partial":
            rules = {"rules": [{"id": "C1", "rule_to_check": "clause"}, {"id": "C2", "rule_to_check": "other"}]}
        write_leaf(tmp_path, "uaes/U08", checker=checker, extra=extra)
        if mutate == "nested":
            (tmp_path / "uaes" / "U08" / "nested").mkdir()
    with pytest.raises(ValueError, match=code):
        load_predefined_checkers(tmp_path, given(rules))
    missing = tmp_path / "missing-root"
    with pytest.raises(ValueError, match="predefined_root_missing"):
        load_predefined_checkers(missing)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert load_predefined_checkers(empty) == ()


def test_symlink_escape_and_duplicate_real_path_fail(tmp_path):
    outside = tmp_path / "outside"
    write_leaf(outside, "secret")
    root = tmp_path / "checkers"
    (root / "uaes").mkdir(parents=True)
    (root / "uaes" / "U08").symlink_to(outside / "secret", target_is_directory=True)
    with pytest.raises(ValueError, match="predefined_path_escape"):
        load_predefined_checkers(root)
    shutil.rmtree(root)
    write_leaf(root, "uaes/U08")
    (root / "uaes2").mkdir(parents=True)
    (root / "uaes2" / "U08").symlink_to(root / "uaes" / "U08", target_is_directory=True)
    with pytest.raises(ValueError, match="predefined_duplicate_path"):
        load_predefined_checkers(root, given(RULES))


def test_scan_does_not_execute_checker_source(tmp_path):
    write_leaf(tmp_path, "uaes/U08", checker=CHECKER + "raise SystemExit('scan executed the checker')\n")
    found = load_predefined_checkers(tmp_path, given(RULES))
    assert found[0].source_path == "uaes/U08"


def test_scan_order_is_independent_of_locale(tmp_path, monkeypatch):
    write_leaf(tmp_path, "li/L08")
    write_leaf(tmp_path, "uaes/U08")
    monkeypatch.setenv("LC_ALL", "C")
    first = [suite.source_path for suite in load_predefined_checkers(tmp_path, given(RULES))]
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    second = [suite.source_path for suite in load_predefined_checkers(tmp_path, given(RULES))]
    assert first == second == sorted(first, key=lambda value: value.encode("utf-8"))


def test_wheel_and_container_context_keep_the_same_leaf_bytes(tmp_path):
    app = (ROOT / "deploy/app/Dockerfile").read_text(encoding="utf-8")
    assert "COPY packages /app/packages" in app
    assert "FROM app AS deep" in app
    assert "ln -s /app/packages/audit/src/audit /opt/agent/semantic" in app
    ignored = {line.strip() for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()}
    assert not ({"packages", "packages/audit", "**/checkers", "packages/audit/src/audit/checkers"} & ignored)
    uv = shutil.which("uv")
    assert uv
    subprocess.run([uv, "build", "--wheel", "--out-dir", str(tmp_path), str(ROOT / "packages/audit")], check=True, cwd=ROOT)
    wheels = list(tmp_path.glob("*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as package:
        names = set(package.namelist())
        source_root = ROOT / "packages/audit/src/audit/checkers"
        directory_programs = {suite.source_path: suite.program_files for suite in load_predefined_checkers(source_root)}
        for preset in customer_presets():
            relative = f"{customer_directory(preset.customer)}/{preset.entry_id}"
            leaf = source_root / relative
            assert f"audit/checkers/{relative}/rules.json" not in names
            for name in directory_programs[relative]:
                archived = f"audit/checkers/{customer_directory(preset.customer)}/{preset.entry_id}/{name}"
                assert archived in names
                assert package.read(archived) == (leaf / name).read_bytes()
        assert "audit/preset_rules.json" in names
        for source in predefined_sources():
            if source.suite is None:
                for path in (_CHECKERS_ROOT / source.path).glob("*.py"):
                    archived = "audit/checkers/" + path.relative_to(_CHECKERS_ROOT).as_posix()
                    assert package.read(archived) == path.read_bytes()


def test_declared_clauses_freeze_in_rule_order_without_executing_the_program(tmp_path):
    source = """from audit.clauses import clause

@clause("B")
def second(context):
    return context

@clause("A")
def first(context):
    return context

raise AssertionError("source discovery executed checker code")
"""
    rules = {"rules": [{"id": "A"}, {"id": "B"}]}
    write_leaf(tmp_path, "uaes/U08", checker=source)
    (suite,) = load_predefined_checkers(tmp_path, given(rules))
    assert list(suite.entrypoints.items()) == [("A", "checker:first"), ("B", "checker:second")]
    assert json.loads(suite.files["rules.json"]) == {**rules, "checker_binding": dict(suite.entrypoints)}
    assert suite.program_files == {"checker.py": source.encode()}


@pytest.mark.parametrize("other", ['@clause("A")\ndef second(ctx): pass', '@clause("B")\ndef first(ctx): pass', "@clause(unknown)\ndef second(ctx): pass", '@clause("outside")\ndef second(ctx): pass'])
def test_ambiguous_or_unknown_declared_clause_is_rejected(tmp_path, other):
    write_leaf(tmp_path, "uaes/U08", checker='@clause("A")\ndef first(ctx): pass\n' + other)
    with pytest.raises(ValueError, match="predefined_invalid_binding"):
        load_predefined_checkers(tmp_path, given({"rules": [{"id": "A"}, {"id": "B"}]}))
