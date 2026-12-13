"""Material list obligations."""

from audit.checker_lib.uaes.resources.material_list import (
    DRAWING,
    FLOW,
    FORMATS,
    HEADER_REQUIRED,
    PART_NAME,
    PART_NUMBER,
    PROJECT,
    RECORD_REQUIRED,
    SIGNATURES,
    SUPPLIER_EXTRA,
)
from audit.clauses import clause
from audit.proofs import (
    DrawingIdentity,
    ProcessTrace,
    RequiredColumns,
    RequiredSignatures,
)


@clause(
    "MSL:1",
    title="材料产品及分供清单非备注字段不得为空，字段缺失与内容为空分开计",
    formats=FORMATS,
    obligations=RequiredColumns(header=tuple(HEADER_REQUIRED.items()), record=tuple(RECORD_REQUIRED.items())),
)
def clause_1() -> None:
    return None


@clause("MSL:2", title="必签三方签字与按模板设置的附加签署栏", formats=FORMATS, obligations=RequiredSignatures(mandatory=SIGNATURES, when_present=SUPPLIER_EXTRA))
def clause_2() -> None:
    return None


@clause("MSL:3", title="同批图纸的零件名称与零件号一致", formats=FORMATS, obligations=DrawingIdentity(project=PROJECT, number=PART_NUMBER, name=PART_NAME, drawings=DRAWING))
def clause_3() -> None:
    return None


@clause("MSL:4", title="按材料或外协工序逐项双向溯源", formats=FORMATS, obligations=ProcessTrace(number=PART_NUMBER, charts=FLOW))
def clause_4() -> None:
    return None
