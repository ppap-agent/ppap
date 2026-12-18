"""UAES 样本按零件目录整批运行（含缺陷样本），产出预检与审核结果。

这里只确认整批跑通；与联电 HEAD 基准的差异用 ``corpus_contracts.candidate_run --benchmark`` 和 ``benchmark_diff`` 分析。
"""

from pathlib import Path

from corpus_contracts.uaes_samples import Batch, batches, run_batch

BATCHES = batches()


def pytest_generate_tests(metafunc):
    # 参数名 audit_case 让同一零件目录的批次共用一份回放记录（conftest 按 audit_case.id 命名）。
    if "audit_case" in metafunc.fixturenames:
        ftype = metafunc.config.getoption("--ftype")
        selected = [batch for batch in BATCHES if not ftype or batch.has_pdf == (ftype == "pdf")]
        metafunc.parametrize("audit_case", selected, ids=[batch.label for batch in selected])


def test_sample_batch_runs_through_the_product_path(audit_case: Batch, model_replay):
    report = run_batch(audit_case)
    assert {row["source"] for row in report if row["kind"] == "precheck"} == {str(path.relative_to(Path(__file__).resolve().parents[2])) for path in audit_case.files}
