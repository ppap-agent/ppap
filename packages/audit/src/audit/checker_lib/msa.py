"""Read the completion cell owned by a measurement-system-analysis task on the summary or plan sheet."""

from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.excel import merge_bounds, read_cell
from audit.models import EvidenceSource
from audit.proofs import ClauseProof, InSetExpect, ReadScope, Undetermined, UnreadGap, is_blank_token
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, check_scalar
from audit.tools.carrier_proofs import CarrierWorkbook

TASK_COMPLETE = InSetExpect(allowed=("OK",))


def task_status(carrier: CarrierWorkbook, sheet: Worksheet, label: tuple[int, int], *, summary: bool, field: str, rule_text: str) -> ClauseProof:
    top, left, bottom, right = merge_bounds(sheet, *label)
    first = top if summary else bottom + 1
    state = read_cell(carrier, sheet, first, right + 1, inherit_merge=True)
    end = min(sheet.max_row, bottom + int(top == bottom and left == right)) if summary else first
    boundary: tuple[EvidenceSource, ...] = ()
    for row in range(first + 1, end + 1):
        if isinstance(state, Unread) or not is_blank_token(state.raw, blank_tokens=("none", "nan", "是否完成")):
            break
        if row > bottom:
            # Read the row label before taking a status written on a continuation line.
            owner = read_cell(carrier, sheet, row, left, inherit_merge=True)
            if isinstance(owner, Unread):
                gap = UnreadGap(point_id=f"{field}续行标签", scope_label=f"{field}续行标签", reason=owner.reason, sources=(owner.source,) if owner.source else ())
                return ClauseProof(outcomes=(Undetermined(gap=gap),))
            if not is_blank_token(owner.raw):
                boundary = (owner.source,)
                break
        state = read_cell(carrier, sheet, row, right + 1, inherit_merge=True)
    if isinstance(state, Read) and str(state.raw).strip() == "是否完成":
        # The heading and the next task bound the searched slot. Neither is a written status.
        sources = (state.source, *boundary)
        fact: RawFact[object] = MissingSlot(ReadScope(total=len(sources), checked=len(sources), searched_sources=sources))
    else:
        fact = state
    return check_scalar(fact, TASK_COMPLETE, point_id=field, field=field, rule_quote=rule_text)
