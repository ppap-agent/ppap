"""零件提交保证书。"""

from audit.checker_lib.psw import DELIVERY, NIO_PSW, WARRANT, delivery_attachments, required_warrant, supplier_format, warrant_precision
from audit.clauses import clause
from audit.proofs import Warrant, WarrantCheck
from audit.tools.carrier_proofs import DOCX_TABLE_FORMATS, DetailTableLayout, WarrantLayout


@clause("N17:1", formats=DOCX_TABLE_FORMATS, obligations=delivery_attachments("蔚来"))
def deliverables_have_attachments() -> DetailTableLayout:
    return DELIVERY


@clause("N17:2", formats=DOCX_TABLE_FORMATS, obligations=warrant_precision("蔚来"))
def weight_has_four_decimals() -> WarrantLayout:
    return WARRANT


@clause("N17:3", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.COMPANY_SEAL))
def company_seal_or_authorization() -> None:
    return None


@clause("N17:4", formats=DOCX_TABLE_FORMATS, obligations=supplier_format("蔚来"))
def supplier_name_slash_code() -> WarrantLayout:
    return WARRANT


@clause("N17:5", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.SIGNATURE_AND_SEAL))
def signature_and_seal_present() -> None:
    return None


@clause("N17:6", formats=DOCX_TABLE_FORMATS, obligations=required_warrant("蔚来"))
def key_fields_filled() -> WarrantLayout:
    return WARRANT


@clause("N17:7", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.SUBMISSION_REASON))
def submission_reason_selected() -> None:
    return None


@clause("N17:8", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.DISPOSITION_AND_RESULTS))
def disposition_and_results_marked() -> None:
    return None


@clause("N17:9", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.APPROVAL_DATE))
def conditional_approval_date_current() -> None:
    return None


@clause("N17:10", formats=DOCX_TABLE_FORMATS, obligations=Warrant(NIO_PSW, WarrantCheck.APPROVAL_COMMENTS))
def conditional_approval_comments_filled() -> None:
    return None
