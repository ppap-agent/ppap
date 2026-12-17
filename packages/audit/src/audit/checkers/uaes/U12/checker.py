"""Feature list obligations."""

from types import MappingProxyType

from audit.checker_lib.uaes.feature_list_rules import ROW_FIELDS, SIGNATURES
from audit.checker_lib.uaes.special_characteristics import (
    FORMATS,
    HEADER_FIELDS,
    LEVEL,
    NAMES,
    ORDINARY,
)
from audit.clauses import clause
from audit.proofs import (
    FeatureMatching,
    FeatureRecords,
    SignedHeader,
)


@clause(
    "SCL:1",
    title="物料字段、表头字段与签署闭环",
    formats=FORMATS,
    obligations=SignedHeader(fields=tuple(HEADER_FIELDS), signatures=MappingProxyType(SIGNATURES), customer_signature="客户签署栏有手写签字（含电子手写签名图层），打印体姓名不算签字"),
)
def required_fields_and_marks() -> None:
    return None


@clause("SCL:2", title="四类列与行内必填", formats=FORMATS, obligations=FeatureRecords(fields=ROW_FIELDS, ordinary=frozenset(ORDINARY)))
def required_record_fields() -> None:
    return None


@clause(
    "SCL:3",
    title="特殊特性与图纸、PGQP1三方一致",
    formats=FORMATS,
    obligations=FeatureMatching(names=NAMES, ordinary=frozenset(ORDINARY), levels=MappingProxyType(LEVEL), direction="both", exempt_unmatched_process=True),
)
def reciprocal_coverage() -> None:
    return None
