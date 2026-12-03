"""Rulebook revisions are read by directory convention, for any customer, and keep their clause naming."""

import json
from pathlib import Path

from product.rulebooks import list_revisions, problems, read_revision

ROOT = Path(__file__).resolve().parents[3] / "assets"


def write(root: Path, customer: str, version: str, revision: str, rules: dict[str, list[tuple[str, str]]], table: str | None = None) -> None:
    for code, clauses in rules.items():
        path = root / customer / "rulebook" / version / revision / "rules" / f"{code}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"title": f"{code} 文件（示例规则库 {version}）", "rules": [{"id": cid, "category": f"ACME-{code}-要点", "rule_to_check": text} for cid, text in clauses]}
        path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    if table:
        (root / customer / "rulebook" / version / f"v0.0-m0 到 {version}-{revision} 对照.md").write_text(table, encoding="utf-8")


def test_any_customer_revisions_with_their_changes_in_the_rulebook_order(tmp_path):
    write(tmp_path, "acme", "v0.0", "m0", {"A": [("A:1", "旧条款")]})
    table = "# 对照\n\n|新条款|线上条款|对照|差别|问卷卡片|\n|---|---|---|---|---|\n|B:1|—|新增|要求签字|—|\n|A:1|A:1|意思变了（待复核）|改了阈值|A:1#1|\n"
    write(tmp_path, "acme", "v1.0", "m0", {"A": [("A:1", "新条款")], "B": [("B:1", "签字")]}, table)
    (tmp_path / "acme" / "rulebook" / "v1.0" / "draft").mkdir()  # not a revision directory
    assert [(row["version"], row["revision"], row["clause_count"], row["base"], row["changes"]) for row in list_revisions(tmp_path, "acme")] == [
        ("v0.0", 0, 1, None, None),
        ("v1.0", 0, 2, {"version": "v0.0", "revision": 0}, {"same": 0, "changed": 1, "new": 1}),
    ]
    view = read_revision(tmp_path, "acme", "v1.0", 0)
    # Document types follow the comparison table; titles drop the rulebook name, categories their code prefix.
    assert [(document["title"], [(clause["id"], clause["category"], clause["change"]) for clause in document["clauses"]]) for document in view["documents"]] == [
        ("B 文件", [("B:1", "要点", {"kind": "new", "note": "要求签字"})]),
        ("A 文件", [("A:1", "要点", {"kind": "changed", "note": "改了阈值"})]),
    ]


def test_unknown_customers_and_revisions_read_nothing(tmp_path):
    write(tmp_path, "acme", "v1.0", "m0", {"A": [("A:1", "条款")]})
    assert list_revisions(tmp_path, "nobody") == [] and list_revisions(tmp_path / "missing", "acme") == []
    for customer, version, revision in (("acme", "v1.0", 1), ("acme", "v9.0", 0), ("../acme", "v1.0", 0), ("acme", "../v1.0", 0)):
        assert read_revision(tmp_path, customer, version, revision) is None


def test_every_shipped_rulebook_names_its_clauses_and_explains_each_change():
    customers = [path.name for path in ROOT.iterdir() if (path / "rulebook").is_dir()]
    assert customers
    assert {customer: problems(ROOT, customer) for customer in customers} == {customer: [] for customer in customers}
    for customer in customers:
        for row in list_revisions(ROOT, customer):
            clauses = [clause for document in read_revision(ROOT, customer, row["version"], row["revision"])["documents"] for clause in document["clauses"]]
            assert len(clauses) == row["clause_count"] > 0
            # A revision with a comparison table says for every clause how it changed.
            assert row["changes"] is None or all(clause["change"] for clause in clauses)


RULED = {"ruling": "产品负责人 2026-12-03：喷砂与喷丸不是同一道工序"}


def reading(**parts):
    return {"checks": ["PFD 每道主工序在 PFMEA 是否有失效分析，“冲压”与“模具冲压”认作同一道"], "passes": ["都有"], "fails": ["任一道没有"], "manual": [], "facts": [], **parts}


def test_a_reading_keeps_its_four_parts_and_grounds_each_fact():
    from product.rulebooks import reading_problems, stored_reading

    text = "PFD 主工序均须在 PFMEA 中有失效分析，“冲压”与“模具冲压”认作同一道工序。"
    assert reading_problems(text, reading(facts=[{"fact": "喷砂与喷丸不是同一道工序", "sources": [RULED]}])) == []
    assert reading_problems(text, reading(facts=[{"fact": "喷砂与喷丸不是同一道工序", "sources": []}]))[0].startswith("事实「喷砂与喷丸")
    legacy = {key: value for key, value in reading().items() if key != "facts"}
    assert reading_problems(text, legacy)[0].startswith("解读要分为")
    # A reading written before facts were part of one reads as one without facts.
    assert stored_reading(legacy) == reading()


def test_a_reading_gives_the_clause_meaning_never_an_answer_for_a_sample():
    from product.rulebooks import reading_problems

    text = "PGQP1 中标记为特殊特性的特性须出现在目录中，零件号 F01R10Y776 的除外。"
    plain = {"checks": ["PGQP1 的特殊特性是否都在目录中，F01R10Y776 除外"], "passes": ["都在"], "fails": ["有不在的"], "manual": []}
    # A code the clause itself writes may be kept; a sample's file name or part number may not.
    assert reading_problems(text, {**plain, "facts": []}) == []
    named = reading_problems(text, {**plain, "facts": [{"fact": "F01RD0YA40 的保证书写错了零件号", "sources": [RULED]}]})
    assert named == ["解读写的是条款的意思，不能写具体样本的文件名或编号：F01RD0YA40"]
    assert ".xlsx" in reading_problems(text, {**plain, "passes": ["控制计划-776.xlsx 里都在"], "facts": []})[0]


def test_every_prepared_reading_stands_beside_its_clause():
    from product.rulebooks import prepared_readings, reading_problems

    found = 0
    for directory in sorted(ROOT.glob("*/rulebook/v*/m*")):
        if not (directory / "解读").is_dir():
            continue
        texts = {row["id"]: row["rule_to_check"] for path in (directory / "条文").glob("*.json") for row in json.loads(path.read_text(encoding="utf-8"))["rules"]}
        for clause, value in prepared_readings(directory).items():
            found += 1
            assert clause in texts, (directory, clause)
            assert reading_problems(texts[clause], value) == [], (directory, clause)
    assert found


def test_a_name_off_its_file_repeated_or_changed_within_a_version_is_found(tmp_path):
    write(tmp_path, "acme", "v1.0", "m0", {"A": [("A:1", "条款"), ("A:2", "条款")], "B": [("B:1", "条款")]})
    write(tmp_path, "acme", "v1.0", "m1", {"A": [("A:1", "改"), ("A:1", "重复"), ("B:3", "放错文件")], "B": [("B:1", "条款")]})
    write(tmp_path, "acme", "v2.0", "m0", {"A": [("A:9", "新版本可以改编号")]})
    assert problems(tmp_path, "acme") == [
        "v1.0 修订 1 A.json：B:3 不是「A:编号」",
        "v1.0 修订 1：A:1 出现 2 次",
        "v1.0 修订 1 的条款编号与修订 0 不同（多 B:3，少 A:2）；编号变了应升版本",
    ]
