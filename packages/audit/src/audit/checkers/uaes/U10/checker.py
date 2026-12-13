"""Material sources obligations."""

from audit.checker_lib.uaes.material_spec import DRAWING, ISIR
from audit.clauses import clause
from audit.proofs import MaterialSources


@clause("MSPEC:1", title="材料规范受控章与同批图纸及ISIR材料报告牌号一致", formats=frozenset({".docx", ".pdf", ".xls", ".xlsm", ".xlsx"}), obligations=MaterialSources(drawings=DRAWING, reports=ISIR))
def required_mark_and_agreement() -> None:
    return None
