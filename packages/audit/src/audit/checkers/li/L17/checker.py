"""零件提交保证书。"""

from audit.checker_lib.psw import DELIVERY, LI_PSW, WARRANT, delivery_attachments, required_warrant, supplier_format, warrant_precision
from audit.clauses import clause
from audit.proofs import Warrant, WarrantCheck
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, DetailTableLayout, WarrantLayout


@clause("L17:1", formats=DOCX_TABLE_FORMATS, obligations=delivery_attachments("理想"))
def clause_1() -> DetailTableLayout:
    return DELIVERY


@clause("L17:2", formats=DOCX_TABLE_FORMATS, obligations=warrant_precision("理想"))
def clause_2() -> WarrantLayout:
    return WARRANT


@clause("L17:3", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.COMPANY_SEAL))
def clause_3() -> None:
    return None


@clause("L17:4", formats=DOCX_TABLE_FORMATS, obligations=supplier_format("理想"))
def clause_4() -> WarrantLayout:
    return WARRANT


@clause("L17:5", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.SIGNATURE_AND_SEAL))
def clause_5() -> None:
    return None


@clause("L17:6", formats=DOCX_TABLE_FORMATS, obligations=required_warrant("理想"))
def clause_6() -> WarrantLayout:
    return WARRANT


@clause("L17:7", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.SUBMISSION_REASON))
def clause_7() -> None:
    return None


@clause("L17:8", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.DISPOSITION_AND_RESULTS))
def clause_8() -> None:
    return None


@clause("L17:9", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.APPROVAL_DATE))
def clause_9() -> None:
    return None


@clause("L17:10", formats=DOCX_TABLE_FORMATS, obligations=Warrant(LI_PSW, WarrantCheck.APPROVAL_COMMENTS))
def clause_10() -> None:
    return None
