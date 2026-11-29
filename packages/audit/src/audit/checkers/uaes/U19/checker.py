"""Customer engineering approval. A rejection precludes either release path."""

from dataclasses import replace

from audit.checker_lib.uaes.engineering_approval import FORMATS, ApprovalReport, approval_route, read_approval
from audit.clauses import Verdict, clause, ng


@clause("CEA:1", title="否决前置与完全认可或偏差认可两路判定", formats=FORMATS, read=read_approval)
def engineering_approval(report: ApprovalReport) -> Verdict:
    sheet, section = report.cover()
    if rejection := report.rejection(sheet, section):
        return rejection
    remarks = report.remark(sheet)
    route, commitment = approval_route(remarks)
    basis = f"封面备注“{remarks}”"
    if route == "full":
        result = report.full_approval()
        return replace(result, reason=basis + "按完全认可路径判定；" + result.reason)
    if route == "conditional":
        return report.deviation_approval(sheet, commitment, basis + "按偏差／条件认可路径判定；")
    reason = "本次认可表述相互冲突" if route == "conflict" else "不能归入完全认可或偏差／条件认可"
    return ng(f"{basis}{reason}，认可结论无法辨识，判不通过，请人工复核。", None)
