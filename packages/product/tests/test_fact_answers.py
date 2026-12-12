"""Positive deterministic recovery of existing frozen original facts."""

from copy import deepcopy

from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.proofs import ClauseProof
from product.store.fact_answers import _questions, _recompute, _results


def machine():
    question = FactQuestion(file_version_id="original", field="visual.sop", prompt="SOP是否选中？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1})
    evaluation = BooleanFactEvaluation(file_version_id="original", facts={"visual.sop": None, "visual.signature": True}, description="SOP和签字")
    return [
        {
            "item_key": "original:R1",
            "status": "UNABLE",
            "suggestions": "请核对",
            "locator": {"file_version_id": "original", "rule_item_id": "R1", "semantic": {"fact_questions": [question.model_dump()], "fact_evaluation": evaluation.model_dump()}},
        },
        {"item_key": "original:R2", "status": "PASS", "suggestions": "已核实", "locator": {"file_version_id": "original", "rule_item_id": "R2"}},
    ]


def freeze_questions(finding):
    from audit.proofs import ClauseProof, Undetermined, UnreadGap

    semantic = finding["locator"]["semantic"]
    questions = tuple(FactQuestion.model_validate(raw) for raw in semantic["fact_questions"])
    formula = BooleanFactEvaluation.model_validate(semantic["fact_evaluation"]) if semantic.get("fact_evaluation") else None
    gaps = tuple(Undetermined(gap=UnreadGap(point_id=q.field, scope_label=q.prompt, reason="待核实原件")) for q in questions)
    semantic["clause_proof"] = ClauseProof(outcomes=gaps, fact_questions=questions, fact_evaluation=formula).model_dump(mode="json")


def test_inflight_historical_round_uses_its_frozen_question_and_formula():
    archived = machine()
    (question,) = _questions(archived, {"original"})
    answer = {**question, "value": False, "answered_by": "sqe", "answered_at": "2026-01-01", "operation_id": "answer"}
    assert _recompute(archived, question, [answer])[0]["status"] == "NG"
    assert _recompute(archived, question, [{**answer, "value": True}])[0]["status"] == "PASS"
    old_result = {"item_key": archived[0]["item_key"], "status": "PASS"}
    assert _results([{"results": [old_result]}]) == [old_result]
    assert _recompute(archived, {"file_version_id": "original", "item_keys": [old_result["item_key"]]}, []) == []


def test_batch_text_question_uses_one_original_and_preserves_earlier_answers():
    def finding(fid, cell, *, prompt="按哪份清单核对？", clause="MSA:6", field="feature-list", scope="batch", kind="text"):
        question = FactQuestion(file_version_id=fid, field=field, prompt=prompt, answer_type=kind, merge_scope=scope, locator={"kind": "xlsx_cell", "sheet": "计划", "cell": cell})
        semantic = {"diagnostic_schema_version": "2", "fact_questions": [question.model_dump(mode="json")]}
        row = {"item_key": f"{fid}:{clause}", "status": "UNABLE", "locator": {"file_version_id": fid, "rule_item_id": clause, "semantic": semantic}}
        freeze_questions(row)
        return row

    versions = {"a", "b"}
    a, b = finding("a", "B2"), finding("b", "C3")
    (question,) = _questions([b, a], versions)
    assert question["file_version_id"] == "a" and question["locator"]["cell"] == "B2"
    assert question["item_keys"] == ["a:MSA:6", "b:MSA:6"]
    assert _questions([a, b], versions) == [question]
    answer = {**question, "value": "清单二"}
    assert _questions([a, b], versions, answers=[answer]) == [question]
    assert _recompute([a, b], question, [answer]) == []

    # A previous release could have accepted the same batch question on either original or both.
    earlier = {**_questions([b], versions)[0], "value": "清单一"}
    (answered,) = _questions([a, b], versions, answers=[earlier])
    assert answered["file_version_id"] == "b" and answered["locator"]["cell"] == "C3"
    assert {q["file_version_id"] for q in _questions([a, b], versions, answers=[earlier, answer])} == versions
    for change in [{"scope": "file"}, {"field": "part"}, {"clause": "MSA:1"}, {"prompt": "按哪个零件号核对？"}]:
        assert len(_questions([a, finding("b", "C3", **change)], versions)) == 2
    assert len(_questions([finding(fid, "B2", kind="boolean") for fid in versions], versions)) == 2


def test_one_answer_only_recomputes_its_dependent_result():
    findings = machine()
    semantic = findings[0]["locator"]["semantic"]
    semantic["diagnostic_schema_version"] = "2"
    freeze_questions(findings[0])
    original = deepcopy(findings)
    question = _questions(findings, {"original"})[0]
    answer = {
        **question,
        "operation_id": "answer-1",
        "file_version_id": "original",
        "field": question["field"],
        "value": True,
        "answered_by": "alice",
        "answered_at": "2026-11-07T00:00:00+00:00",
        "locator": question["locator"],
    }
    results = _recompute(findings, question, [answer])
    assert len(results) == 1
    assert results[0]["status"] == "PASS"
    assert results[0]["item_key"] == "original:R1"
    assert results[0]["confirmed_by"] == ["alice"]
    assert results[0]["sources"] == [{key: answer[key] for key in ("file_version_id", "field", "locator", "answered_by", "answered_at", "value")}]
    assert _results([{"results": results}]) == results
    assert findings == original


def test_false_answer_verifies_frozen_when_false_proof_and_projects_supplier_actions():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import NonEmptyExpect, TargetDefect
    from product.opinion_sheet import build_opinion
    from product.store.task_view import round_file_audits, round_read_view

    source = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=1), excerpt="签字栏未识别")
    defect_r1 = TargetDefect(point_id="sig-1", field="供应商签字", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须有供应商签字")
    defect_r2 = TargetDefect(point_id="sig-2", field="负责人签字", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须有负责人签字")
    q1 = FactQuestion(file_version_id="original", field="visual.signature", prompt="签字栏是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_r1)
    q2 = FactQuestion(file_version_id="original", field="visual.signature", prompt="签字栏是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_r2)
    eval_r1 = BooleanFactEvaluation(file_version_id="original", facts={"visual.signature": None}, description="供应商签字", when_false={"visual.signature": defect_r1})
    eval_r2 = BooleanFactEvaluation(file_version_id="original", facts={"visual.signature": None}, description="负责人签字", when_false={"visual.signature": defect_r2})

    findings = [
        {
            "item_key": "original:rule:R1",
            "status": "UNABLE",
            "suggestions": "待人工确认",
            "locator": {
                "file_version_id": "original",
                "rule_item_id": "R1",
                "semantic": {
                    "rule_version_id": "rule-v1",
                    "clause_id": "R1",
                    "rule_text": "保证书须有供应商签字",
                    "sources": [source.model_dump(mode="json")],
                    "diagnostic_schema_version": "2",
                    "proof_points": [{"kind": "unread_gap", "point_id": "gap", "scope_label": "签字栏", "reason": "扫描模糊", "sources": [source.model_dump(mode="json")]}],
                    "fact_questions": [q1.model_dump(mode="json")],
                    "fact_evaluation": eval_r1.model_dump(mode="json"),
                },
            },
        },
        {
            "item_key": "original:rule:R2",
            "status": "UNABLE",
            "suggestions": "待人工确认",
            "locator": {
                "file_version_id": "original",
                "rule_item_id": "R2",
                "semantic": {
                    "rule_version_id": "rule-v1",
                    "clause_id": "R2",
                    "rule_text": "保证书须有负责人签字",
                    "sources": [source.model_dump(mode="json")],
                    "diagnostic_schema_version": "2",
                    "fact_questions": [q2.model_dump(mode="json")],
                    "fact_evaluation": eval_r2.model_dump(mode="json"),
                },
            },
        },
    ]

    for finding in findings:
        freeze_questions(finding)

    # Shared question with per-clause when_false must merge cleanly without colliding or leaking when_false.
    questions = _questions(findings, {"original"})
    assert len(questions) == 1
    assert "when_false" not in questions[0]
    assert questions[0]["clause_ids"] == ["R1", "R2"]

    answer = {
        **questions[0],
        "operation_id": "answer-false",
        "file_version_id": "original",
        "field": "visual.signature",
        "value": False,
        "answered_by": "sqe-1",
        "answered_at": "2026-12-11T00:00:00+00:00",
        "locator": questions[0]["locator"],
    }
    recomputed = _recompute(findings, questions[0], [answer], allowed_versions={"original"})
    assert [row["status"] for row in recomputed] == ["NG", "NG"]
    assert [ClauseProof.model_validate(row["clause_proof"]).proof_points()[0].point_id for row in recomputed] == ["sig-1", "sig-2"]

    round_data = {
        "id": "round-1",
        "execution": "completed",
        "result_attempt": 1,
        "inputs": [
            {
                "file_version_id": "original",
                "role": "target",
                "rule": {
                    "id": "rule-v1",
                    "body": {"type": "零件提交保证书", "rules": [{"id": "R1", "rule_to_check": "保证书须有供应商签字"}, {"id": "R2", "rule_to_check": "保证书须有负责人签字"}]},
                },
            }
        ],
        "findings": findings,
        "fact_results": {row["item_key"]: row for row in recomputed},
    }
    view = round_read_view(round_data, {"original": {"id": "original", "original_filename": "PSW.pdf", "document_type": "零件提交保证书"}})
    checks = view["files"][0]["audit"]["checks"]
    assert checks[0]["finding"]["status"] == "UNABLE" and checks[0]["outcome"] == "NG"
    assert "proof_points" not in checks[0]["confirmation"]
    assert [a["problem"] for a in checks[0]["diagnostic_actions"]] == ["“供应商签字”没有填写"]
    assert [a["problem"] for a in checks[1]["diagnostic_actions"]] == ["“负责人签字”没有填写"]

    from documents.diagnostic_actions import diagnostic_is_complete

    audits = round_file_audits(round_data, {"original"}, for_report=True)
    assert diagnostic_is_complete(audits["original"]["checks"][0]) is True
    opinion = build_opinion(
        number=1,
        audits=audits,
        files=[{"file_version_id": "original", "original_filename": "PSW.pdf", "document_type": "零件提交保证书"}],
        round_inputs=round_data["inputs"],
        customer="UAES",
    )
    assert opinion.conclusion == "NG"
    assert "“供应商签字”没有填写" in opinion.markdown and "“负责人签字”没有填写" in opinion.markdown
    assert "其余要求" not in opinion.markdown

    # When a sibling unknown fact on the same clause remains unanswered, completeness stays False.
    partial_eval = BooleanFactEvaluation(
        file_version_id="original",
        facts={"visual.signature": None, "visual.seal": None},
        description="供应商签字与盖章",
        when_false={"visual.signature": defect_r1},
    )
    partial_finding = deepcopy(findings[:1])
    partial_finding[0]["locator"]["semantic"]["fact_evaluation"] = partial_eval.model_dump(mode="json")
    seal = q1.model_copy(update={"field": "visual.seal", "when_false": None})
    partial_finding[0]["locator"]["semantic"]["fact_questions"].append(seal.model_dump(mode="json"))
    freeze_questions(partial_finding[0])
    partial_recomputed = _recompute(partial_finding, {**questions[0], "item_keys": ["original:rule:R1"]}, [answer], allowed_versions={"original"})
    assert partial_recomputed[0]["status"] == "NG"
    assert {p.kind for p in ClauseProof.model_validate(partial_recomputed[0]["clause_proof"]).proof_points()} == {"target_defect", "unread_gap"}
    partial_round = {**round_data, "findings": partial_finding, "fact_results": {row["item_key"]: row for row in partial_recomputed}}
    partial_audits = round_file_audits(partial_round, {"original"}, for_report=True)
    assert diagnostic_is_complete(partial_audits["original"]["checks"][0]) is False

    # Tampered rule_quote in when_false is rejected by ProofChecker rather than published.
    tampered = deepcopy(findings[:1])
    tampered[0]["locator"]["semantic"]["rule_text"] = "与预冻结引文不符的条文"
    bad = _recompute(tampered, {**questions[0], "item_keys": ["original:rule:R1"]}, [answer], allowed_versions={"original"})
    assert bad[0]["status"] == "ERR" and "proof_points" not in bad[0]
    rejected_round = {**round_data, "findings": tampered, "fact_results": {bad[0]["item_key"]: bad[0]}}
    failed = round_file_audits(rejected_round, {"original"})["original"]["checks"][0]
    assert failed["outcome"] == "ERR"
    assert [a["kind"] for a in failed["diagnostic_actions"]] == ["execution_failed"]


def test_v2_fact_answers_require_verified_proof_for_pass_and_ng_and_keep_sibling_questions_open():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import ClauseProof, NonEmptyExpect, TargetDefect

    source = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=1), excerpt="签字区")
    defect_sig = TargetDefect(point_id="sig", field="供应商签字", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须有供应商签字")
    defect_seal = TargetDefect(point_id="seal", field="供应商盖章", source=source, actual="", expect=NonEmptyExpect(), rule_quote="须加盖公章")
    q_sig = FactQuestion(file_version_id="original", field="visual.sig", prompt="是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_sig)
    q_seal = FactQuestion(file_version_id="original", field="visual.seal", prompt="是否已盖章？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1}, when_false=defect_seal)
    evaluation = BooleanFactEvaluation(
        file_version_id="original",
        facts={"visual.sig": None, "visual.seal": None},
        description="签字与盖章",
        when_false={"visual.sig": defect_sig, "visual.seal": defect_seal},
    )
    finding = {
        "item_key": "original:rule:R1",
        "status": "UNABLE",
        "suggestions": "待确认",
        "locator": {
            "file_version_id": "original",
            "rule_item_id": "R1",
            "semantic": {
                "rule_version_id": "rule-v1",
                "clause_id": "R1",
                "rule_text": "须有供应商签字，且须加盖公章",
                "sources": [source.model_dump(mode="json")],
                "diagnostic_schema_version": "2",
                "fact_questions": [q_sig.model_dump(mode="json"), q_seal.model_dump(mode="json")],
                "fact_evaluation": evaluation.model_dump(mode="json"),
            },
        },
    }
    freeze_questions(finding)
    qs = _questions([finding], {"original"})
    assert [q["field"] for q in qs] == ["visual.sig", "visual.seal"]

    # 1. Answering False to the first question produces NG + unread_gap, keeping the sibling question open.
    ans_sig_false = {
        **qs[0],
        "operation_id": "op-1",
        "file_version_id": "original",
        "field": "visual.sig",
        "value": False,
        "answered_by": "sqe-1",
        "answered_at": "2026-12-11T00:00:00+00:00",
        "locator": qs[0]["locator"],
    }
    first = _recompute([finding], qs[0], [ans_sig_false], allowed_versions={"original"})[0]
    assert first["status"] == "NG"
    assert [q["field"] for q in _questions([finding], {"original"}, results={finding["item_key"]: first})] == ["visual.seal"]

    # Answering the second question settles the remaining unread_gap.
    ans_seal_false = {**ans_sig_false, **qs[1], "operation_id": "op-2", "field": "visual.seal", "locator": qs[1]["locator"]}
    both_false = _recompute([finding], qs[1], [ans_sig_false, ans_seal_false], allowed_versions={"original"})[0]
    assert both_false["status"] == "NG"
    assert [p.point_id for p in ClauseProof.model_validate(both_false["clause_proof"]).proof_points()] == ["sig", "seal"]
    assert _questions([finding], {"original"}, results={finding["item_key"]: both_false}) == []

    # Each question can also carry an independently required defect without a clause-wide formula.
    independent = deepcopy(finding)
    independent["locator"]["semantic"].pop("fact_evaluation")
    freeze_questions(independent)
    seal_present = {**ans_seal_false, "value": True}
    forward = _recompute([independent], qs[0], [ans_sig_false], allowed_versions={"original"})[0]
    assert _recompute([independent], qs[1], [ans_sig_false, seal_present], allowed_versions={"original"}) == []
    reverse = _recompute([independent], qs[0], [seal_present, ans_sig_false], allowed_versions={"original"})[0]
    assert forward["status"] == reverse["status"] == "NG"
    assert forward["clause_proof"] == reverse["clause_proof"]
    # A one-way failure condition cannot establish that the rest of the clause passed.
    assert {p.point_id for p in ClauseProof.model_validate(forward["clause_proof"]).proof_points()} == {"sig", "visual.seal"}

    # 2. Answering True to all facts builds a verified Met ClauseProof.
    ans_sig_true = {**ans_sig_false, "operation_id": "op-3", "value": True}
    ans_seal_true = {**ans_seal_false, "operation_id": "op-4", "value": True}
    passed = _recompute([finding], qs[1], [ans_sig_true, ans_seal_true], allowed_versions={"original"})[0]
    assert passed["status"] == "PASS"
    assert ClauseProof.model_validate(passed["clause_proof"]).status == "PASS"

    # 3. In Schema v2, a False answer with no bound when_false defect cannot publish an unproven NG.
    unbound_q = FactQuestion(file_version_id="original", field="visual.sig", prompt="是否已签字？", answer_type="boolean", locator={"kind": "pdf_page", "page": 1})
    unbound_eval = BooleanFactEvaluation(file_version_id="original", facts={"visual.sig": None}, description="签字")
    unbound_finding = deepcopy(finding)
    unbound_finding["locator"]["semantic"]["fact_questions"] = [unbound_q.model_dump(mode="json")]
    unbound_finding["locator"]["semantic"]["fact_evaluation"] = unbound_eval.model_dump(mode="json")
    freeze_questions(unbound_finding)
    unbound_qs = _questions([unbound_finding], {"original"})
    assert _recompute([unbound_finding], unbound_qs[0], [ans_sig_false], allowed_versions={"original"}) == []


def test_answer_resolves_only_the_named_point_of_the_frozen_clause():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import ClauseProof, RuleGap, Undetermined, UnreadGap

    findings = machine()
    finding = findings[0]
    semantic = finding["locator"]["semantic"]
    q = FactQuestion.model_validate(semantic["fact_questions"][0])
    source = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=1), excerpt="SOP")
    evaluation = BooleanFactEvaluation.model_validate(semantic["fact_evaluation"]).model_copy(update={"resolves_point": "stage"})
    independent = RuleGap(point_id="policy", rule_quote="由客户裁定", question="这批是否适用豁免？", sources=(source,))
    from audit.proofs import proof_all

    proof = proof_all(
        ClauseProof(outcomes=(Undetermined(gap=UnreadGap(point_id="stage", scope_label="SOP", reason="待核实")),), fact_questions=(q,), fact_evaluation=evaluation),
        ClauseProof(outcomes=(Undetermined(gap=independent),)),
    )
    # The canonical clause remains usable even when a display payload omits its formula.
    semantic.pop("fact_evaluation")
    semantic.update(diagnostic_schema_version="2", rule_text="阶段须为 SOP，豁免由客户裁定", clause_proof=proof.model_dump())
    (question,) = _questions(findings, {"original"})
    answer = {
        **question,
        "operation_id": "ans",
        "file_version_id": "original",
        "field": q.field,
        "value": True,
        "answered_by": "sqe",
        "answered_at": "2026-12-11T00:00:00Z",
        "locator": q.locator.model_dump(mode="json"),
    }
    (result,) = _recompute(findings, question, [answer])
    updated = ClauseProof.model_validate(result["clause_proof"])
    assert result["status"] == updated.status == "UNABLE"
    assert updated.proof_points() == (independent,)
    assert not updated.fact_questions and updated.fact_evaluation is None
    assert [o.kind for o in updated.outcomes] == ["undetermined", "met"]

    from product.store.task_view import round_file_audits

    semantic.update(rule_version_id="rule-v1", clause_id="R1", sources=[source.model_dump(mode="json")], proof_points=[p.model_dump(mode="json") for p in proof.proof_points()])
    round_data = {
        "id": "round-1",
        "execution": "completed",
        "result_attempt": 1,
        "inputs": [{"file_version_id": "original", "role": "target", "rule": {"id": "rule-v1", "body": {"rules": [{"id": "R1"}]}}}],
        "findings": [finding],
        "fact_results": {finding["item_key"]: result},
    }
    for for_report in (False, True):
        (check,) = round_file_audits(round_data, {"original"}, for_report=for_report)["original"]["checks"]
        assert check["outcome"] == "UNABLE"
        assert [a["point_id"] for a in check["diagnostic_actions"]] == ["policy"]


def test_fact_queue_keeps_receipts_and_only_the_remaining_branch_questions():
    from audit.proofs import Undetermined, UnreadGap, proof_all, proof_any

    rule = "签字或盖章，并填写日期"

    def pending(field, page):
        q = FactQuestion(file_version_id="original", field=field, prompt=field, answer_type="boolean", locator={"kind": "pdf_page", "page": page})
        return ClauseProof(
            outcomes=(Undetermined(gap=UnreadGap(point_id=field, scope_label=field, reason="待确认")),),
            fact_questions=(q,),
            fact_evaluation=BooleanFactEvaluation(file_version_id="original", facts={field: None}, description=field, resolves_point=field),
        )

    proof = proof_all(proof_any(pending("签字", 1), pending("盖章", 2), point_id="approval", requirement="签字或盖章", rule_quote=rule), pending("日期", 3))
    findings = machine()[:1]
    finding = findings[0]
    finding["locator"]["semantic"] = {"diagnostic_schema_version": "2", "rule_text": rule, "clause_proof": proof.model_dump(mode="json")}
    questions = _questions(findings, {"original"})
    assert [q["field"] for q in questions] == ["签字", "盖章", "日期"]
    q = questions[0]
    answer = {**q, "operation_id": "1", "answered_at": "2026-12-11T00:00:00Z", "answered_by": "sqe", "value": True}
    (result,) = _recompute(findings, q, [answer])
    assert result["status"] == "UNABLE"
    remaining = _questions(findings, {"original"}, results={finding["item_key"]: result}, answers=[answer])
    assert [q["field"] for q in remaining] == ["签字", "日期"]


def test_missing_signature_rules_out_signed_and_sealed_alternative_without_a_seal_answer():
    from audit.models import EvidenceSource, PdfPage
    from audit.proofs import ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated, proof_all, proof_any

    rule = "批准须签字且盖章，或随附书面豁免。"

    def missing(field, page):
        source = EvidenceSource(file_version_id="original", kind="visual", locator=PdfPage(page=page))
        return ScopeDefect(point_id=field, requirement=field, observation=f"原件未见{field}", rule_quote=rule, sources=(source,), scope=ReadScope(total=1, checked=1))

    def pending(field, page):
        defect = missing(field, page)
        question = FactQuestion(file_version_id="original", field=field, prompt=f"此处有{field}吗？", answer_type="boolean", locator=defect.sources[0].locator, when_false=defect)
        gap = UnreadGap(point_id=field, scope_label=field, reason=f"{field}看不清", sources=defect.sources)
        return ClauseProof(
            outcomes=(Undetermined(gap=gap),),
            scope=ReadScope(total=1, checked=1, searched_sources=defect.sources),
            fact_questions=(question,),
            fact_evaluation=BooleanFactEvaluation(file_version_id="original", facts={field: None}, description=field),
        )

    waiver = ClauseProof(outcomes=(Violated(defect=missing("书面豁免", 3)),))
    baseline = proof_any(proof_all(pending("签字", 1), pending("盖章", 2)), waiver, point_id="approval", requirement=rule, rule_quote=rule)
    finding = machine()[0]
    finding["locator"]["semantic"] = {"diagnostic_schema_version": "2", "rule_text": rule, "clause_proof": baseline.model_dump(mode="json"), "rule_version_id": "rev", "clause_id": "R1"}
    questions = _questions([finding], {"original"})
    assert [q["field"] for q in questions] == ["签字", "盖章"]
    question = questions[0]
    answer = {**question, "operation_id": "one", "answered_by": "sqe", "answered_at": "2026-12-11T00:00:00Z", "value": False}
    (result,) = _recompute([finding], question, [answer])
    assert result["status"] == "NG"
    confirmed = ClauseProof.model_validate(result["clause_proof"])
    (defect,) = confirmed.proof_points()
    assert isinstance(defect, ScopeDefect)
    assert {s.locator.page for s in defect.sources} == {1, 3}
    assert "盖章看不清" not in defect.observation
    remaining = _questions([finding], {"original"}, results={finding["item_key"]: result}, answers=[answer])
    assert [q["field"] for q in remaining] == ["签字"]
    from product.store.task_view import round_file_audits

    round_data = {
        "id": "round",
        "execution": "completed",
        "result_attempt": 1,
        "inputs": [{"file_version_id": "original", "role": "target", "rule": {"id": "rev", "body": {"rules": [{"id": "R1", "rule_to_check": rule}]}}}],
        "findings": [finding],
        "fact_results": {finding["item_key"]: result},
    }
    (check,) = round_file_audits(round_data, {"original"}, for_report=True)["original"]["checks"]
    assert check["outcome"] == "NG"
    (action,) = check["diagnostic_actions"]
    assert action["point_id"] == "approval" and action["action_kind"] == "verify"


def test_answer_to_a_later_question_on_another_page_cannot_replace_the_original_witness():
    from audit.models import PdfPage
    from audit.proofs import Undetermined, UnreadGap, proof_all, proof_any

    rule = "签字或盖章，并核对日期。"

    def pending(field, page):
        question = FactQuestion(file_version_id="original", field=field, prompt=f"此处有{field}吗？", answer_type="boolean", locator=PdfPage(page=page))
        return ClauseProof(
            outcomes=(Undetermined(gap=UnreadGap(point_id=field, scope_label=field, reason="等待原件确认")),),
            fact_questions=(question,),
            fact_evaluation=BooleanFactEvaluation(file_version_id="original", facts={field: None}, description=field),
        )

    separate = pending("签字", 4)
    alternatives = proof_any(pending("签字", 1), pending("盖章", 2), point_id="approval", requirement="签字或盖章", rule_quote=rule)
    findings = machine()
    for finding, proof in zip(findings, (proof_all(alternatives, pending("日期", 3)), separate), strict=True):
        finding["status"] = "UNABLE"
        finding["locator"]["semantic"] = {"diagnostic_schema_version": "2", "rule_text": rule, "clause_proof": proof.model_dump(mode="json")}

    current, answers = {}, []
    for field, page in (("盖章", 2), ("签字", 4), ("日期", 3)):
        questions = _questions(findings, {"original"}, results=current, answers=answers)
        (question,) = [q for q in questions if q["field"] == field]
        assert question["locator"]["page"] == page
        answers.append({**question, "value": True, "operation_id": str(page), "answered_by": "sqe", "answered_at": "2026-12-11T00:00:00Z"})
        current.update({result["item_key"]: result for result in _recompute(findings, question, answers)})

    final = _questions(findings, {"original"}, results=current, answers=answers)
    assert sorted(q["locator"]["page"] for q in final) == [2, 3, 4]
    first, second = (current[f["item_key"]] for f in findings)
    assert first["status"] == second["status"] == "PASS"
    assert {source.locator.page for source in ClauseProof.model_validate(first["clause_proof"]).cited_sources()} == {2, 3}
    assert {receipt["locator"]["page"] for receipt in first["sources"]} == {2, 3}
    assert {source.locator.page for source in ClauseProof.model_validate(second["clause_proof"]).cited_sources()} == {4}
