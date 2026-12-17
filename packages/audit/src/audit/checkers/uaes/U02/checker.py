"""测量比较报告的逐件对标与签署区。"""

from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources.measurement_comparison import FORM_NUMBER, FORMATS, SIGNERS, TITLE
from audit.clauses import clause
from audit.proofs import SignedForm
from audit.tools.signatures import FormLayout


@clause(
    "MCMP:1",
    title="测量对标与四方签署",
    formats=FORMATS,
    obligations=SignedForm(title=TITLE, roles=SIGNERS, seal_role="供应商", form_number=FORM_NUMBER, revision=2, minimum=5, maximum_percent=20),
)
def clause_1() -> FormLayout:
    return FormLayout(PER_PAGE, WHOLE_SHEET_ROWS, WHOLE_SHEET_COLS)
