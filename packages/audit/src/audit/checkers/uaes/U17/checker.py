"""零件提交保证书的字段、选项与跨文件义务。"""

from audit.checker_lib.uaes.resources.warrant import (
    CONTACT,
    CUSTOMER,
    CUSTOMER_AREA,
    EXPLANATION,
    IDENTITY,
    IMDS,
    LEVEL,
    MEETS,
    ORDER,
    REASON,
    REASON_OTHER,
    RESULTS,
    RESULTS_AREA,
    SAFETY,
    SEAL,
    SIGNATURE,
    SUBSTANCES,
    SUPPLIER_AREA,
    SUPPLIER_NAME,
    TOOLING,
    WEIGHT,
)
from audit.clauses import clause
from audit.kinds import PpapDocumentType
from audit.proofs import (
    Endorsement,
    PartIdentity,
    SubmissionIdentity,
    SubmissionLevel,
    SubmissionParties,
    SubmissionReasons,
    WarrantResults,
)

FORMATS = frozenset({".xlsx", ".xls", ".xlsm", ".docx", ".pdf"})


@clause(
    "PSW:1",
    title="PSW基础字段两个日期法规唯一勾选净重与说明栏",
    formats=FORMATS,
    obligations=SubmissionIdentity(tuple(IDENTITY.items()), SAFETY, WEIGHT, (ORDER, TOOLING), EXPLANATION, initial_submission=REASON),
)
def clause_1() -> None:
    return None


@clause("PSW:2", title="供方和买方资料材料申报及IMDS", formats=FORMATS, obligations=SubmissionParties(SUPPLIER_AREA, SUPPLIER_NAME, CUSTOMER_AREA, tuple(CUSTOMER.items()), SUBSTANCES, IMDS))
def clause_2() -> None:
    return None


@clause("PSW:3", title="供方代表手写签字印章与联系信息", formats=FORMATS, obligations=Endorsement(SIGNATURE, SEAL, tuple(CONTACT.items())))
def clause_3() -> None:
    return None


@clause("PSW:4", title="提交原因选择与其它说明", formats=FORMATS, obligations=SubmissionReasons(REASON, REASON_OTHER))
def clause_4() -> None:
    return None


@clause("PSW:5", title="提交等级同义合并后唯一勾选", formats=FORMATS, obligations=SubmissionLevel(LEVEL))
def clause_5() -> None:
    return None


@clause("PSW:6", title="提交结果四项结论与偏差依据", formats=FORMATS, obligations=WarrantResults(RESULTS_AREA, MEETS, tuple(RESULTS.items())))
def clause_6() -> None:
    return None


@clause(
    "PSW:7",
    title="PSW与同批控制计划表头零件号零件名称一致",
    formats=FORMATS,
    obligations=PartIdentity(PpapDocumentType.CONTROL_PLAN, ("customer_part_number", IDENTITY["customer_part_number"]), ("part_name", IDENTITY["part_name"])),
)
def clause_7() -> None:
    return None
